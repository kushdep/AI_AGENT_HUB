# Implementation guide: switch MongoDB `_id` from natural-key strings to ObjectId

Status: **implemented (Phases 0–4 code).** Prepared 2026-11-23; code landed on the working tree the same day.
Operational Phase 3 data rewrite (`agent-hub migrate-ids`) still needs a maintenance window per environment.
Line numbers refer to the pre-change snapshot; search by the quoted code if they have moved.

---

## 0. Background you need before starting

### 0.1 How `_id` works today
- `ScopedCollection.prepare()` ([`store/db.py:157`](../../src/agent_hub/store/db.py)) runs on every `insert_one`, `insert_many` and `upsert`. It ends with `doc["_id"] = make_id(self.spec, doc)`.
- `make_id()` ([`store/schema.py:650`](../../src/agent_hub/store/schema.py)):
  - when `spec.key == ("id",)`, `_id` is the public id string (`run_01J…`);
  - otherwise it is the key fields joined with `\x1f` (`KEY_SEPARATOR`), with `None` written as `""`.
- `row()` removes `_id` (it is in `INTERNAL_FIELDS`), so **no repository, API, webhook, audit hash or LangGraph checkpoint ever sees `_id`**. They all use the `id` field. The public id model does not change in this guide.

### 0.2 Why this is not a one-line change
For most collections with a composite key, `_id` is the **only** thing that makes the natural key unique. The table below comes from `SPECS`:

| Collection | `key` | Existing unique index on the same fields? |
|---|---|---|
| `tenant_settings` | `tenant_id` | no |
| `agent_versions` | `agent_id, version` | no |
| `tenant_agents` | `tenant_id, agent_id` | no |
| `run_events` | `tenant_id, run_id, seq` | no (only the **non-unique** `run_events_run_idx` on the same fields) |
| `audit_heads` | `tenant_id` | no |
| `audit_log` | `tenant_id, seq` | no |
| `prompt_versions` | `tenant_id, agent_id, agent_version` | no |
| `file_chunks` | `file_id, n` | no |
| `sandbox_servers`, `sql_sources`, `memory_records`, `prompt_proposals`, `service_principals`, `partners`, `triggers`, `schedules`, `trigger_receipts`, `a2a_tasks`, `eval_reports`, `eval_baselines` | `tenant_id, id` | no |
| `skills` | `tenant_id, id, version` | no |
| `eval_datasets` | `tenant_id, id, revision` | no |
| All 21 collections keyed by `("id",)` | `id` | no unique index on `id`; `_id` carries it |

Code that relies on that hidden uniqueness:
- `EventStore.insert_many` ([`repositories.py:612`](../../src/agent_hub/store/repositories.py)) uses `insert_many(ordered=False)` and ignores E11000 to get "ON CONFLICT DO NOTHING". With ObjectId `_id` and no unique index, **duplicate run events would be stored silently**.
- The audit chain relies on `audit_log (tenant_id, seq)` being unique so concurrent appenders can't fork the chain.
- `upsert()` matches on `{"_id": …}`.

### 0.3 Every place that uses `_id` directly

| Location | What it does | Phase |
|---|---|---|
| `store/db.py:167` `prepare()` | sets `_id = make_id(...)` | 2 |
| `store/db.py:283-285` `upsert()` | `$setOnInsert` excludes `_id`; filter `{"_id": fresh["_id"]}` | 1 |
| `store/repositories.py:119` `TenantSettingsStore.put` | `find_one_and_update({"_id": tenant_id}, upsert)` | 1 |
| `store/governance_repositories.py:182` `AuditStore.lock_head` | `find_one_and_update({"_id": tenant_id, "tenant_id": tenant_id}, upsert)` | 1 |
| `operations/rotation.py:63` | `update_one({"_id": doc["_id"], ...})` | 1 |
| `store/migrate.py:124` | `_migrations` record `{"_id": "m001_initial"}` | keep as is (not a `CollectionSpec`) |
| `repositories.py:596`, `knowledge.py:213, 266` | `$group _id: None`, projection `_id: 0` | unaffected |
| `tests/unit/store/test_store_scoping.py:13, 67, 146, 165, 177-180` | asserts on string `_id` / `make_id` | 1 and 2 |

