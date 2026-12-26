from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from datetime import date
from io import BytesIO
from typing import Any

import pytest
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.requests import Request

from app.app_settings import Settings
from app.claims.claim_contracts import (
    ClaimErrorCode,
    ClaimStatus,
    ClaimSubmissionError,
    ClaimSubmissionResponse,
)
from app.claims.claim_submission_receiver import StagedClaimSubmission, ingest_claim_submission
from app.claims.claim_submission_saver import persist_claim_submission
from app.db.db_connection import create_session_factory
from app.db.db_tables import Claim, ClaimEvent, Document, UploadAttempt
from app.document_storage import LocalDocumentStorage
from app.policy.policy_catalog import load_catalog
from app.policy.policy_resolution import (
    ResolutionError,
    ResolutionErrorCode,
    build_claim_policy_context,
)

CATALOG = load_catalog()
BOUNDARY = "plum-persistence-boundary"
EMPLOYEE_ID = "EMP001"
SECOND_EMPLOYEE_ID = "EMP002"
PATIENT_ID = "DEP001"
CATEGORY = "CONSULTATION"
TREATMENT_DATE = "2024-11-01"
TREATMENT_DATE_VALUE = date(2024, 11, 1)
CLAIMED_AMOUNT = "1250.50"
SECOND_CLAIMED_AMOUNT = "1250.51"
CLAIMED_AMOUNT_MINOR = 125050
CURRENCY = "INR"
IDEMPOTENCY_KEY = "persistence-001"
CONCURRENCY_TIMEOUT_SECONDS = 5.0
EXPECTED_CONCURRENT_RESPONSES = 2
MAX_FILES = 10
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_TOTAL_PAGES = 50
MAX_REQUEST_BODY_BYTES = 52 * 1024 * 1024
MAX_FORM_FIELD_BYTES = 4096
RATE_LIMIT = 5
SMALL_IMAGE_SIZE = (20, 20)
SHA256_HEX_LENGTH = 64
FIRST_PROMOTE_CALL = 1
FIRST_COMMIT_CALL = 1
EXPECTED_COMMIT_CALLS = 2
SIMULATED_STORAGE_FAILURE = "simulated storage failure"
SIMULATED_DATABASE_FAILURE = "simulated database failure"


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


def build_submission_body(
    files: Sequence[tuple[str, bytes, str]],
    *,
    employee_id: str = EMPLOYEE_ID,
    patient_id: str = PATIENT_ID,
    category: str = CATEGORY,
    treatment_date: str = TREATMENT_DATE,
    claimed_amount: str = CLAIMED_AMOUNT,
    currency: str = CURRENCY,
    idempotency_key: str = IDEMPOTENCY_KEY,
) -> bytes:
    fields = [
        ("employee_id", employee_id),
        ("patient_id", patient_id),
        ("category", category),
        ("treatment_date", treatment_date),
        ("claimed_amount", claimed_amount),
        ("currency", currency),
        ("idempotency_key", idempotency_key),
    ]
    parts: list[bytes] = []
    for name, value in fields:
        parts.append(
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        )
        parts.append(value.encode())
        parts.append(b"\r\n")
    for filename, content, declared_media_type in files:
        parts.append(
            (
                f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="files"; '
                f'filename="{filename}"\r\n'
                f"Content-Type: {declared_media_type}\r\n\r\n"
            ).encode()
        )
        parts.append(content)
        parts.append(b"\r\n")
    parts.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(parts)


def make_request(body: bytes, *, chunks: Sequence[bytes] | None = None) -> Request:
    pieces = list(chunks) if chunks is not None else [body]
    index = 0

    async def receive() -> dict[str, object]:
        nonlocal index
        if index < len(pieces):
            piece = pieces[index]
            index += 1
            return {
                "type": "http.request",
                "body": piece,
                "more_body": index < len(pieces),
            }
        return {"type": "http.request", "body": b"", "more_body": False}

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
        "headers": [(b"content-type", f"multipart/form-data; boundary={BOUNDARY}".encode())],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    return Request(scope, receive)


