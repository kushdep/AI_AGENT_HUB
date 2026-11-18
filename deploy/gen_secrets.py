"""Generate development secrets under ./secrets (``make secrets``). Existing files are kept."""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "secrets"
PG = "postgres:5432/agent_hub"


def write(name: str, value: str) -> str:
    path = ROOT / name
    if path.exists():
        return path.read_text().strip()
    path.write_text(value + "\n")
    # Compose bind-mounts file secrets with host permissions; uid 10001 in the container must read them.
    path.chmod(0o644)
    print(f"created secrets/{name}")
    return value


def main() -> int:
    ROOT.mkdir(exist_ok=True)
    passwords = {
        role: write(f"pg_{role}_password", secrets.token_urlsafe(24))
        for role in ("owner", "app", "platform", "lg", "executor")
    }
    write("hub_database_url", f"postgresql://hub_app:{passwords['app']}@{PG}")
    write("hub_platform_database_url", f"postgresql://hub_platform:{passwords['platform']}@{PG}")
    write("hub_migrate_database_url", f"postgresql://hub_owner:{passwords['owner']}@{PG}")
    write("hub_executor_database_url", f"postgresql://hub_executor:{passwords['executor']}@{PG}")
    write("hub_lg_database_url", f"postgresql://hub_lg:{passwords['lg']}@{PG}")
    write("hub_kek", "k1:" + base64.b64encode(secrets.token_bytes(32)).decode())
    write("hub_cursor_signing_key", secrets.token_urlsafe(32))
    write("hub_grant_signing_key", "g1:" + base64.b64encode(secrets.token_bytes(32)).decode())
    token = write("gateway_token", secrets.token_urlsafe(32))
    write("hub_gateway_token_hashes", hashlib.sha256(token.encode()).hexdigest())
    write("hub_litellm_admin_key", os.environ.get("LITELLM_MASTER_KEY", ""))
    write("hub_doc_service_api_key", secrets.token_urlsafe(32))
    return 0


if __name__ == "__main__":
    sys.exit(main())
