import asyncio
import os
import shutil
from pathlib import Path
from typing import Protocol
from uuid import uuid4

INVALID_STORAGE_PATH_MESSAGE = "Document storage keys must be safe relative paths."
ROOT_DELETE_MESSAGE = "The document storage root cannot be deleted as a prefix."


class StoragePathError(ValueError):
    pass


class DocumentStorage(Protocol):
    async def write(self, key: str, content: bytes) -> None: ...

    async def delete_prefix(self, prefix: str) -> None: ...

    async def exists(self, key: str) -> bool: ...


def _split_key(value: str, *, label: str) -> tuple[str, ...]:
    if (
        not value
        or value.startswith("/")
        or "\\" in value
        or ":" in value
        or "\x00" in value
    ):
        raise StoragePathError(INVALID_STORAGE_PATH_MESSAGE)

    parts = tuple(value.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        message = f"{INVALID_STORAGE_PATH_MESSAGE} Invalid {label}."
        raise StoragePathError(message)
    return parts


class LocalDocumentStorage:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _resolve(self, value: str, *, label: str) -> Path:
        parts = _split_key(value, label=label)
        root = self.root.resolve()
        target = root.joinpath(*parts).resolve()
        if target == root:
            raise StoragePathError(ROOT_DELETE_MESSAGE)
        if not target.is_relative_to(root):
            raise StoragePathError(INVALID_STORAGE_PATH_MESSAGE)
        return target

    async def write(self, key: str, content: bytes) -> None:
        target = self._resolve(key, label="key")
        await asyncio.to_thread(_write_atomically, target, content)

    async def delete_prefix(self, prefix: str) -> None:
        target = self._resolve(prefix, label="prefix")
        await asyncio.to_thread(_delete_path, target)

    async def exists(self, key: str) -> bool:
        target = self._resolve(key, label="key")
        return await asyncio.to_thread(target.is_file)


def _write_atomically(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / f".upload-{uuid4().hex}.tmp"
    try:
        with temporary.open("wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def _delete_path(target: Path) -> None:
    if target.is_dir():
        shutil.rmtree(target)
    elif target.exists():
        target.unlink()
