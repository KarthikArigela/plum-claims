from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any
from uuid import uuid4

import pytest
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.requests import Request

from app.app_settings import Settings
from app.claims.claim_contracts import ClaimErrorCode, ClaimSubmissionError
from app.claims.claim_storage_crash_leftover_cleanup import reconcile_claim_storage
from app.claims.claim_submission_receiver import StagedClaimSubmission, ingest_claim_submission
from app.claims.claim_submission_saver import persist_claim_submission
from app.claims.temporary_upload_attempts import create_upload_attempt
from app.db.db_connection import create_session_factory
from app.db.db_tables import Claim, ClaimEvent, Document, UploadAttempt, utc_now
from app.document_storage import DocumentStorage, LocalDocumentStorage
from app.policy.policy_catalog import load_catalog

CATALOG = load_catalog()
BOUNDARY = "plum-reconciliation-boundary"
EMPLOYEE_ID = "EMP001"
PATIENT_ID = "DEP001"
CATEGORY = "CONSULTATION"
TREATMENT_DATE = "2024-11-01"
CLAIMED_AMOUNT = "1250.50"
CURRENCY = "INR"
IDEMPOTENCY_KEY = "reconciliation-001"
MAX_FILES = 10
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_TOTAL_PAGES = 50
MAX_REQUEST_BODY_BYTES = 52 * 1024 * 1024
MAX_FORM_FIELD_BYTES = 4096
RATE_LIMIT = 5
SMALL_IMAGE_SIZE = (20, 20)
OLD_TIMESTAMP = 946684800
EXPIRED_ATTEMPT_START = datetime(2020, 1, 1, 12, 0, tzinfo=UTC)
LEASE_MARGIN = timedelta(seconds=1)
EXPECTED_TWO_PREFIXES = 2


class SimulatedCrash(BaseException):
    pass


def make_settings(storage: LocalDocumentStorage) -> Settings:
    values: dict[str, Any] = {
        "document_storage_root": storage.root,
        "max_document_files": MAX_FILES,
        "max_document_file_bytes": MAX_FILE_BYTES,
        "max_document_total_bytes": MAX_TOTAL_BYTES,
        "max_document_total_pages": MAX_TOTAL_PAGES,
        "max_request_body_bytes": MAX_REQUEST_BODY_BYTES,
        "max_form_field_bytes": MAX_FORM_FIELD_BYTES,
        "rate_limit_ip_per_minute": RATE_LIMIT,
        "rate_limit_employee_per_minute": RATE_LIMIT,
    }
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def make_image(color: str = "white") -> bytes:
    buffer = BytesIO()
    Image.new("RGB", SMALL_IMAGE_SIZE, color).save(buffer, format="PNG")
    return bytes(buffer.getvalue())


def build_submission_body(image: bytes) -> bytes:
    fields = [
        ("employee_id", EMPLOYEE_ID),
        ("patient_id", PATIENT_ID),
        ("category", CATEGORY),
        ("treatment_date", TREATMENT_DATE),
        ("claimed_amount", CLAIMED_AMOUNT),
        ("currency", CURRENCY),
        ("idempotency_key", IDEMPOTENCY_KEY),
    ]
    parts: list[bytes] = []
    for name, value in fields:
        parts.append(
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        )
        parts.append(value.encode())
        parts.append(b"\r\n")
    parts.append(
        (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="files"; '
            f'filename="scan.png"\r\nContent-Type: image/png\r\n\r\n'
        ).encode()
    )
    parts.append(image)
    parts.append(b"\r\n")
    parts.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(parts)


def make_request(body: bytes) -> Request:
    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/claims",
        "raw_path": b"/claims",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-type", f"multipart/form-data; boundary={BOUNDARY}".encode()),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    return Request(scope, receive)


async def stage_submission(
    db_session: AsyncSession,
    storage: DocumentStorage,
    *,
    config_storage: LocalDocumentStorage | None = None,
    now: datetime | None = None,
) -> tuple[StagedClaimSubmission, bytes]:
    image = make_image()
    body = build_submission_body(image)
    staged = await ingest_claim_submission(
        make_request(body),
        db_session,
        storage=storage,
        config=make_settings(config_storage or storage),  # type: ignore[arg-type]
        now=now,
    )
    return staged, image


async def row_count(db_session: AsyncSession, model: type[Any]) -> int:
    count = await db_session.scalar(select(func.count()).select_from(model))
    assert count is not None
    return int(count)


def stored_file_keys(storage: LocalDocumentStorage) -> set[str]:
    if not storage.root.exists():
        return set()
    return {
        path.relative_to(storage.root).as_posix()
        for path in storage.root.rglob("*")
        if path.is_file()
    }