### 0.4 Before you start
- You have uncommitted changes in `src/agent_hub/common/ids.py` and an untracked `tests/unit/common/test_id_prefixes.py`. Commit or stash them first so this work starts from a clean tree.
- Make one branch per phase (`feat/objectid-p0-key-indexes`, …). Phases 0, 1 and 2 are normal PRs. Phase 3 is an operational change.
- Have a disposable replica set available for the live tests: `make up` then `make test-mongo` (runs `tests/integration/test_store_live.py` against the dev replica set on port 27018).

---

## Phase 0: unique index on every natural key

**Goal:** the database enforces natural-key uniqueness through an ordinary index, so `_id` no longer has to. Behaviour doesn't change, and it is safe to ship on its own.

### Step 0.1: generate a key index for every spec (`store/schema.py`)
Add this below `make_id()`:

```python
def key_index(collection: CollectionSpec) -> Index:
    """Unique index on the natural key, so uniqueness no longer depends on the shape of ``_id``."""
    if collection.key == ("id",):
        return _u(f"{collection.name}_id_uq", "id")
    return _u(f"{collection.name}_key_uq", *collection.key)


def all_indexes(collection: CollectionSpec) -> tuple[Index, ...]:
    return (key_index(collection), *collection.indexes)
```

Notes:
- Keep the index **fields exactly equal to `spec.key`**. Don't prepend `tenant_id` where it isn't in the key (`agent_versions`, `file_chunks`). Phase 1 relies on upsert filters matching the index exactly.
- `agent_versions` is `platform_visible` with `tenant_id = null` for platform agents. Its key is `(agent_id, version)` without `tenant_id`, which keeps today's behaviour.

### Step 0.2: remove the clashing non-unique index
`run_events_run_idx` covers exactly `(tenant_id, run_id, seq)`. MongoDB won't let you create a second index with the same key pattern that differs only in `unique`, so:
- delete `indexes=(_i("run_events_run_idx", ...),)` from the `run_events` spec (the new `run_events_key_uq` serves the same queries);
- in `migrate`, drop `run_events_run_idx` if it exists (step 0.3).

### Step 0.3: create the key indexes in `migrate` (`store/migrate.py`)
1. In `ensure_collections`, change `for index in collection.indexes:` to `for index in all_indexes(collection):` (import it from `schema`).
2. Add a retired-index step that runs **before** the indexes are created:

```python
RETIRED_INDEXES = {"run_events": ["run_events_run_idx"]}

async def drop_retired_indexes(db: MongoDatabase) -> list[str]:
    changes = []
    for name, retired in RETIRED_INDEXES.items():
        present = {i["name"] for i in await (await db.platform_db[name].list_indexes()).to_list()}
        for index in retired:
            if index in present:
                await db.platform_db[name].drop_index(index)
                changes.append(f"drop index {name}.{index}")
    return changes
```

3. Add a duplicate scan that fails loudly **before** each key index is built. This should never find anything, because `_id` enforced the same uniqueness, but it turns an obscure index-build error into a clear message:

```python
async def assert_no_duplicate_keys(database, name: str, key: tuple[str, ...]) -> None:
    pipeline = [
        {"$group": {"_id": {k: f"${k}" for k in key}, "n": {"$sum": 1}}},
        {"$match": {"n": {"$gt": 1}}},
        {"$limit": 5},
    ]
    dupes = await (await database[name].aggregate(pipeline, allowDiskUse=True)).to_list()
    if dupes:
        raise RuntimeError(f"{name}: duplicate natural keys {dupes}; fix data before migrating")
```

