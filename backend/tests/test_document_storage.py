from pathlib import Path

import pytest

from app.document_storage import LocalDocumentStorage, StoragePathError

TEST_FILE_KEY = "uploads/attempt-1/documents/document-1"
SIBLING_FILE_KEY = "uploads/attempt-2/documents/document-2"


async def test_local_storage_writes_reads_and_deletes_generated_prefix(tmp_path: Path):
    storage = LocalDocumentStorage(tmp_path / "claim-documents")

    await storage.write(TEST_FILE_KEY, b"document-bytes")
    await storage.write(SIBLING_FILE_KEY, b"sibling-bytes")

    assert await storage.exists(TEST_FILE_KEY)
    assert await storage.read(TEST_FILE_KEY) == b"document-bytes"
    stored_path = storage.root / Path(*TEST_FILE_KEY.split("/"))
    assert stored_path.read_bytes() == b"document-bytes"

    await storage.delete_prefix("uploads/attempt-1")

    assert not await storage.exists(TEST_FILE_KEY)
    assert await storage.exists(SIBLING_FILE_KEY)
    await storage.delete_prefix("uploads/attempt-1")


async def test_local_storage_promotes_staged_file_to_final_key(tmp_path: Path):
    storage = LocalDocumentStorage(tmp_path / "claim-documents")
    final_key = "claims/claim-1/documents/document-1"

    await storage.write(TEST_FILE_KEY, b"document-bytes")
    await storage.promote(TEST_FILE_KEY, final_key)

    assert not await storage.exists(TEST_FILE_KEY)
    assert await storage.exists(final_key)
    assert await storage.read(final_key) == b"document-bytes"
    assert not list(storage.root.rglob(".upload-*.tmp"))
    with pytest.raises(FileNotFoundError):
        await storage.promote(TEST_FILE_KEY, final_key)


async def test_local_streaming_writer_commits_or_removes_temporary_file(tmp_path: Path):
    storage = LocalDocumentStorage(tmp_path / "claim-documents")

    writer = await storage.open_writer(TEST_FILE_KEY)
    await writer.write(b"streamed-")
    await writer.write(b"bytes")
    await writer.commit()

    assert await storage.read(TEST_FILE_KEY) == b"streamed-bytes"

    aborted_key = "uploads/attempt-2/documents/aborted"
    aborted_writer = await storage.open_writer(aborted_key)
    await aborted_writer.write(b"partial")
    await aborted_writer.abort()

    assert not await storage.exists(aborted_key)
    assert not list(storage.root.rglob(".upload-*.tmp"))


@pytest.mark.parametrize(
    "key",
    [
        "",
        "/absolute/path",
        "../escape",
        "uploads/../../escape",
        "uploads/./document",
        "uploads//document",
        r"uploads\document",
        "C:/outside",
        "uploads/\x00document",
        ".",
    ],
)
async def test_local_storage_rejects_unsafe_keys(tmp_path: Path, key: str):
    storage = LocalDocumentStorage(tmp_path / "claim-documents")

    with pytest.raises(StoragePathError):
        await storage.write(key, b"unsafe")

    with pytest.raises(StoragePathError):
        await storage.exists(key)


@pytest.mark.parametrize("prefix", ["", "/root", "../escape", ".", r"uploads\prefix"])
async def test_local_storage_rejects_unsafe_delete_prefixes(tmp_path: Path, prefix: str):
    storage = LocalDocumentStorage(tmp_path / "claim-documents")

    with pytest.raises(StoragePathError):
        await storage.delete_prefix(prefix)