class AttemptObservingStorage:
    def __init__(
        self,
        delegate: LocalDocumentStorage,
        session_factory: Any,
    ) -> None:
        self.delegate = delegate
        self.session_factory = session_factory
        self.attempt_rows_at_open: list[int] = []

    async def write(self, key: str, content: bytes) -> None:
        await self.delegate.write(key, content)

    async def open_writer(self, key: str):
        async with self.session_factory() as check_session:
            count = await check_session.scalar(
                select(func.count()).select_from(UploadAttempt)
            )
            assert count is not None
            self.attempt_rows_at_open.append(int(count))
        return await self.delegate.open_writer(key)

    async def read(self, key: str) -> bytes:
        return await self.delegate.read(key)

    async def promote(self, source_key: str, destination_key: str) -> None:
        await self.delegate.promote(source_key, destination_key)

    async def delete_prefix(self, prefix: str) -> None:
        await self.delegate.delete_prefix(prefix)

    async def exists(self, key: str) -> bool:
        return await self.delegate.exists(key)

    async def list_keys(self, prefix: str) -> list[str]:
        return await self.delegate.list_keys(prefix)


class CrashBeforePromoteStorage:
    def __init__(self, delegate: LocalDocumentStorage) -> None:
        self.delegate = delegate

    async def write(self, key: str, content: bytes) -> None:
        await self.delegate.write(key, content)

    async def open_writer(self, key: str):
        return await self.delegate.open_writer(key)

    async def read(self, key: str) -> bytes:
        return await self.delegate.read(key)

    async def promote(self, _source_key: str, _destination_key: str) -> None:
        raise SimulatedCrash

    async def delete_prefix(self, prefix: str) -> None:
        await self.delegate.delete_prefix(prefix)

    async def exists(self, key: str) -> bool:
        return await self.delegate.exists(key)

    async def list_keys(self, prefix: str) -> list[str]:
        return await self.delegate.list_keys(prefix)


async def test_upload_attempt_is_committed_before_staged_file_is_opened(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    document_storage: LocalDocumentStorage,
):
    factory = create_session_factory(db_engine)
    storage = AttemptObservingStorage(document_storage, factory)

    await stage_submission(
        db_session,
        storage,
        config_storage=document_storage,
    )

    assert storage.attempt_rows_at_open == [1]


