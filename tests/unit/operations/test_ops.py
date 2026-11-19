"""Operator utilities: KEK rewrap helpers, backup URL checks."""

from __future__ import annotations

import pytest

from agent_hub.common.crypto import Encrypted, KeyRing
from agent_hub.operations.backup import check_url
from agent_hub.operations.rotation import associated_data, rewrap_row


def test_rewrap_row_rewrites_under_new_active_key() -> None:
    old = KeyRing.parse(KeyRing.generate_spec("v1"))
    new_material = KeyRing.parse(KeyRing.generate_spec("v2"))
    ring = KeyRing(keys={**old._keys, **new_material._keys}, active_id="v2")
    aad = associated_data("tool_credentials", {"tenant_id": "ten_1", "name": "web_xai", "id": "crd_1"})
    sealed = old.encrypt(b"secret", aad)
    row = {
        "id": "crd_1",
        "tenant_id": "ten_1",
        "name": "web_xai",
        "secret_ciphertext": sealed.blob,
        "kek_id": sealed.kek_id,
    }
    changes = rewrap_row("tool_credentials", row, ring)
    assert changes["kek_id"] == "v2"
    assert ring.decrypt(Encrypted(changes["kek_id"], changes["secret_ciphertext"]), aad) == b"secret"
    assert rewrap_row("tool_credentials", {**row, **changes}, ring) == {}


def test_backup_requires_a_mongodb_url() -> None:
    assert check_url("mongodb://hub:s3cret@mongo:27017/?replicaSet=rs0").startswith("mongodb://")
    with pytest.raises(ValueError):
        check_url("postgresql://hub:s3cret@db:5432/agent_hub")
