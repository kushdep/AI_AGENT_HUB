from __future__ import annotations

import hashlib
import secrets
from pathlib import Path, PurePosixPath


class Workspaces:
    def __init__(self, root: Path) -> None:
        self.root = root.absolute()

    def create(self, tenant: str) -> Path:
        if self.root.is_symlink() or any(p.is_symlink() for p in self.root.parents):
            raise ValueError("Workspace root cannot contain symlinks")
        base = self.root / hashlib.sha256(tenant.encode()).hexdigest()
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        if base.is_symlink() or base.resolve().parent != self.root.resolve():
            raise ValueError("Invalid tenant workspace")
        path = base / secrets.token_hex(16)
        path.mkdir(mode=0o700)
        return path

    @staticmethod
    def validate_files(files: dict[str, str]) -> None:
        total = 0
        if len(files) > 20:
            raise ValueError("Workspace has more than 20 input files")
        for name, content in files.items():
            part = PurePosixPath(name)
            if part.is_absolute() or ".." in part.parts or not part.parts or len(name) > 200:
                raise ValueError("Invalid workspace filename")
            total += len(content.encode())
            if total > 2 * 1024 * 1024:
                raise ValueError("Workspace input exceeds 2 MiB")

    @staticmethod
    def write_files(path: Path, files: dict[str, str]) -> None:
        Workspaces.validate_files(files)
        for name, content in files.items():
            target = path.joinpath(*PurePosixPath(name).parts)
            if any(p.is_symlink() for p in [target, *target.parents]):
                raise ValueError("Workspace symlinks are forbidden")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with target.open("x", encoding="utf-8") as file:
                file.write(content)