async def stage_submission(
    db_session: AsyncSession,
    storage: LocalDocumentStorage,
    *,
    files: Sequence[tuple[str, bytes, str]] | None = None,
    employee_id: str = EMPLOYEE_ID,
    patient_id: str = PATIENT_ID,
    category: str = CATEGORY,
    treatment_date: str = TREATMENT_DATE,
    claimed_amount: str = CLAIMED_AMOUNT,
    currency: str = CURRENCY,
    idempotency_key: str = IDEMPOTENCY_KEY,
) -> tuple[StagedClaimSubmission, list[bytes]]:
    if files is None:
        image = make_image()
        files = [("scan.png", image, "application/octet-stream")]
    body = build_submission_body(
        files,
        employee_id=employee_id,
        patient_id=patient_id,
        category=category,
        treatment_date=treatment_date,
        claimed_amount=claimed_amount,
        currency=currency,
        idempotency_key=idempotency_key,
    )
    chunk_size = 31
    chunks = [body[index : index + chunk_size] for index in range(0, len(body), chunk_size)]
    staged = await ingest_claim_submission(
        make_request(body, chunks=chunks),
        db_session,
        storage=storage,
        config=make_settings(storage),
    )
    return staged, [content for _filename, content, _declared_type in files]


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


def stored_files_exist(storage: LocalDocumentStorage) -> bool:
    return bool(stored_file_keys(storage))


class InstrumentedStorage:
    def __init__(
        self,
        delegate: LocalDocumentStorage,
        *,
        fail_promote_call: int | None = None,
        fail_after_promote: bool = False,
    ) -> None:
        self.delegate = delegate
        self.fail_promote_call = fail_promote_call
        self.fail_after_promote = fail_after_promote
        self.promote_calls = 0
        self.promoted_keys: list[str] = []

    async def write(self, key: str, content: bytes) -> None:
        await self.delegate.write(key, content)

    async def open_writer(self, key: str):
        return await self.delegate.open_writer(key)

    async def read(self, key: str) -> bytes:
        return await self.delegate.read(key)

    async def promote(self, source_key: str, destination_key: str) -> None:
        self.promote_calls += 1
        should_fail = self.promote_calls == self.fail_promote_call
        if should_fail and not self.fail_after_promote:
            raise OSError(SIMULATED_STORAGE_FAILURE)
        await self.delegate.promote(source_key, destination_key)
        self.promoted_keys.append(destination_key)
        if should_fail and self.fail_after_promote:
            raise OSError(SIMULATED_STORAGE_FAILURE)

    async def delete_prefix(self, prefix: str) -> None:
        await self.delegate.delete_prefix(prefix)

    async def exists(self, key: str) -> bool:
        return await self.delegate.exists(key)


class SynchronizedStorage(InstrumentedStorage):
    def __init__(
        self,
        delegate: LocalDocumentStorage,
        barrier: asyncio.Barrier,
    ) -> None:
        super().__init__(delegate)
        self.barrier = barrier
        self.waited = False

    async def promote(self, source_key: str, destination_key: str) -> None:
        if not self.waited:
            self.waited = True
            await asyncio.wait_for(
                self.barrier.wait(),
                timeout=CONCURRENCY_TIMEOUT_SECONDS,
            )
        await super().promote(source_key, destination_key)


