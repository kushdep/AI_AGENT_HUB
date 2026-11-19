"""MongoDB archive backup and guarded empty-database restore using the MongoDB database tools.

``mongodump --archive --gzip`` writes one compressed archive of the hub database; the
manifest records size and SHA-256 so ``restore`` can refuse a damaged file. Restore only targets a
database that does not exist yet (``--nsFrom/--nsTo`` renames into it).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit


def binary(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise FileNotFoundError(f"Install the MongoDB database tools executable {name}")
    return path


def check_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"mongodb", "mongodb+srv"} or not parsed.netloc:
        raise ValueError("A MongoDB connection URL is required")
    return url


def digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _env(url: str) -> dict[str, str]:
    # The URL (with credentials) goes through a config file, never through process arguments.
    return {k: v for k, v in os.environ.items() if not k.startswith("MONGO")} | {"HUB_BACKUP_URI": url}


def _config(path: Path, url: str) -> Path:
    config = path.with_suffix(path.suffix + ".tools.yaml")
    with config.open("x") as file:
        config.chmod(0o600)
        file.write(f"uri: {json.dumps(url)}\n")
    return config


def backup(url: str, output: Path, *, database: str = "hub") -> dict:
    check_url(url)
    if output.exists() or output.with_suffix(output.suffix + ".json").exists():
        raise ValueError("Backup path already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    config = _config(output, url)
    try:
        subprocess.run(  # noqa: S603
            [
                binary("mongodump"),
                "--config",
                str(config),
                "--db",
                database,
                "--archive=" + str(output),
                "--gzip",
            ],
            env=_env(url),
            check=True,
        )
    finally:
        config.unlink(missing_ok=True)
    output.chmod(0o600)
    manifest = {
        "sha256": digest(output),
        "bytes": output.stat().st_size,
        "created_at": datetime.now(UTC).isoformat(),
        "format": "mongodump-archive-gzip",
        "database": database,
    }
    path = output.with_suffix(output.suffix + ".json")
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    path.chmod(0o600)
    return manifest


def restore(url: str, archive: Path, confirm_empty_database: str) -> None:
    """Restore into the new database ``confirm_empty_database``; refuses one that already exists."""
    from pymongo import MongoClient

    check_url(url)
    manifest = json.loads(archive.with_suffix(archive.suffix + ".json").read_text())
    if digest(archive) != manifest["sha256"] or archive.stat().st_size != manifest["bytes"]:
        raise ValueError("Backup checksum or size mismatch")
    client: MongoClient = MongoClient(url)
    try:
        if confirm_empty_database in client.list_database_names():
            raise ValueError("Restore refuses an existing database; name a new one")
    finally:
        client.close()
    source = manifest.get("database", "hub")
    config = _config(archive, url)
    try:
        subprocess.run(  # noqa: S603
            [
                binary("mongorestore"),
                "--config",
                str(config),
                "--archive=" + str(archive),
                "--gzip",
                f"--nsFrom={source}.*",
                f"--nsTo={confirm_empty_database}.*",
                "--stopOnError",
            ],
            env=_env(url),
            check=True,
        )
    finally:
        config.unlink(missing_ok=True)