async def test_unexpired_promoting_attempt_is_not_reconciled(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    staged, _image = await stage_submission(db_session, document_storage)

    result = await reconcile_claim_storage(db_session, storage=document_storage)

    assert result.abandoned_attempts == 0
    assert result.cleaned_attempt_prefixes == 0
    assert result.removed_unreferenced_files == 0
    assert stored_file_keys(document_storage) == {
        staged.upload.documents[0].storage_key
    }
    attempt = await db_session.get(UploadAttempt, staged.upload.attempt_id)
    assert attempt is not None
    assert attempt.state == "PROMOTING"


async def test_reconciles_abandoned_expired_and_unreferenced_files(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    staged, image = await stage_submission(db_session, document_storage)
    await persist_claim_submission(
        staged,
        db_session,
        storage=document_storage,
        catalog=CATALOG,
    )
    document = (await db_session.execute(select(Document))).scalar_one()
    reference_key = document.storage_key

    abandoned_prefix = f"uploads/{uuid4()}"
    abandoned_key = f"{abandoned_prefix}/documents/{uuid4()}"
    abandoned_at = utc_now()
    abandoned_attempt = UploadAttempt(
        id=uuid4(),
        state="ABANDONED",
        claim_id=None,
        storage_prefix=abandoned_prefix,
        lease_expires_at=abandoned_at + timedelta(minutes=5),
        created_at=abandoned_at,
        updated_at=abandoned_at,
    )
    db_session.add(abandoned_attempt)
    await document_storage.write(abandoned_key, b"abandoned")

    expired_attempt = await create_upload_attempt(
        db_session,
        now=EXPIRED_ATTEMPT_START,
    )
    expired_key = f"{expired_attempt.storage_prefix}/documents/{uuid4()}"
    await document_storage.write(expired_key, b"expired")

    unreferenced_key = f"claims/{uuid4()}/documents/{uuid4()}"
    await document_storage.write(unreferenced_key, b"unreferenced")
    root_note_key = "notes/keep.txt"
    await document_storage.write(root_note_key, b"keep")

    root = document_storage.root.resolve()
    for key in (reference_key, root_note_key):
        os.utime(root.joinpath(*key.split("/")), (OLD_TIMESTAMP, OLD_TIMESTAMP))

    result = await reconcile_claim_storage(db_session, storage=document_storage)

    assert result.abandoned_attempts == 1
    assert result.cleaned_attempt_prefixes == EXPECTED_TWO_PREFIXES
    assert result.removed_unreferenced_files == 1
    assert stored_file_keys(document_storage) == {reference_key, root_note_key}
    assert await document_storage.read(reference_key) == image
    assert await row_count(db_session, Claim) == 1
    assert await row_count(db_session, Document) == 1
    stored_expired = await db_session.get(UploadAttempt, expired_attempt.id)
    assert stored_expired is not None
    assert stored_expired.state == "ABANDONED"
    stored_abandoned = await db_session.get(UploadAttempt, abandoned_attempt.id)
    assert stored_abandoned is not None
    assert stored_abandoned.state == "ABANDONED"


async def test_crash_before_promotion_leaves_cleanable_staged_files(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    staged, _image = await stage_submission(db_session, document_storage)
    crashing_storage = CrashBeforePromoteStorage(document_storage)

    with pytest.raises(SimulatedCrash):
        await persist_claim_submission(
            staged,
            db_session,
            storage=crashing_storage,
            catalog=CATALOG,
        )

    assert stored_file_keys(document_storage) == {
        staged.upload.documents[0].storage_key
    }
    assert await row_count(db_session, Claim) == 0

    result = await reconcile_claim_storage(
        db_session,
        storage=document_storage,
        now=staged.upload.lease_expires_at + LEASE_MARGIN,
    )

    assert result.abandoned_attempts == 1
    assert result.cleaned_attempt_prefixes == 1
    assert result.removed_unreferenced_files == 0
    assert stored_file_keys(document_storage) == set()
    assert await row_count(db_session, Claim) == 0
    assert await row_count(db_session, Document) == 0
    assert await row_count(db_session, ClaimEvent) == 0
    attempt = await db_session.get(UploadAttempt, staged.upload.attempt_id)
    assert attempt is not None
    assert attempt.state == "ABANDONED"


async def test_crash_between_promotion_and_commit_leaves_cleanable_final_files(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
    monkeypatch: pytest.MonkeyPatch,
):
    staged, _image = await stage_submission(db_session, document_storage)
    original_commit = db_session.commit

    async def crash_at_commit() -> None:
        raise SimulatedCrash

    monkeypatch.setattr(db_session, "commit", crash_at_commit)
    with pytest.raises(SimulatedCrash):
        await persist_claim_submission(
            staged,
            db_session,
            storage=document_storage,
            catalog=CATALOG,
        )
    monkeypatch.setattr(db_session, "commit", original_commit)
    await db_session.rollback()

    promoted_keys = stored_file_keys(document_storage)
    assert promoted_keys
    assert all(key.startswith("claims/") for key in promoted_keys)
    assert await row_count(db_session, Claim) == 0
    assert await row_count(db_session, Document) == 0
    assert await row_count(db_session, ClaimEvent) == 0

    result = await reconcile_claim_storage(
        db_session,
        storage=document_storage,
        now=staged.upload.lease_expires_at + LEASE_MARGIN,
    )

    assert result.abandoned_attempts == 1
    assert result.cleaned_attempt_prefixes == 1
    assert result.removed_unreferenced_files == len(promoted_keys)
    assert stored_file_keys(document_storage) == set()
    assert await row_count(db_session, Claim) == 0
    assert await row_count(db_session, Document) == 0
    assert await row_count(db_session, ClaimEvent) == 0
    attempt = await db_session.get(UploadAttempt, staged.upload.attempt_id)
    assert attempt is not None
    assert attempt.state == "ABANDONED"


async def test_crash_after_commit_leaves_complete_claim_and_files(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
    monkeypatch: pytest.MonkeyPatch,
):
    staged, image = await stage_submission(db_session, document_storage)
    original_commit = db_session.commit

    async def crash_after_commit() -> None:
        await original_commit()
        raise SimulatedCrash

    monkeypatch.setattr(db_session, "commit", crash_after_commit)
    with pytest.raises(SimulatedCrash):
        await persist_claim_submission(
            staged,
            db_session,
            storage=document_storage,
            catalog=CATALOG,
        )
    monkeypatch.setattr(db_session, "commit", original_commit)
    await db_session.rollback()

    result = await reconcile_claim_storage(
        db_session,
        storage=document_storage,
        now=staged.upload.lease_expires_at + timedelta(days=30),
    )

    assert result.abandoned_attempts == 0
    assert result.cleaned_attempt_prefixes == 0
    assert result.removed_unreferenced_files == 0
    assert await row_count(db_session, Claim) == 1
    assert await row_count(db_session, Document) == 1
    assert await row_count(db_session, ClaimEvent) == 1
    document = (await db_session.execute(select(Document))).scalar_one()
    assert stored_file_keys(document_storage) == {document.storage_key}
    assert await document_storage.read(document.storage_key) == image
    assert document.sha256 == hashlib.sha256(image).hexdigest()
    attempt = await db_session.get(UploadAttempt, staged.upload.attempt_id)
    assert attempt is not None
    assert attempt.state == "COMMITTED"
    assert attempt.claim_id == document.claim_id


async def test_expired_attempt_is_rejected_before_promotion(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    staged, _image = await stage_submission(
        db_session,
        document_storage,
        now=EXPIRED_ATTEMPT_START,
    )

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await persist_claim_submission(
            staged,
            db_session,
            storage=document_storage,
            catalog=CATALOG,
        )

    assert exc_info.value.code is ClaimErrorCode.SUBMISSION_UNAVAILABLE
    assert await row_count(db_session, Claim) == 0
    assert await row_count(db_session, Document) == 0
    assert await row_count(db_session, ClaimEvent) == 0
    assert stored_file_keys(document_storage) == set()
    attempt = await db_session.get(UploadAttempt, staged.upload.attempt_id)
    assert attempt is not None
    assert attempt.state == "ABANDONED"