Call it in `ensure_collections` just before creating an index whose name ends in `_key_uq` or `_id_uq` and that doesn't exist yet.
4. In `migrate()`, call `drop_retired_indexes` first, then `ensure_collections`, and so on.
5. Bump `SCHEMA_VERSION` to `"m002_key_indexes"`. The record is just a marker; `migrate` stays idempotent.

> Index builds on big collections (`run_events`, `audit_log`, `kb_chunks`) take time but don't block reads or writes on MongoDB 8. Run `migrate` on staging first and time it.

### Step 0.4: tests
Unit tests in `tests/unit/store/test_store_scoping.py`:

```python
def test_every_collection_has_a_unique_natural_key_index() -> None:
    for name, collection in SPECS.items():
        idx = key_index(collection)
        assert idx.unique and [k for k, _ in idx.keys] == list(collection.key), name
        names = [i.name for i in all_indexes(collection)]
        assert len(names) == len(set(names)), name
        patterns = [tuple(i.keys) for i in all_indexes(collection) if not i.partial]
        assert len(patterns) == len(set(patterns)), f"{name}: two indexes with the same key pattern"
```

Live tests in `tests/integration/test_store_live.py`:
- `test_schema_is_idempotent` already re-runs `migrate`. Make sure it still reports no `collection`/`index` changes on the second run.
- Add `test_natural_keys_are_unique`. For `run_events`, `audit_log`, `agent_versions` and `tenant_settings`, use the **raw** collection (`db.db[name].insert_one`) to insert two documents with the same key but **different string `_id`s**, and assert `DuplicateKeyError` mentioning `*_key_uq`. This proves the index works and doesn't rely on `_id`.

### Phase 0 done when
- `uv run pytest tests/unit` is green, and so is `make test-mongo` (after `make up`).
- `agent-hub migrate` on a copy of staging data finishes with no duplicate errors and lists the new `index …_key_uq` / `…_id_uq` lines.

---

## Phase 1: nothing reads or matches on `_id`

**Goal:** documents still get string `_id`s, but no code depends on their value. After this phase, switching to ObjectId is a one-line change.

### Step 1.1: `ScopedCollection.upsert()` matches on the key fields (`store/db.py:269`)
Replace the filter and add a single retry for the upsert race:

```python
    async def upsert(self, key_values, set_, *, on_insert=None):
        self._guard_mutation()
        fresh = self.prepare({**key_values, **(on_insert or {}), **set_})
        key_filter = {k: fresh.get(k) for k in self.spec.key}
        update = self._update({"$set": dict(set_)})
        if not update["$set"]:
            del update["$set"]
        assigned = set(update.get("$set", {})) | {k for op, v in update.items() if op != "$set" for k in v}
        update["$setOnInsert"] = {
            k: v for k, v in fresh.items() if k not in assigned and k not in key_filter and k != "_id"
        }
        for attempt in (1, 2):
            try:
                doc = await self.raw.find_one_and_update(
                    self._write(key_filter), update, upsert=True,
                    return_document=ReturnDocument.AFTER, session=self.session,
                )
                break
            except DuplicateKeyError:
                if attempt == 2 or self.session is not None:
                    raise  # inside a transaction, run_tx's retry handles the conflict
        assert doc is not None
        return doc
```

Why each change:
- **`key_filter`** replaces `{"_id": fresh["_id"]}`. It is exactly `spec.key`, so it matches the Phase 0 unique index, and the server can retry duplicate-key upserts on its own.
- **Excluding key fields from `$setOnInsert`.** On insert MongoDB copies equality fields from the filter into the new document. Setting the same path again in `$setOnInsert` is redundant, and it fails when the field also arrives through `_write`'s `$and` wrapper.
- **Keep `_id` in `$setOnInsert` for now.** `fresh["_id"]` is still the string from `make_id`, so new upserted documents keep the same shape as inserted ones until Phase 2. To do that, remove `and k != "_id"` in Phase 1 and put it back in Phase 2. Alternatively, leave it excluded now. Then upserted documents already get ObjectIds in Phase 1, which is harmless because nothing reads `_id` any more. **Pick one and note it in the PR.** The simpler choice is to leave it excluded.
- **Retry:** two concurrent upserts for a new key can both miss and both insert. One gets E11000, and retrying turns it into an update. Inside a transaction the conflict is a `WriteConflict`/transient error that `run_tx` already retries, so don't retry there.
- Import `DuplicateKeyError` from `pymongo.errors`.

