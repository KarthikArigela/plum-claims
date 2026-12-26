import asyncio
import contextlib
import os
import shutil
from pathlib import Path
from typing import BinaryIO, Protocol
from uuid import uuid4

INVALID_STORAGE_PATH_MESSAGE = "Document storage keys must be safe relative paths."
ROOT_DELETE_MESSAGE = "The document storage root cannot be deleted as a prefix."
WRITER_CLOSED_MESSAGE = "The document writer is already closed."


class StoragePathError(ValueError):
    pass


class DocumentWriter(Protocol):
    async def write(self, content: bytes) -> None: ...

    async def commit(self) -> None: ...

    async def abort(self) -> None: ...


class DocumentStorage(Protocol):
    async def write(self, key: str, content: bytes) -> None: ...

    async def open_writer(self, key: str) -> DocumentWriter: ...

    async def read(self, key: str) -> bytes: ...

    async def promote(self, source_key: str, destination_key: str) -> None: ...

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


class LocalDocumentWriter:
    def __init__(self, target: Path, temporary: Path, handle: BinaryIO) -> None:
        self._target = target
        self._temporary = temporary
        self._handle = handle
        self._state = "open"

    async def write(self, content: bytes) -> None:
        if self._state != "open":
            raise RuntimeError(WRITER_CLOSED_MESSAGE)
        await asyncio.to_thread(self._write_sync, content)

    def _write_sync(self, content: bytes) -> None:
        self._handle.write(content)

    async def commit(self) -> None:
        if self._state != "open":
            raise RuntimeError(WRITER_CLOSED_MESSAGE)
        await asyncio.to_thread(self._commit_sync)
        self._state = "committed"

    def _commit_sync(self) -> None:
        try:
            self._handle.flush()
            os.fsync(self._handle.fileno())
        finally:
            self._handle.close()
        self._temporary.replace(self._target)

    async def abort(self) -> None:
        if self._state != "open":
            return
        await asyncio.to_thread(self._abort_sync)
        self._state = "aborted"

    def _abort_sync(self) -> None:
        with contextlib.suppress(OSError):
            self._handle.close()
        self._temporary.unlink(missing_ok=True)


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
        writer = await self.open_writer(key)
        try:
            await writer.write(content)
            await writer.commit()
        except BaseException:
            await writer.abort()
            raise

    async def open_writer(self, key: str) -> LocalDocumentWriter:
        target = self._resolve(key, label="key")
        return await asyncio.to_thread(_open_writer, target)

    async def read(self, key: str) -> bytes:
        target = self._resolve(key, label="key")
        return await asyncio.to_thread(target.read_bytes)

    async def promote(self, source_key: str, destination_key: str) -> None:
        source = self._resolve(source_key, label="source key")
        destination = self._resolve(destination_key, label="destination key")
        await asyncio.to_thread(_promote_path, source, destination)

    async def delete_prefix(self, prefix: str) -> None:
        target = self._resolve(prefix, label="prefix")
        await asyncio.to_thread(_delete_path, target)

    async def exists(self, key: str) -> bool:
        target = self._resolve(key, label="key")
        return await asyncio.to_thread(target.is_file)

    async def list_keys(self, prefix: str) -> list[str]:
        target = self._resolve(prefix, label="prefix")
        root = self.root.resolve()
        return await asyncio.to_thread(_list_keys, root, target)


def _list_keys(root: Path, target: Path) -> list[str]:
    if not target.exists():
        return []
    if target.is_file():
        return [target.relative_to(root).as_posix()]
    return sorted(
        path.relative_to(root).as_posix()
        for path in target.rglob("*")
        if path.is_file()
    )


def _open_writer(target: Path) -> LocalDocumentWriter:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / f".upload-{uuid4().hex}.tmp"
    handle = temporary.open("wb")
    return LocalDocumentWriter(target, temporary, handle)


def _promote_path(source: Path, destination: Path) -> None:
    if not source.is_file():
        message = "The staged document is missing and cannot be promoted."
        raise FileNotFoundError(message)
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.replace(destination)
    with destination.open("r+b") as handle:
        os.fsync(handle.fileno())
    _fsync_directory(destination.parent)


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _delete_path(target: Path) -> None:
    if target.is_dir():
        shutil.rmtree(target)
    elif target.exists():
        target.unlink()