async def test_valid_submission_persists_claim_documents_event_and_attempt(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    staged, images = await stage_submission(db_session, document_storage)
    image = images[0]

    response = await persist_claim_submission(
        staged,
        db_session,
        storage=document_storage,
        catalog=CATALOG,
    )

    assert response.model_dump(mode="json") == {
        "claim_id": str(response.claim_id),
        "status": ClaimStatus.VALIDATING_DOCUMENTS.value,
    }
    claim = await db_session.get(Claim, response.claim_id)
    expected_policy = build_claim_policy_context(
        CATALOG,
        EMPLOYEE_ID,
        TREATMENT_DATE_VALUE,
        PATIENT_ID,
    )
    assert claim is not None
    assert claim.employee_id == EMPLOYEE_ID
    assert claim.patient_id == PATIENT_ID
    assert claim.category == CATEGORY
    assert claim.treatment_date == TREATMENT_DATE_VALUE
    assert claim.claimed_amount_minor == CLAIMED_AMOUNT_MINOR
    assert claim.currency == CURRENCY
    assert claim.status == ClaimStatus.VALIDATING_DOCUMENTS.value
    assert claim.policy_id == expected_policy.policy_id
    assert claim.policy_version == expected_policy.version
    assert claim.policy_content_hash == expected_policy.content_hash
    assert claim.idempotency_key == IDEMPOTENCY_KEY
    assert len(claim.request_digest) == SHA256_HEX_LENGTH

    documents = list((await db_session.execute(select(Document))).scalars())
    assert len(documents) == 1
    document = documents[0]
    assert document.claim_id == response.claim_id
    assert document.original_filename == "scan.png"
    assert document.media_type == "image/png"
    assert document.size_bytes == len(image)
    assert document.sha256 == hashlib.sha256(image).hexdigest()
    assert document.page_count == 1
    assert document.upload_order == 1
    assert document.storage_key.startswith(f"claims/{response.claim_id}/documents/")
    assert "scan" not in document.storage_key
    assert await document_storage.exists(document.storage_key)
    assert await document_storage.read(document.storage_key) == image
    assert not await document_storage.exists(staged.upload.documents[0].storage_key)
    assert not list(document_storage.root.rglob(".upload-*.tmp"))

    events = list((await db_session.execute(select(ClaimEvent))).scalars())
    assert len(events) == 1
    event = events[0]
    assert event.claim_id == response.claim_id
    assert event.actor == "MEMBER"
    assert event.event_type == "CLAIM_SUBMITTED"
    assert event.payload == {"status": ClaimStatus.VALIDATING_DOCUMENTS.value}

    attempt = await db_session.get(UploadAttempt, staged.upload.attempt_id)
    assert attempt is not None
    assert attempt.state == "COMMITTED"
    assert attempt.claim_id == response.claim_id
    assert attempt.storage_prefix == staged.upload.storage_prefix


async def test_missing_policy_rejects_submission_and_cleans_up_staged_files(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    staged, _images = await stage_submission(
        db_session,
        document_storage,
        treatment_date="2026-04-01",
    )

    with pytest.raises(ResolutionError) as exc_info:
        await persist_claim_submission(
            staged,
            db_session,
            storage=document_storage,
            catalog=CATALOG,
        )

    assert exc_info.value.code is ResolutionErrorCode.TREATMENT_DATE_OUTSIDE_COVERAGE
    assert await row_count(db_session, Claim) == 0
    assert await row_count(db_session, Document) == 0
    assert await row_count(db_session, ClaimEvent) == 0
    attempt = await db_session.get(UploadAttempt, staged.upload.attempt_id)
    assert attempt is not None
    assert attempt.state == "ABANDONED"
    assert attempt.claim_id is None
    assert not stored_files_exist(document_storage)


async def test_storage_failure_before_promotion_rolls_back_and_cleans_up(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    staged, _images = await stage_submission(db_session, document_storage)
    storage = InstrumentedStorage(
        document_storage,
        fail_promote_call=FIRST_PROMOTE_CALL,
        fail_after_promote=False,
    )

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await persist_claim_submission(
            staged,
            db_session,
            storage=storage,
            catalog=CATALOG,
        )

    assert exc_info.value.code is ClaimErrorCode.SUBMISSION_UNAVAILABLE
    assert storage.promote_calls == FIRST_PROMOTE_CALL
    assert storage.promoted_keys == []
    assert await row_count(db_session, Claim) == 0
    assert await row_count(db_session, Document) == 0
    assert await row_count(db_session, ClaimEvent) == 0
    attempt = await db_session.get(UploadAttempt, staged.upload.attempt_id)
    assert attempt is not None
    assert attempt.state == "ABANDONED"
    assert attempt.claim_id is None
    assert not stored_files_exist(document_storage)


async def test_storage_failure_after_promotion_removes_promoted_and_staged_files(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    staged, _images = await stage_submission(db_session, document_storage)
    storage = InstrumentedStorage(
        document_storage,
        fail_promote_call=FIRST_PROMOTE_CALL,
        fail_after_promote=True,
    )

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await persist_claim_submission(
            staged,
            db_session,
            storage=storage,
            catalog=CATALOG,
        )

    assert exc_info.value.code is ClaimErrorCode.SUBMISSION_UNAVAILABLE
    assert storage.promote_calls == FIRST_PROMOTE_CALL
    assert len(storage.promoted_keys) == 1
    assert storage.promoted_keys[0].startswith("claims/")
    assert not await document_storage.exists(storage.promoted_keys[0])
    assert not stored_files_exist(document_storage)
    assert await row_count(db_session, Claim) == 0
    assert await row_count(db_session, Document) == 0
    assert await row_count(db_session, ClaimEvent) == 0
    attempt = await db_session.get(UploadAttempt, staged.upload.attempt_id)
    assert attempt is not None
    assert attempt.state == "ABANDONED"
    assert attempt.claim_id is None


async def test_database_commit_failure_rolls_back_and_removes_promoted_files(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
    monkeypatch: pytest.MonkeyPatch,
):
    staged, _images = await stage_submission(db_session, document_storage)
    storage = InstrumentedStorage(document_storage)
    original_commit = db_session.commit
    commit_calls = 0
    promoted_files_ready_at_commit = False

    async def failing_commit() -> None:
        nonlocal commit_calls, promoted_files_ready_at_commit
        commit_calls += 1
        if commit_calls == FIRST_COMMIT_CALL:
            promoted_files_ready_at_commit = bool(storage.promoted_keys)
            for key in storage.promoted_keys:
                if not await document_storage.exists(key):
                    promoted_files_ready_at_commit = False
            raise SQLAlchemyError(SIMULATED_DATABASE_FAILURE)
        await original_commit()

    monkeypatch.setattr(db_session, "commit", failing_commit)

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await persist_claim_submission(
            staged,
            db_session,
            storage=storage,
            catalog=CATALOG,
        )

    assert exc_info.value.code is ClaimErrorCode.SUBMISSION_UNAVAILABLE
    assert commit_calls == EXPECTED_COMMIT_CALLS
    assert promoted_files_ready_at_commit
    assert await row_count(db_session, Claim) == 0
    assert await row_count(db_session, Document) == 0
    assert await row_count(db_session, ClaimEvent) == 0
    attempt = await db_session.get(UploadAttempt, staged.upload.attempt_id)
    assert attempt is not None
    assert attempt.state == "ABANDONED"
    assert attempt.claim_id is None
    assert not stored_files_exist(document_storage)


async def test_equivalent_submission_replays_claim_ignoring_filename_mime_and_order(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    first_image = make_image("white")
    second_image = make_image("black")
    staged_first, _ = await stage_submission(
        db_session,
        document_storage,
        files=[
            ("first-scan.png", first_image, "application/octet-stream"),
            ("second-scan.png", second_image, "image/jpeg"),
        ],
    )
    first_response = await persist_claim_submission(
        staged_first,
        db_session,
        storage=document_storage,
        catalog=CATALOG,
    )
    staged_retry, _ = await stage_submission(
        db_session,
        document_storage,
        files=[
            ("renamed-b.png", second_image, "application/pdf"),
            ("renamed-a.png", first_image, "image/webp"),
        ],
    )

    retry_response = await persist_claim_submission(
        staged_retry,
        db_session,
        storage=document_storage,
        catalog=CATALOG,
    )

    assert retry_response == first_response
    assert await row_count(db_session, Claim) == 1
    assert await row_count(db_session, ClaimEvent) == 1
    documents = sorted(
        (await db_session.execute(select(Document))).scalars(),
        key=lambda document: document.upload_order,
    )
    assert [document.original_filename for document in documents] == [
        "first-scan.png",
        "second-scan.png",
    ]
    assert stored_file_keys(document_storage) == {
        document.storage_key for document in documents
    }
    first_attempt = await db_session.get(UploadAttempt, staged_first.upload.attempt_id)
    assert first_attempt is not None
    assert first_attempt.state == "COMMITTED"
    assert first_attempt.claim_id == first_response.claim_id
    retry_attempt = await db_session.get(UploadAttempt, staged_retry.upload.attempt_id)
    assert retry_attempt is not None
    assert retry_attempt.state == "ABANDONED"
    assert retry_attempt.claim_id is None


async def test_same_key_with_different_employee_returns_conflict(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    staged_first, _ = await stage_submission(db_session, document_storage)
    first_response = await persist_claim_submission(
        staged_first,
        db_session,
        storage=document_storage,
        catalog=CATALOG,
    )
    staged_conflict, _ = await stage_submission(
        db_session,
        document_storage,
        employee_id=SECOND_EMPLOYEE_ID,
        patient_id=SECOND_EMPLOYEE_ID,
    )

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await persist_claim_submission(
            staged_conflict,
            db_session,
            storage=document_storage,
            catalog=CATALOG,
        )

    assert exc_info.value.code is ClaimErrorCode.IDEMPOTENCY_CONFLICT
    assert await row_count(db_session, Claim) == 1
    assert await row_count(db_session, ClaimEvent) == 1
    documents = list((await db_session.execute(select(Document))).scalars())
    assert len(documents) == 1
    assert stored_file_keys(document_storage) == {documents[0].storage_key}
    conflict_attempt = await db_session.get(
        UploadAttempt,
        staged_conflict.upload.attempt_id,
    )
    assert conflict_attempt is not None
    assert conflict_attempt.state == "ABANDONED"
    assert conflict_attempt.claim_id is None
    stored_claim = await db_session.get(Claim, first_response.claim_id)
    assert stored_claim is not None
    assert stored_claim.employee_id == EMPLOYEE_ID


async def test_same_key_with_different_claim_details_returns_conflict(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    staged_first, _ = await stage_submission(db_session, document_storage)
    await persist_claim_submission(
        staged_first,
        db_session,
        storage=document_storage,
        catalog=CATALOG,
    )
    staged_conflict, _ = await stage_submission(
        db_session,
        document_storage,
        claimed_amount=SECOND_CLAIMED_AMOUNT,
    )

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await persist_claim_submission(
            staged_conflict,
            db_session,
            storage=document_storage,
            catalog=CATALOG,
        )

    assert exc_info.value.code is ClaimErrorCode.IDEMPOTENCY_CONFLICT
    assert await row_count(db_session, Claim) == 1
    assert await row_count(db_session, ClaimEvent) == 1
    documents = list((await db_session.execute(select(Document))).scalars())
    assert len(documents) == 1
    assert stored_file_keys(document_storage) == {documents[0].storage_key}


async def test_same_key_with_different_files_returns_conflict(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    first_image = make_image("white")
    staged_first, _ = await stage_submission(
        db_session,
        document_storage,
        files=[("scan.png", first_image, "image/png")],
    )
    await persist_claim_submission(
        staged_first,
        db_session,
        storage=document_storage,
        catalog=CATALOG,
    )
    staged_conflict, _ = await stage_submission(
        db_session,
        document_storage,
        files=[("scan.png", make_image("black"), "image/png")],
    )

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await persist_claim_submission(
            staged_conflict,
            db_session,
            storage=document_storage,
            catalog=CATALOG,
        )

    assert exc_info.value.code is ClaimErrorCode.IDEMPOTENCY_CONFLICT
    assert await row_count(db_session, Claim) == 1
    assert await row_count(db_session, ClaimEvent) == 1
    documents = list((await db_session.execute(select(Document))).scalars())
    assert len(documents) == 1
    assert documents[0].sha256 == hashlib.sha256(first_image).hexdigest()
    assert stored_file_keys(document_storage) == {documents[0].storage_key}
    assert await document_storage.read(documents[0].storage_key) == first_image


async def run_concurrent_submissions(
    db_engine: AsyncEngine,
    document_storage: LocalDocumentStorage,
    *,
    first_files: Sequence[tuple[str, bytes, str]],
    second_files: Sequence[tuple[str, bytes, str]],
    first_employee_id: str = EMPLOYEE_ID,
    second_employee_id: str = EMPLOYEE_ID,
    first_patient_id: str = PATIENT_ID,
    second_patient_id: str = PATIENT_ID,
) -> tuple[list[Any], StagedClaimSubmission, StagedClaimSubmission]:
    factory = create_session_factory(db_engine)
    barrier = asyncio.Barrier(2)
    async with factory() as first_session, factory() as second_session:
        staged_first, _ = await stage_submission(
            first_session,
            document_storage,
            files=first_files,
            employee_id=first_employee_id,
            patient_id=first_patient_id,
        )
        staged_second, _ = await stage_submission(
            second_session,
            document_storage,
            files=second_files,
            employee_id=second_employee_id,
            patient_id=second_patient_id,
        )
        first_storage = SynchronizedStorage(document_storage, barrier)
        second_storage = SynchronizedStorage(document_storage, barrier)
        results = list(
            await asyncio.gather(
                persist_claim_submission(
                    staged_first,
                    first_session,
                    storage=first_storage,
                    catalog=CATALOG,
                ),
                persist_claim_submission(
                    staged_second,
                    second_session,
                    storage=second_storage,
                    catalog=CATALOG,
                ),
                return_exceptions=True,
            )
        )
    return results, staged_first, staged_second


async def assert_single_persisted_claim(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
    staged_first: StagedClaimSubmission,
    staged_second: StagedClaimSubmission,
) -> tuple[Claim, list[Document]]:
    assert await row_count(db_session, Claim) == 1
    assert await row_count(db_session, ClaimEvent) == 1
    claims = list((await db_session.execute(select(Claim))).scalars())
    events = list((await db_session.execute(select(ClaimEvent))).scalars())
    documents = list((await db_session.execute(select(Document))).scalars())
    claim = claims[0]
    assert events[0].claim_id == claim.id
    assert stored_file_keys(document_storage) == {
        document.storage_key for document in documents
    }
    attempts = list((await db_session.execute(select(UploadAttempt))).scalars())
    assert {attempt.id for attempt in attempts} == {
        staged_first.upload.attempt_id,
        staged_second.upload.attempt_id,
    }
    committed = [attempt for attempt in attempts if attempt.state == "COMMITTED"]
    abandoned = [attempt for attempt in attempts if attempt.state == "ABANDONED"]
    assert len(committed) == 1
    assert len(abandoned) == 1
    assert committed[0].claim_id == claim.id
    assert abandoned[0].claim_id is None
    return claim, documents


async def test_concurrent_equivalent_submissions_return_one_claim(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    document_storage: LocalDocumentStorage,
):
    image = make_image()
    results, staged_first, staged_second = await run_concurrent_submissions(
        db_engine,
        document_storage,
        first_files=[("first.png", image, "application/octet-stream")],
        second_files=[("second.png", image, "image/jpeg")],
    )

    assert all(isinstance(result, ClaimSubmissionResponse) for result in results)
    responses = [result for result in results if isinstance(result, ClaimSubmissionResponse)]
    assert len(responses) == EXPECTED_CONCURRENT_RESPONSES
    assert responses[0].claim_id == responses[1].claim_id
    claim, documents = await assert_single_persisted_claim(
        db_session,
        document_storage,
        staged_first,
        staged_second,
    )
    assert claim.id == responses[0].claim_id
    assert len(documents) == 1


async def test_concurrent_same_key_different_employee_returns_one_conflict(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    document_storage: LocalDocumentStorage,
):
    image = make_image()
    results, staged_first, staged_second = await run_concurrent_submissions(
        db_engine,
        document_storage,
        first_files=[("first.png", image, "image/png")],
        second_files=[("second.png", image, "image/png")],
        first_employee_id=EMPLOYEE_ID,
        first_patient_id=PATIENT_ID,
        second_employee_id=SECOND_EMPLOYEE_ID,
        second_patient_id=SECOND_EMPLOYEE_ID,
    )

    responses = [result for result in results if isinstance(result, ClaimSubmissionResponse)]
    errors = [result for result in results if isinstance(result, ClaimSubmissionError)]
    assert len(responses) == 1
    assert len(errors) == 1
    assert errors[0].code is ClaimErrorCode.IDEMPOTENCY_CONFLICT
    claim, documents = await assert_single_persisted_claim(
        db_session,
        document_storage,
        staged_first,
        staged_second,
    )
    winner_index = next(
        index
        for index, result in enumerate(results)
        if isinstance(result, ClaimSubmissionResponse)
    )
    expected_employee_id = EMPLOYEE_ID if winner_index == 0 else SECOND_EMPLOYEE_ID
    assert claim.employee_id == expected_employee_id
    assert claim.id == responses[0].claim_id
    assert len(documents) == 1


async def test_concurrent_same_key_different_files_returns_one_conflict(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    document_storage: LocalDocumentStorage,
):
    first_image = make_image("white")
    second_image = make_image("black")
    results, staged_first, staged_second = await run_concurrent_submissions(
        db_engine,
        document_storage,
        first_files=[("scan.png", first_image, "image/png")],
        second_files=[("scan.png", second_image, "image/png")],
    )

    responses = [result for result in results if isinstance(result, ClaimSubmissionResponse)]
    errors = [result for result in results if isinstance(result, ClaimSubmissionError)]
    assert len(responses) == 1
    assert len(errors) == 1
    assert errors[0].code is ClaimErrorCode.IDEMPOTENCY_CONFLICT
    claim, documents = await assert_single_persisted_claim(
        db_session,
        document_storage,
        staged_first,
        staged_second,
    )
    winner_index = next(
        index
        for index, result in enumerate(results)
        if isinstance(result, ClaimSubmissionResponse)
    )
    expected_image = first_image if winner_index == 0 else second_image
    assert claim.id == responses[0].claim_id
    assert len(documents) == 1
    assert documents[0].sha256 == hashlib.sha256(expected_image).hexdigest()
    assert await document_storage.read(documents[0].storage_key) == expected_image
