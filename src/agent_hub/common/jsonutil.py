from __future__ import annotations

import hashlib
import json
from typing import Any

from bson import ObjectId


def _json_default(value: Any) -> Any:
    if isinstance(value, ObjectId):
        raise TypeError("ObjectId must not leave the store layer")
    return str(value)


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_json_default
    )


def sha256_hex(value: str | bytes) -> str:
    data = value.encode() if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def request_hash(body: Any) -> str:
    return sha256_hex(canonical_json(body))