The only `ScopedCollection.upsert` caller is `tenant_agents` (`repositories.py:198`), keyed by `(tenant_id, agent_id)`, which matches its index.

### Step 1.2: `TenantSettingsStore.put` (`store/repositories.py:114`)
```python
.find_one_and_update(
    {"tenant_id": tenant_id},
    {"$set": {"settings": settings, "updated_by": actor}, "$inc": {"version": 1}},
    upsert=True, ...
)
```
- Remove `"$setOnInsert": {"tenant_id": tenant_id}`. The filter equality already writes it on insert.
- This runs on `platform()` (bypass), so `_write` doesn't wrap it, and the filter matches `tenant_settings_key_uq` exactly.
- If you want new rows to keep a string `_id` until Phase 2, add `"$setOnInsert": {"_id": tenant_id}`. Otherwise MongoDB assigns an ObjectId.

### Step 1.3: `AuditStore.lock_head` (`store/governance_repositories.py:180`). **This is the riskiest step.**
```python
head = await conn.coll("audit_heads").find_one_and_update(
    {"tenant_id": tenant_id},
    {"$inc": {"locks": 1}, "$setOnInsert": {"seq": 0, "hash": GENESIS}},
    upsert=True,
    return_document=ReturnDocument.AFTER,  # keep whatever the current call passes
)
```
- `_already_scoped` sees `tenant_id` equal to the transaction tenant and leaves the filter alone, so it matches `audit_heads_key_uq` exactly.
- What keeps the chain safe: every appender increments `locks` on the **same head document** inside its transaction. A second concurrent appender hits a write conflict and is retried by `run_tx`. That mechanism doesn't depend on `_id`. The first append for a new tenant now relies on `audit_heads_key_uq` instead of `_id` to stop two head documents being created.
- `append()` (line 189) already matches on `{"tenant_id", "seq"}`. No change.

**Mandatory verification:**
1. Raise `test_audit_chain_under_concurrency` from 40 to 50 concurrent writers (the target in the NoSQL plan §5, Phase 0, item 4). Run it 20 times in a loop: `for i in $(seq 20); do HUB_TEST_MONGO_URL=… uv run pytest tests/integration/test_store_live.py -k audit_chain -q || break; done`
2. Add a variant that starts with **no** `audit_heads` row for a brand-new tenant and fires 50 writers at once. This exercises the first-insert race that `_id` used to guard.
3. Both must pass `verify_tenant` with `checked == last_seq == N`.

### Step 1.4: key rotation (`operations/rotation.py:63`)
```python
from agent_hub.store.schema import spec as collection_spec
...
key = {k: doc[k] for k in collection_spec(table).key}
await tx.coll(table).update_one({**key, "tenant_id": doc["tenant_id"]}, {"$set": changes})
```
`llm_keys`, `tool_credentials` and `webhook_subscriptions` are keyed by `id`; `partners` by `(tenant_id, id)`. Both shapes work. The batch loop already pages by `id`, which is fine.

