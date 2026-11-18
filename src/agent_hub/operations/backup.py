"""Postgres archive backup and guarded empty-database restore using installed PG client tools."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit


def binary(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise FileNotFoundError(f"Install PostgreSQL client executable {name}")
    return path


def pg_env(url: str) -> dict[str, str]:
    parsed = urlsplit(url.replace("postgresql+asyncpg://", "postgresql://"))
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname or not parsed.path.strip("/"):
        raise ValueError("A PostgreSQL database URL is required")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(
        PGHOST=parsed.hostname,
        PGPORT=str(parsed.port or 5432),
        PGDATABASE=unquote(parsed.path[1:]),
        PGUSER=unquote(parsed.username or ""),
        PGPASSWORD=unquote(parsed.password or ""),
    )
    query = parse_qs(parsed.query)
    for key in ("sslmode", "sslrootcert", "sslcert", "sslkey"):
        if key in query:
            env["PG" + key.upper()] = query[key][0]
    return env


def digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def backup(url: str, output: Path) -> dict:
    if output.exists() or output.with_suffix(output.suffix + ".json").exists():
        raise ValueError("Backup path already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    # Pre-create with restrictive permissions; no credential is placed in process arguments.
    with output.open("xb"):
        output.chmod(0o600)
    subprocess.run([binary("pg_dump"), "--format=custom", "--file", str(output)], env=pg_env(url), check=True)  # noqa: S603
    manifest = {
        "sha256": digest(output),
        "bytes": output.stat().st_size,
        "created_at": datetime.now(UTC).isoformat(),
        "format": "pg-custom",
    }
    path = output.with_suffix(output.suffix + ".json")
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    path.chmod(0o600)
    return manifest


def restore(url: str, archive: Path, confirm_empty_database: str) -> None:
    env = pg_env(url)
    if confirm_empty_database != env["PGDATABASE"]:
        raise ValueError("Confirm the exact disposable destination database name")
    manifest = json.loads(archive.with_suffix(archive.suffix + ".json").read_text())
    if digest(archive) != manifest["sha256"] or archive.stat().st_size != manifest["bytes"]:
        raise ValueError("Backup checksum or size mismatch")
    query = "SELECT count(*) FROM pg_namespace WHERE nspname IN ('hub','lg')"
    result = subprocess.run(  # noqa: S603
        [binary("psql"), "-X", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-c", query],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    if result.stdout.strip() != "0":
        raise ValueError("Restore refuses an existing hub/lg schema")
    subprocess.run(  # noqa: S603
        [
            binary("pg_restore"),
            "--exit-on-error",
            "--single-transaction",
            "--dbname",
            env["PGDATABASE"],
            str(archive),
        ],
        env=env,
        check=True,
    )
