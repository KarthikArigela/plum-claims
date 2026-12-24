import hashlib
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import uuid4

import pymupdf
import pytest
from PIL import Image
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import Headers, UploadFile

from app.claims.contracts import ClaimErrorCode, ClaimSubmissionError
from app.claims.upload_staging import (
    reconcile_expired_upload_attempts,
    stage_document_uploads,
)
from app.config import Settings
from app.db.models import Claim, UploadAttempt
from app.storage import LocalDocumentStorage

MAX_FILES = 3
MAX_FILE_BYTES = 100_000
MAX_TOTAL_BYTES = 200_000
MAX_TOTAL_PAGES = 10
RATE_LIMIT = 5
TWO_PAGES = 2
TWO_DOCUMENTS = 2
SECOND_UPLOAD_ORDER = 2
SECOND_COMMIT_CALL = 2
SMALL_IMAGE_SIZE = (20, 20)
SIMULATED_STORAGE_FAILURE = "simulated storage failure"
SIMULATED_CLEANUP_FAILURE = "simulated cleanup failure"
SIMULATED_DATABASE_FAILURE = "simulated database failure"


def make_settings(storage: LocalDocumentStorage, **overrides: object) -> Settings:
    values: dict[str, Any] = {
        "document_storage_root": storage.root,
        "max_document_files": MAX_FILES,
        "max_document_file_bytes": MAX_FILE_BYTES,
        "max_document_total_bytes": MAX_TOTAL_BYTES,
        "max_document_total_pages": MAX_TOTAL_PAGES,
        "rate_limit_ip_per_minute": RATE_LIMIT,
        "rate_limit_employee_per_minute": RATE_LIMIT,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def make_upload(content: bytes, filename: str) -> UploadFile:
    return UploadFile(
        file=BytesIO(content),
        filename=filename,
        headers=Headers({"content-type": "application/octet-stream"}),
    )


def make_image(image_format: str = "PNG") -> bytes:
    buffer = BytesIO()
    Image.new("RGB", SMALL_IMAGE_SIZE, "white").save(buffer, format=image_format)
    return bytes(buffer.getvalue())


def make_pdf(page_count: int = 1) -> bytes:
    document = pymupdf.open()
    for page_number in range(page_count):
        page = document.new_page()
        page.insert_text((72, 72), f"Synthetic page {page_number + 1}")
    content = document.tobytes()
    document.close()
    return bytes(content)


async def upload_attempt_rows(db_session) -> list[tuple[str, str, object]]:
    result = await db_session.execute(
        text("SELECT state, storage_prefix, claim_id FROM upload_attempts")
    )
    return [tuple(row) for row in result.all()]


async def count_claims(db_session) -> int:
    count = await db_session.scalar(text("SELECT count(*) FROM claims"))
    assert count is not None
    return int(count)


def stored_files_exist(storage: LocalDocumentStorage) -> bool:
    if not storage.root.exists():
        return False
    return any(path.is_file() for path in storage.root.rglob("*"))


class FailingWriteStorage:
    def __init__(self, delegate: LocalDocumentStorage, fail_on_write: int) -> None:
        self.delegate = delegate
        self.fail_on_write = fail_on_write
        self.write_count = 0

    async def write(self, key: str, content: bytes) -> None:
        self.write_count += 1
        if self.write_count == self.fail_on_write:
            raise OSError(SIMULATED_STORAGE_FAILURE)
        await self.delegate.write(key, content)

    async def open_writer(self, key: str):
        return await self.delegate.open_writer(key)

    async def read(self, key: str) -> bytes:
        return await self.delegate.read(key)

    async def delete_prefix(self, prefix: str) -> None:
        await self.delegate.delete_prefix(prefix)

    async def exists(self, key: str) -> bool:
        return await self.delegate.exists(key)


class FailingDeleteStorage:
    def __init__(self, delegate: LocalDocumentStorage) -> None:
        self.delegate = delegate

    async def write(self, key: str, content: bytes) -> None:
        await self.delegate.write(key, content)

    async def open_writer(self, key: str):
        return await self.delegate.open_writer(key)

    async def read(self, key: str) -> bytes:
        return await self.delegate.read(key)

    async def delete_prefix(self, _prefix: str) -> None:
        raise OSError(SIMULATED_CLEANUP_FAILURE)

    async def exists(self, key: str) -> bool:
        return await self.delegate.exists(key)


async def test_uploads_are_validated_and_staged_with_generated_keys(
    db_session,
    document_storage: LocalDocumentStorage,
):
    pdf = make_pdf(page_count=TWO_PAGES)
    image = make_image()
    config = make_settings(document_storage)

    staged = await stage_document_uploads(
        db_session,
        [
            make_upload(pdf, "../../prescription.pdf"),
            make_upload(image, r"C:\sensitive\scan.png"),
        ],
        storage=document_storage,
        config=config,
    )

    assert staged.storage_prefix == f"uploads/{staged.attempt_id}"
    assert len(staged.documents) == TWO_DOCUMENTS
    first, second = staged.documents
    assert first.original_filename == "prescription.pdf"
    assert first.media_type == "application/pdf"
    assert first.size_bytes == len(pdf)
    assert first.sha256 == hashlib.sha256(pdf).hexdigest()
    assert first.page_count == TWO_PAGES
    assert first.upload_order == 1
    assert second.original_filename == "scan.png"
    assert second.media_type == "image/png"
    assert second.size_bytes == len(image)
    assert second.sha256 == hashlib.sha256(image).hexdigest()
    assert second.page_count == 1
    assert second.upload_order == SECOND_UPLOAD_ORDER
    assert "prescription" not in first.storage_key
    assert "sensitive" not in second.storage_key
    assert first.storage_key.startswith(f"{staged.storage_prefix}/")
    assert second.storage_key.startswith(f"{staged.storage_prefix}/")

    first_path = document_storage.root / Path(*first.storage_key.split("/"))
    second_path = document_storage.root / Path(*second.storage_key.split("/"))
    assert first_path.read_bytes() == pdf
    assert second_path.read_bytes() == image

    attempt = await db_session.get(UploadAttempt, staged.attempt_id)
    assert attempt is not None
    assert attempt.state == "PROMOTING"
    assert attempt.claim_id is None
    assert attempt.storage_prefix == staged.storage_prefix
    assert attempt.lease_expires_at > attempt.created_at
    assert await count_claims(db_session) == 0


async def test_missing_files_and_too_many_files_create_no_attempt(
    db_session,
    document_storage: LocalDocumentStorage,
):
    config = make_settings(document_storage, max_document_files=1)

    with pytest.raises(ClaimSubmissionError) as no_files:
        await stage_document_uploads(
            db_session,
            [],
            storage=document_storage,
            config=config,
        )
    assert no_files.value.code is ClaimErrorCode.INVALID_REQUEST

    with pytest.raises(ClaimSubmissionError) as too_many:
        await stage_document_uploads(
            db_session,
            [
                make_upload(make_image(), "one.png"),
                make_upload(make_image(), "two.png"),
            ],
            storage=document_storage,
            config=config,
        )
    assert too_many.value.code is ClaimErrorCode.TOO_MANY_DOCUMENTS
    assert await upload_attempt_rows(db_session) == []
    assert not stored_files_exist(document_storage)


async def test_per_file_size_limit_is_enforced_and_staged_files_are_removed(
    db_session,
    document_storage: LocalDocumentStorage,
):
    content = make_image()
    config = make_settings(
        document_storage,
        max_document_file_bytes=len(content) - 1,
        max_document_total_bytes=10 * len(content),
    )

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await stage_document_uploads(
            db_session,
            [make_upload(content, "large.png")],
            storage=document_storage,
            config=config,
        )

    assert exc_info.value.code is ClaimErrorCode.UPLOAD_TOO_LARGE
    assert "per-file" in exc_info.value.message
    rows = await upload_attempt_rows(db_session)
    assert len(rows) == 1
    assert rows[0][0] == "ABANDONED"
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_total_size_limit_cleans_up_previously_staged_documents(
    db_session,
    document_storage: LocalDocumentStorage,
):
    content = make_image()
    config = make_settings(
        document_storage,
        max_document_file_bytes=len(content) + 1,
        max_document_total_bytes=(2 * len(content)) - 1,
    )

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await stage_document_uploads(
            db_session,
            [
                make_upload(content, "one.png"),
                make_upload(content, "two.png"),
            ],
            storage=document_storage,
            config=config,
        )

    assert exc_info.value.code is ClaimErrorCode.UPLOAD_TOO_LARGE
    assert "total" in exc_info.value.message
    rows = await upload_attempt_rows(db_session)
    assert len(rows) == 1
    assert rows[0][0] == "ABANDONED"
    assert not stored_files_exist(document_storage)


async def test_total_page_limit_is_enforced_across_documents(
    db_session,
    document_storage: LocalDocumentStorage,
):
    config = make_settings(document_storage, max_document_total_pages=TWO_PAGES)

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await stage_document_uploads(
            db_session,
            [
                make_upload(make_pdf(page_count=TWO_PAGES), "two-pages.pdf"),
                make_upload(make_image(), "one-page.png"),
            ],
            storage=document_storage,
            config=config,
        )

    assert exc_info.value.code is ClaimErrorCode.TOO_MANY_PAGES
    rows = await upload_attempt_rows(db_session)
    assert len(rows) == 1
    assert rows[0][0] == "ABANDONED"
    assert not stored_files_exist(document_storage)


async def test_invalid_later_document_cleans_up_earlier_staged_document(
    db_session,
    document_storage: LocalDocumentStorage,
):
    corrupt_image = b"\x89PNG\r\n\x1a\ncorrupt"

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await stage_document_uploads(
            db_session,
            [
                make_upload(make_image(), "valid.png"),
                make_upload(corrupt_image, "corrupt.png"),
            ],
            storage=document_storage,
            config=make_settings(document_storage),
        )

    assert exc_info.value.code is ClaimErrorCode.INVALID_DOCUMENT
    rows = await upload_attempt_rows(db_session)
    assert len(rows) == 1
    assert rows[0][0] == "ABANDONED"
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_storage_failure_returns_unavailable_and_cleans_up_staged_files(
    db_session,
    document_storage: LocalDocumentStorage,
):
    storage = FailingWriteStorage(document_storage, fail_on_write=2)

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await stage_document_uploads(
            db_session,
            [
                make_upload(make_image(), "one.png"),
                make_upload(make_image(), "two.png"),
            ],
            storage=storage,
            config=make_settings(document_storage),
        )

    assert exc_info.value.code is ClaimErrorCode.SUBMISSION_UNAVAILABLE
    rows = await upload_attempt_rows(db_session)
    assert len(rows) == 1
    assert rows[0][0] == "ABANDONED"
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_staging_commit_failure_returns_unavailable_and_cleans_up(
    db_session,
    document_storage: LocalDocumentStorage,
    monkeypatch: pytest.MonkeyPatch,
):
    original_commit = db_session.commit
    commit_calls = 0

    async def failing_commit() -> None:
        nonlocal commit_calls
        commit_calls += 1
        if commit_calls == SECOND_COMMIT_CALL:
            raise SQLAlchemyError(SIMULATED_DATABASE_FAILURE)
        await original_commit()

    monkeypatch.setattr(db_session, "commit", failing_commit)

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await stage_document_uploads(
            db_session,
            [make_upload(make_image(), "one.png")],
            storage=document_storage,
            config=make_settings(document_storage),
        )

    assert exc_info.value.code is ClaimErrorCode.SUBMISSION_UNAVAILABLE
    rows = await upload_attempt_rows(db_session)
    assert len(rows) == 1
    assert rows[0][0] == "ABANDONED"
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_initial_attempt_commit_failure_writes_no_files(
    db_session,
    document_storage: LocalDocumentStorage,
    monkeypatch: pytest.MonkeyPatch,
):
    async def failing_commit() -> None:
        raise SQLAlchemyError(SIMULATED_DATABASE_FAILURE)

    monkeypatch.setattr(db_session, "commit", failing_commit)

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await stage_document_uploads(
            db_session,
            [make_upload(make_image(), "one.png")],
            storage=document_storage,
            config=make_settings(document_storage),
        )

    assert exc_info.value.code is ClaimErrorCode.SUBMISSION_UNAVAILABLE
    assert await upload_attempt_rows(db_session) == []
    assert not stored_files_exist(document_storage)


async def test_expired_upload_attempt_is_reconciled_after_lease(
    db_session,
    document_storage: LocalDocumentStorage,
):
    staged = await stage_document_uploads(
        db_session,
        [make_upload(make_image(), "one.png")],
        storage=document_storage,
        config=make_settings(document_storage),
    )
    document = staged.documents[0]
    assert await document_storage.exists(document.storage_key)

    reconciled = await reconcile_expired_upload_attempts(
        db_session,
        storage=document_storage,
        now=staged.lease_expires_at + timedelta(seconds=1),
    )

    assert reconciled == 1
    assert not await document_storage.exists(document.storage_key)
    attempt = await db_session.get(UploadAttempt, staged.attempt_id)
    assert attempt is not None
    assert attempt.state == "ABANDONED"


async def test_unexpired_and_committed_attempts_are_not_reconciled(
    db_session,
    document_storage: LocalDocumentStorage,
):
    staged = await stage_document_uploads(
        db_session,
        [make_upload(make_image(), "active.png")],
        storage=document_storage,
        config=make_settings(document_storage),
    )
    active_document = staged.documents[0]

    now = staged.lease_expires_at + timedelta(seconds=1)
    assert (
        await reconcile_expired_upload_attempts(
            db_session,
            storage=document_storage,
            now=staged.lease_expires_at - timedelta(seconds=1),
        )
        == 0
    )
    assert await document_storage.exists(active_document.storage_key)

    claim = Claim.model_validate(
        {
            "id": uuid4(),
            "employee_id": "EMP001",
            "patient_id": "EMP001",
            "category": "CONSULTATION",
            "treatment_date": "2024-11-01",
            "claimed_amount_minor": 15_000,
            "currency": "INR",
            "status": "VALIDATING_DOCUMENTS",
            "policy_id": "POLICY-1",
            "policy_version": "v1",
            "policy_content_hash": "a" * 64,
            "idempotency_key": f"submission-{uuid4()}",
            "request_digest": "b" * 64,
        }
    )
    committed_prefix = f"uploads/{uuid4()}"
    committed_key = f"{committed_prefix}/documents/{uuid4()}"
    await document_storage.write(committed_key, b"committed")
    old_created = now - timedelta(hours=2)
    db_session.add(claim)
    db_session.add(
        UploadAttempt(
            id=uuid4(),
            state="COMMITTED",
            claim_id=claim.id,
            storage_prefix=committed_prefix,
            lease_expires_at=old_created + timedelta(hours=1),
            created_at=old_created,
            updated_at=old_created,
        )
    )
    await db_session.commit()

    reconciled = await reconcile_expired_upload_attempts(
        db_session,
        storage=document_storage,
        now=now,
    )

    assert reconciled == 1
    assert not await document_storage.exists(active_document.storage_key)
    assert await document_storage.exists(committed_key)
    committed_attempt = (
        await db_session.execute(
            text("SELECT state FROM upload_attempts WHERE claim_id = :claim_id"),
            {"claim_id": claim.id},
        )
    ).scalar_one()
    assert committed_attempt == "COMMITTED"


async def test_reconcile_leaves_attempt_active_when_cleanup_fails(
    db_session,
    document_storage: LocalDocumentStorage,
):
    staged = await stage_document_uploads(
        db_session,
        [make_upload(make_image(), "one.png")],
        storage=document_storage,
        config=make_settings(document_storage),
    )
    failing_storage = FailingDeleteStorage(document_storage)

    with pytest.raises(OSError):
        await reconcile_expired_upload_attempts(
            db_session,
            storage=failing_storage,
            now=staged.lease_expires_at + timedelta(seconds=1),
        )

    attempt = await db_session.get(UploadAttempt, staged.attempt_id)
    assert attempt is not None
    assert attempt.state == "PROMOTING"
    document = staged.documents[0]
    assert await document_storage.exists(document.storage_key)