### Step 1.5: duplicate-key handlers: check, don't assume
- `EventStore.insert_many` ignores code 11000. After Phase 0 the duplicate comes from `run_events_key_uq` instead of `_id_`. Same code, so no change, but add a live test: insert the same event batch twice → one copy stored.
- `RunStore.create` (`repositories.py:386`) matches on `runs_one_active_per_session` / `runs_idem_uq` by name. Unaffected. A duplicate run `id` now reports `runs_id_uq` instead of `_id_`, and falls through to the generic path as before.
- `TenantStore.create`, `LlmKeyStore` (`:300`), `agent_registry.py:49` and `extensions.py:185` catch any `DuplicateKeyError`. Behaviour is unchanged.
- `grep -rn "_id_" src`: if anything matches on the literal `_id_` index name, change it to the `*_id_uq` / `*_key_uq` names.

### Step 1.6: unit tests (`tests/unit/store/test_store_scoping.py`)
- Lines 177-180 use `{"_id": "ten_a", "tenant_id": "ten_a"}` only to test `_already_scoped`. Change them to `{"tenant_id": "ten_a"}` and `{"tenant_id": "ten_b"}`. The expected results are the same shape without `_id`.
- Add an `upsert` unit test with a `FakeRaw.find_one_and_update` that records the filter. Assert it equals the key fields (e.g. `{"tenant_id": "ten_a", "agent_id": "agt_1"}`) and contains no `_id`.

### Phase 1 done when
- `grep -rn '"_id"' src` matches only `store/db.py` (`prepare`, `INTERNAL_FIELDS`, the `$setOnInsert` exclusion), `store/migrate.py` (`_migrations`) and the `$group`/projection uses listed in §0.3.
- Unit tests, live tests and the 20× audit loop are green.

---

## Phase 2: new documents get ObjectId `_id`

**Goal:** stop generating string `_id`s. Old documents keep their string `_id` until Phase 3, and nothing cares, because nothing reads `_id`.

### Step 2.1: `prepare()` (`store/db.py:157`)
Delete `doc["_id"] = make_id(self.spec, doc)`. The driver adds an ObjectId to the dict on `insert_one`/`insert_many`, and the server assigns one on an upsert insert.
- `insert_one` returns `doc`. PyMongo mutates it in place to add `_id`, and `row()` strips it, so callers see the same thing as before.
- In `upsert()`, keep `k != "_id"` in the `$setOnInsert` comprehension (harmless now).

### Step 2.2: remove `make_id` / `KEY_SEPARATOR` (`store/schema.py`)
- Delete both and the `make_id` import in `db.py`.
- **Exception:** if Phase 3's copy script needs to verify old string ids, keep a private copy inside that script, not in `schema.py`.
- Update the `schema.py` module docstring: "`_id` is a server-assigned ObjectId; natural-key uniqueness comes from `key_index()`."

