"""Vehicle service history (VSH) records in their own MongoDB database (default ``service_history``).

The ``vehicle-service-history`` workflow saves what it extracted here (``vehicle.save_history``), the report
step reads the vehicle's visits back and stores the frozen report snapshot (``vehicle.build_report``), and
``/v1/service-history/reports`` reads the snapshot. The collections, validators and indexes are those of
``docs/implementation/service-history-db/schema.js`` (copied to ``service_history_schema.json`` by
``generate_docs.py``); ``ensure_schema`` applies them in ``agent-hub migrate``.

Callers pass and get plain JSON values: ids as strings, dates as ``YYYY-MM-DD``. ObjectIds and BSON dates
stay inside this module. Every read and write goes through ``ScopedCollection``, so it is tenant-scoped.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from functools import cache
from pathlib import Path
from typing import Any

from bson import ObjectId
from bson.codec_options import CodecOptions
from bson.errors import InvalidId
from pymongo.asynchronous.client_session import AsyncClientSession

from agent_hub.common.time import utcnow
from agent_hub.store.db import MongoDatabase, ScopedCollection
from agent_hub.store.schema import CollectionSpec

SCHEMA_FILE = Path(__file__).with_name("service_history_schema.json")
DATE_FIELDS = frozenset(
    {
        "service_date",
        "delivery_date",
        "next_service_due_date",
        "registration_date",
        "original_delivery_date",
        "warranty_start_date",
        "warranty_end_date",
        "extended_warranty_start_date",
        "extended_warranty_end_date",
        "rsa_start_date",
        "rsa_end_date",
        "cutoff",
    }
)
VIN = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
_CODECS: CodecOptions[dict[str, Any]] = CodecOptions(tz_aware=True, tzinfo=UTC)


class NoVehicleId(ValueError):
    """The history names neither a valid VIN nor a registration number, so it cannot be filed."""


def _strip_doc_keys(value: Any) -> Any:
    """schema.js annotates fields with x_spec / x_from for the docs; MongoDB rejects unknown keywords."""
    if isinstance(value, dict):
        return {k: _strip_doc_keys(v) for k, v in value.items() if not k.startswith("x_")}
    if isinstance(value, list):
        return [_strip_doc_keys(v) for v in value]
    return value


@cache
def schemas() -> dict[str, dict[str, Any]]:
    """``{collection: {"schema": $jsonSchema, "indexes": [[keys, options], ...]}}``."""
    return _strip_doc_keys(json.loads(SCHEMA_FILE.read_text()))


@cache
def _spec(name: str) -> CollectionSpec:
    return CollectionSpec(
        name,
        key=("_id",),
        isolation="global" if name == "counters" else "tenant",
        touch=name in ("vehicles", "service_visits"),
    )


# --- making a value pass the validator --------------------------------------------------------------
def fit(schema: dict[str, Any], value: Any, path: str, dropped: list[str]) -> Any:
    """Return ``value`` changed just enough to pass ``schema`` (validationAction is error, so one bad value
    would otherwise lose the whole save): out-of-list values, pattern misses and out-of-range numbers
    become null, long text is cut. Every change is named in ``dropped``."""
    if value is None:
        return None
    kinds = schema.get("bsonType")
    kinds = kinds if isinstance(kinds, list) else [kinds] if kinds else []
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        extra = schema.get("additionalProperties")
        out = {
            k: fit(props.get(k) or (extra if isinstance(extra, dict) else {}), v, f"{path}.{k}", dropped)
            for k, v in value.items()
        }
        # A map entry (e.g. field_origins.fuel_type) cannot be null: leave a refused one out instead.
        return {k: v for k, v in out.items() if v is not None or k in props or value[k] is None}
    if isinstance(value, list):
        items = [fit(schema.get("items") or {}, v, f"{path}[{i}]", dropped) for i, v in enumerate(value)]
        limit = schema.get("maxItems")
        if limit is not None and len(items) > limit:
            dropped.append(f"{path}: kept the first {limit} of {len(items)}")
            items = items[:limit]
        return items
    if "enum" in schema and value not in schema["enum"]:
        dropped.append(f"{path}: {value!r} is not an allowed value")
        return None
    if isinstance(value, str):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            dropped.append(f"{path}: {value!r} does not match {schema['pattern']}")
            return None
        limit = schema.get("maxLength")
        if limit is not None and len(value) > limit:
            dropped.append(f"{path}: cut to {limit} characters")
            return value[:limit]
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    if ("minimum" in schema and value < schema["minimum"]) or (
        "maximum" in schema and value > schema["maximum"]
    ):
        dropped.append(f"{path}: {value} is out of range")
        return None
    if kinds and "double" not in kinds and "decimal" not in kinds and isinstance(value, float):
        return int(value) if value.is_integer() else value  # int-only fields (odometer, counts)
    return value


def _fit(collection: str, doc: dict[str, Any], dropped: list[str]) -> dict[str, Any]:
    return fit(schemas()[collection]["schema"], doc, collection, dropped)


# --- BSON <-> plain values ----------------------------------------------------------------------------
def _to_bson_dates(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):  # field_origins names date fields but holds origins, not dates
        return {k: v if k == "field_origins" else _to_bson_dates(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_bson_dates(v, key) for v in value]
    if key in DATE_FIELDS and isinstance(value, str):
        try:
            return datetime.combine(date.fromisoformat(value[:10]), datetime.min.time(), UTC)
        except ValueError:
            return None
    return value


def plain(value: Any, key: str = "") -> Any:
    """BSON document -> JSON values: ObjectId -> str, ``_id`` -> ``id``, calendar dates -> YYYY-MM-DD."""
    if isinstance(value, dict):
        return {("id" if k == "_id" else k): plain(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v, key) for v in value]
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return value.date().isoformat() if key in DATE_FIELDS else value.isoformat()
    return value


def _oid(value: str) -> ObjectId | None:
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        return None


def _source(src: dict[str, Any] | None, document_ids: dict[str, ObjectId]) -> dict[str, Any] | None:
    if not src:
        return None
    name = src.get("document")
    return {
        "document_id": document_ids.get(name or ""),
        "document_name": name,
        "page": src.get("page"),
        "source_type": "service_record",
    }


def vehicle_key(vehicle: dict[str, Any]) -> tuple[str | None, str | None]:
    """(VIN, registration number) as stored; a VIN that is not a valid 17-character VIN is not used."""
    vin = (vehicle.get("vin") or "").replace(" ", "").upper() or None
    reg = (vehicle.get("registration_number") or "").replace(" ", "").replace("-", "").upper() or None
    return (vin if vin and VIN.match(vin) else None), reg


class ServiceHistoryStore:
    def __init__(self, db: MongoDatabase, database: str = "service_history") -> None:
        self._client = db.client
        self._db = db.client.get_database(database, codec_options=_CODECS)

    def _coll(
        self, name: str, tenant_id: str | None, session: AsyncClientSession | None = None
    ) -> ScopedCollection:
        return ScopedCollection(
            self._db[name], _spec(name), tenant_id=tenant_id, session=session, bypass=False
        )

    # ------------------------------------------------------------------------------- writes
    async def save(
        self,
        tenant_id: str,
        vehicle: dict[str, Any],
        visits: list[dict[str, Any]],
        documents: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """File one workflow result in one transaction: upsert the vehicle (VIN, else registration number),
        insert one ``source_documents`` row per file, upsert each visit by its ``event_key`` (a re-upload of
        the same visit replaces it). Visits and documents name their file by ``source.document``.

        Returns ``{vehicle_id, visit_ids, document_ids, dropped}``; ``dropped`` lists values changed to pass
        the schema. Raises ``NoVehicleId`` when there is neither a valid VIN nor a registration number."""
        vin, reg = vehicle_key(vehicle)
        if vin is None and reg is None:
            raise NoVehicleId("The history has neither a valid VIN nor a registration number.")
        if any(not v.get("event_key") for v in visits):
            raise ValueError("every visit needs an event_key")

        async def work(session: AsyncClientSession) -> dict[str, Any]:
            dropped: list[str] = []
            now = utcnow()
            vehicles = self._coll("vehicles", tenant_id, session)
            existing = await vehicles.find_one({"tenant_id": tenant_id, "vin": vin}) if vin else None
            if existing is None and reg:
                existing = await vehicles.find_one(
                    {"tenant_id": tenant_id, "registration_number": reg, "vin": {"$in": [None, vin]}}
                )
            fields = {k: v for k, v in vehicle.items() if k != "source"} | {
                "vin": vin,
                "registration_number": reg,
            }
            fields = _to_bson_dates(_fit("vehicles", fields, dropped))
            origins = fields.pop("field_origins", None) or {}
            if existing is None:
                doc = await vehicles.insert_one(
                    {
                        "tenant_id": tenant_id,
                        **fields,
                        "field_origins": origins,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                vehicle_id = doc["_id"]
            else:
                vehicle_id = existing["_id"]
                # A later file adds what it knows; it does not blank out what an earlier file gave.
                known = {k: v for k, v in fields.items() if v is not None}
                known |= {f"field_origins.{k}": v for k, v in origins.items() if v}
                await vehicles.update_one({"tenant_id": tenant_id, "_id": vehicle_id}, {"$set": known})

            documents_coll = self._coll("source_documents", tenant_id, session)
            document_ids: dict[str, ObjectId] = {}
            for d in documents:
                row = _fit("source_documents", {**d, "vehicle_id": None}, dropped)
                inserted = await documents_coll.insert_one(
                    {
                        **row,
                        "tenant_id": tenant_id,
                        "vehicle_id": vehicle_id,
                        "uploaded_at": now,
                        "processed_at": now,
                    }
                )
                document_ids[d["file_name"]] = inserted["_id"]

            visits_coll = self._coll("service_visits", tenant_id, session)
            visit_ids: list[str] = []
            for v in visits:
                doc = {k: val for k, val in v.items() if k not in ("source", "lines", "event_key")}
                doc["sources"] = [s for s in (_source(x, document_ids) for x in v.get("source") or []) if s]
                doc["lines"] = [
                    {
                        **{k: val for k, val in line.items() if k != "source"},
                        "source": _source(line.get("source"), document_ids),
                    }
                    for line in v.get("lines") or []
                ]
                doc["currency"] = "INR"
                doc = _to_bson_dates(_fit("service_visits", doc, dropped))
                saved = await visits_coll.find_one_and_update(
                    {"tenant_id": tenant_id, "vehicle_id": vehicle_id, "event_key": v["event_key"]},
                    {"$set": doc, "$setOnInsert": {"created_at": now}},
                    upsert=True,
                )
                assert saved is not None
                visit_ids.append(str(saved["_id"]))
            return {
                "vehicle_id": str(vehicle_id),
                "visit_ids": visit_ids,
                "document_ids": {k: str(v) for k, v in document_ids.items()},
                "dropped": dropped,
            }

        async with self._client.start_session() as session:
            return await session.with_transaction(work)

    async def add_report(self, tenant_id: str, report: dict[str, Any]) -> str:
        """Store a report snapshot under the next ``VHP-YYYYMMDD-NNN`` id and return that id."""
        now = utcnow()
        day = now.strftime("%Y%m%d")
        counter = await self._coll("counters", None).find_one_and_update(
            {"_id": f"VHP-{day}"}, {"$inc": {"seq": 1}}, upsert=True
        )
        assert counter is not None
        report_id = f"VHP-{day}-{counter['seq']:03d}"
        doc = dict(report)
        doc["vehicle_id"] = _oid(report["vehicle_id"])
        doc["visit_ids"] = [i for i in (_oid(v) for v in report.get("visit_ids") or []) if i is not None]
        doc = _to_bson_dates(doc)
        await self._coll("vehicle_reports", tenant_id).insert_one(
            {**doc, "tenant_id": tenant_id, "report_id": report_id, "generated_at": now}
        )
        return report_id

    # ------------------------------------------------------------------------------- reads
    async def vehicle(self, tenant_id: str, vehicle_id: str) -> dict[str, Any] | None:
        oid = _oid(vehicle_id)
        doc = await self._coll("vehicles", tenant_id).find_one({"_id": oid}) if oid else None
        return plain(doc) if doc is not None else None

    async def visits(self, tenant_id: str, vehicle_id: str) -> list[dict[str, Any]]:
        oid = _oid(vehicle_id)
        if oid is None:
            return []
        docs = await self._coll("service_visits", tenant_id).find(
            {"vehicle_id": oid},
            sort=[("service_date", 1), ("odometer_reading", 1), ("_id", 1)],  # same order on every read
        )
        return [plain(d) for d in docs]

    async def report(self, tenant_id: str, report_id: str) -> dict[str, Any] | None:
        doc = await self._coll("vehicle_reports", tenant_id).find_one({"report_id": report_id})
        return plain(doc) if doc is not None else None


async def ensure_schema(database: Any) -> list[str]:
    """Create or refresh each collection's validator and create missing indexes (idempotent)."""
    changes: list[str] = []
    existing = set(await database.list_collection_names())
    for name, collection in schemas().items():
        options = {
            "validator": {"$jsonSchema": collection["schema"]},
            "validationLevel": "moderate",
            "validationAction": "error",
        }
        if name in existing:
            await database.command("collMod", name, **options)
        else:
            await database.create_collection(name, **options)
            changes.append(f"collection {database.name}.{name}")
        present = {i["name"] for i in await (await database[name].list_indexes()).to_list()}
        for keys, index in collection["indexes"]:
            if index["name"] not in present:
                await database[name].create_index(list(keys.items()), **index)
                changes.append(f"index {database.name}.{name}.{index['name']}")
    return changes