### Step 2.3: guard against an ObjectId leaking out
- In `clean()` (`db.py:50`), pass `bson.ObjectId` through untouched (it already does, because it isn't one of the converted types). Don't convert it to a string; it must stay an ObjectId in the database.
- If you have a shared JSON encoder for API responses or webhooks, make it fail loudly on `ObjectId`, so a leak shows up in tests instead of reaching a client.
- `INTERNAL_FIELDS` keeps `_id`. Don't remove it.

### Step 2.4: tests
- `test_store_scoping.py:67`: change `doc["_id"] == "ses_1"` to `"_id" not in doc or isinstance(doc["_id"], ObjectId)`. With `FakeRaw`, nothing adds `_id`, so assert `"_id" not in doc`.
- `test_store_scoping.py:146`: delete the `make_id` assertion and the `make_id, KEY_SEPARATOR` imports (line 13). Keep the `apply_defaults` part of that test.
- `test_store_scoping.py:165`: `row({"_id": ObjectId(), "id": "x", ...}) == {"id": "x"}`.
- New live test: after `migrate`, create a tenant, run, events, audit entries and an agent publish. Then for each touched collection assert `db.db[name].find_one()["_id"]` is an `ObjectId`.

### Phase 2 done when
- A fresh database built only by the test suite has no string `_id`s (live test).
- In a database with old string-`_id` documents, everything still works: run one live test that seeds a few raw string-`_id` documents first, then exercises reads, updates and upserts on them.

---

## Phase 3: rewrite existing data

**Goal:** replace every string `_id` in existing databases. `_id` is immutable, so each collection is copied.

### Step 3.1: the `agent-hub migrate-ids` command
Create `src/agent_hub/operations/migrate_ids.py` and register it in `cli.py` next to `migrate`:

```python
@app.command("migrate-ids")
def migrate_ids(
    collections: list[str] = typer.Option(None, help="Only these collections (default: all)."),
    keep_old: bool = typer.Option(True, help="Keep <name>__old until sign-off."),
    batch: int = 1000,
) -> None:
    """Copy each collection so every document gets an ObjectId _id. Writers must be stopped."""
```

Run it with **`HUB_MONGO_MIGRATE_URL`** (the user with `userAdmin`/owner rights), not `hub_platform`. Role privileges are granted per collection name, so `hub_platform` can't write to `<name>__new`.

Algorithm for one collection `name`:

```text
0. if _migrations has {_id: "m003_objectid:<name>"} → skip (resumable at collection level)
1. if no document in <name> has a string _id → mark done, skip
2. drop <name>__new if it exists              (a half-finished earlier run restarts cleanly)
3. create <name>__new with the same validator  (reuse ensure_collection logic, see 3.2)
4. stream <name> sorted by _id in batches:
       for doc in batch: doc.pop("_id")
       insert_many(docs, ordered=True) into <name>__new   → driver assigns ObjectIds
5. build all_indexes(spec) + TTL indexes on <name>__new  (after the copy: faster)
       → the unique key index fails loudly if anything duplicated
6. verify: count(<name>__new) == count(<name>)
7. renameCollection <name> → <name>__old
   renameCollection <name>__new → <name>
8. insert {_id: "m003_objectid:<name>", at: now, count: n} into _migrations
```

Notes:
- `renameCollection` can't run inside a transaction. Steps 7a and 7b briefly leave `<name>` missing, which is why writers must be stopped.
- Count equality plus the unique key index proves the key set is identical: nothing was dropped, and duplicates are impossible.
- Order: do small collections first, then `run_events`, `audit_log` and `kb_chunks` last.
- **Never** touch `_migrations` itself or the `hub_lg` database (LangGraph checkpoints, owned by the library).

### Step 3.2: refactor `ensure_collections` so the script can reuse it
Split the loop body in `store/migrate.py` into:

```python
async def ensure_collection(database, name: str, collection: CollectionSpec, *, target: str | None = None) -> list[str]:
    """Create/refresh one collection's validator and indexes; ``target`` lets migrate-ids build ``<name>__new``."""
```

`ensure_collections` then loops over `SPECS` and calls it, and `migrate-ids` calls it with `target=f"{name}__new"`. Do the same for the TTL logic (`ensure_ttl`), which needs to apply to `run_events__new` and `webhook_deliveries__new`.

### Step 3.3: the vector index on `kb_chunks`
Atlas Search / `$vectorSearch` indexes belong to the collection. **After the rename, the new `kb_chunks` has none.**
1. After renaming `kb_chunks`, list the dimension sizes in use: `distinct` on the vector field names, or read them from `kb_collections`.
2. Call `ensure_vector_index(db, dims)` (`store/knowledge.py:33`) for each.
3. Poll `list_search_indexes()` until each index reports `queryable: true` **before** restarting workers. An index that is still building returns no results, not an error, so search would silently look empty.

### Step 3.4: runbook (staging first, then production)
1. Announce a maintenance window. Time it on a **staging copy of production data** first.
2. `agent-hub backup /backups/pre-objectid-<date>.archive` and confirm the archive's checksum.
3. Scale writers to 0: `api`, `worker`, `knowledge-worker`, `tool-executor`, `webhook-dispatcher`, `scheduler`, `event-ingestor`, `protocol-gateway`, `sandbox-proxy`. **Leave Redis running**, so queued runs, tool calls and webhooks wait and resume.
4. Deploy the Phase 2 code (must already be in the image).
5. `agent-hub migrate`: makes sure Phase 0 indexes exist.
6. `agent-hub migrate-ids`.
7. Recreate and wait for the vector indexes (3.3).
8. Checks:
   - `agent-hub audit-verify` for every tenant: the chain must verify end to end;
   - spot-check in `mongosh`: `db.<name>.countDocuments({_id: {$type: "string"}})` is `0` for every spec collection;
   - run the KB search replay set and compare scores with the pre-migration baseline.
9. Scale writers back up. Watch the error rate, `DuplicateKeyError` logs and run completion.
10. Smoke test: create a run, approve a tool call, resume a waiting run, deliver a webhook, search a KB.

**Rollback:**
- *Before step 9:* for each migrated collection, rename `<name>` → `<name>__failed` and `<name>__old` → `<name>`. Delete the `m003_objectid:*` markers. Phase 2 code works with string `_id`s too, so no redeploy is needed.
- *After step 9:* new writes exist only in the new collections, so restore from backup plus a manual replay. Avoid this by keeping the soak in step 9 short and closely watched.

### Step 3.5: tests for the script
In the live suite:
- seed a database the old way (raw inserts with string `_id`s from a local copy of the old `make_id`) across 4–5 collections, including `audit_log` and `run_events`;
- run `migrate_ids`;
- assert:
  - no string `_id` remains;
  - counts are unchanged;
  - `verify_tenant` passes;
  - repositories return the same rows;
  - a second run is a no-op (resumability).
- Kill-and-resume test: make the copy raise halfway through one collection, run again, and assert it finishes correctly.

### Phase 3 done when
Staging is migrated with every step-8 check passing, the timing is known, and the runbook is approved. Then do production.

---

## Phase 4: cleanup

1. After the agreed soak period (e.g. 7 days) **and** a fresh backup, drop the `<name>__old` collections. Add `agent-hub migrate-ids --drop-old` for it, or drop them by hand.
2. Delete `operations/migrate_ids.py` and the CLI command, or keep it but make it refuse to run once every `m003_objectid:*` marker exists.
3. Docs:
   - [nosql-migration-plan.md](nosql-migration-plan.md) Appendix A conventions: change "`id` is stored as `_id`" to "`_id` is an ObjectId; `id` is the public id with a unique index; composite keys use `<collection>_key_uq`";
   - `schema.py` module docstring;
   - `PROJECT_CONTEXT.md`.
4. Decision log: add **D-055**, "ObjectId `_id`, natural keys via unique indexes", with the reason and a link to this guide.

---

## Risk register

| Risk | Phase | Mitigation |
|---|---|---|
| A natural key without a unique index → silent duplicates | 0 | `key_index()` for every spec + unit test + duplicate scan in `migrate` |
| Clashing index on `run_events` blocks `migrate` | 0 | retire `run_events_run_idx` first |
| Audit chain forks for a brand-new tenant | 1 | `audit_heads_key_uq`; 50-writer and new-tenant tests looped 20× |
| Upsert race raises E11000 instead of updating | 1 | filter equals the index fields; one retry outside transactions |
| ObjectId reaches an API/webhook/audit hash | 2 | `_id` stays in `INTERNAL_FIELDS`; encoder fails loudly |
| Long downtime | 3 | staging rehearsal; big collections last; batch size flag |
| Vector search silently empty after rename | 3 | recreate indexes, wait for `queryable` before restart |
| Half-finished copy | 3 | per-collection markers; `__new` dropped and rebuilt on rerun; `__old` kept |

## Effort
| Phase | Estimate | Ships as |
|---|---|---|
| 0 | 1–2 days | PR |
| 1 | 2–3 days (mostly audit concurrency testing) | PR |
| 2 | ~1 day | PR |
| 3 | 3–5 days including staging rehearsal | PR (script) + maintenance window |
| 4 | ~0.5 day | PR |
