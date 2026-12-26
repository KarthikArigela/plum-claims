from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from datetime import date
from http import HTTPStatus
from io import BytesIO
from typing import Any

import pytest
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.requests import Request

from app.app_settings import Settings
from app.claims.claim_contracts import (
    ClaimErrorCode,
    ClaimSubmissionError,
    ClaimSubmissionResponse,
    http_status_for,
)
from app.claims.claim_submission_rate_limits import (
    enforce_submission_rate_limits,
    hash_rate_limit_subject,
    resolve_client_address,
)
from app.claims.claim_submission_receiver import ingest_claim_submission
from app.claims.claim_submission_saver import persist_claim_submission
from app.db.db_connection import create_database_engine, create_session_factory
from app.db.db_tables import Claim, ClaimEvent, Document, RateLimitBucket, UploadAttempt
from app.document_storage import LocalDocumentStorage
from app.policy.policy_catalog import load_catalog

CATALOG = load_catalog()
BOUNDARY = "plum-rate-limit-boundary"
EMPLOYEE_ID = "EMP001"
SECOND_EMPLOYEE_ID = "EMP002"
PATIENT_ID = "DEP001"
CATEGORY = "CONSULTATION"
TREATMENT_DATE = "2024-11-01"
CLAIMED_AMOUNT = "1250.50"
SECOND_CLAIMED_AMOUNT = "1250.51"
CURRENCY = "INR"
IDEMPOTENCY_KEY = "rate-limit-001"
DIRECT_IP = "198.51.100.10"
FORWARDED_IP = "203.0.113.5"
TRUSTED_PROXY_IP = "127.0.0.1"
CONCURRENCY_TIMEOUT_SECONDS = 5.0
MAX_FILES = 10
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_TOTAL_PAGES = 50
MAX_REQUEST_BODY_BYTES = 52 * 1024 * 1024
MAX_FORM_FIELD_BYTES = 4096
SMALL_IMAGE_SIZE = (20, 20)
MIN_RETRY_AFTER_SECONDS = 1
MAX_RETRY_AFTER_SECONDS = 60
EXPECTED_INITIAL_CLAIMS = 1
LIMIT_TWO = 2
LIMIT_THREE = 3
EXPECTED_CONCURRENT_IP_SUCCESSES = 3
EXPECTED_CONCURRENT_EMPLOYEE_SUCCESSES = 2
IP_CONCURRENCY_ADDRESS = "198.51.100.50"
EXPECTED_INTEGRATION_ATTEMPTS = 4
EXPECTED_ABANDONED_ATTEMPTS = 3


def make_settings(
    storage: LocalDocumentStorage | None = None,
    **overrides: Any,
) -> Settings:
    values: dict[str, Any] = {
        "max_document_files": MAX_FILES,
        "max_document_file_bytes": MAX_FILE_BYTES,
        "max_document_total_bytes": MAX_TOTAL_BYTES,
        "max_document_total_pages": MAX_TOTAL_PAGES,
        "max_request_body_bytes": MAX_REQUEST_BODY_BYTES,
        "max_form_field_bytes": MAX_FORM_FIELD_BYTES,
        "rate_limit_ip_per_minute": 5,
        "rate_limit_employee_per_minute": 3,
    }
    if storage is not None:
        values["document_storage_root"] = storage.root
    values.update(overrides)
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


def make_request(
    body: bytes = b"",
    *,
    client_host: str = DIRECT_IP,
    headers: Sequence[tuple[bytes, bytes]] = (),
) -> Request:
    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": body, "more_body": False}

    all_headers = [
        (b"content-type", f"multipart/form-data; boundary={BOUNDARY}".encode()),
        *headers,
    ]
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
        "headers": all_headers,
        "client": (client_host, 12345),
        "server": ("testserver", 80),
    }
    return Request(scope, receive)


async def admit(
    session: AsyncSession,
    config: Settings,
    *,
    client_address: str = DIRECT_IP,
    employee_id: str | None = EMPLOYEE_ID,
) -> None:
    await enforce_submission_rate_limits(
        session,
        client_address=client_address,
        employee_id=employee_id,
        config=config,
    )


async def bucket_counts(session: AsyncSession) -> dict[tuple[str, str], int]:
    rows = (await session.execute(select(RateLimitBucket))).scalars()
    return {
        (row.scope, row.subject_hash): row.request_count
        for row in rows
    }


async def row_count(session: AsyncSession, model: type[Any]) -> int:
    count = await session.scalar(select(func.count()).select_from(model))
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


async def test_exact_ip_and_employee_boundaries_are_admitted(
    db_session: AsyncSession,
):
    config = make_settings(rate_limit_ip_per_minute=2, rate_limit_employee_per_minute=2)

    await admit(db_session, config)
    await admit(db_session, config)

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await admit(db_session, config)

    error = exc_info.value
    assert error.code is ClaimErrorCode.RATE_LIMIT_EXCEEDED
    assert http_status_for(error.code) is HTTPStatus.TOO_MANY_REQUESTS
    assert error.retry_after_seconds is not None
    assert MIN_RETRY_AFTER_SECONDS <= error.retry_after_seconds <= MAX_RETRY_AFTER_SECONDS
    assert error.headers == {"Retry-After": str(error.retry_after_seconds)}
    assert await bucket_counts(db_session) == {
        ("IP", hash_rate_limit_subject(DIRECT_IP)): 2,
        ("EMPLOYEE", hash_rate_limit_subject(EMPLOYEE_ID)): 2,
    }


async def test_rejected_employee_quota_does_not_consume_ip_counter(
    db_session: AsyncSession,
):
    config = make_settings(rate_limit_ip_per_minute=5, rate_limit_employee_per_minute=1)
    await admit(db_session, config)

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await admit(db_session, config)

    assert exc_info.value.code is ClaimErrorCode.RATE_LIMIT_EXCEEDED
    assert await bucket_counts(db_session) == {
        ("IP", hash_rate_limit_subject(DIRECT_IP)): 1,
        ("EMPLOYEE", hash_rate_limit_subject(EMPLOYEE_ID)): 1,
    }


async def test_rejected_ip_quota_does_not_consume_employee_counter(
    db_session: AsyncSession,
):
    config = make_settings(rate_limit_ip_per_minute=1, rate_limit_employee_per_minute=5)
    await admit(db_session, config)

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await admit(db_session, config, employee_id=SECOND_EMPLOYEE_ID)

    assert exc_info.value.code is ClaimErrorCode.RATE_LIMIT_EXCEEDED
    assert await bucket_counts(db_session) == {
        ("IP", hash_rate_limit_subject(DIRECT_IP)): 1,
        ("EMPLOYEE", hash_rate_limit_subject(EMPLOYEE_ID)): 1,
    }


async def test_employee_id_is_an_identifier_not_authentication(
    db_session: AsyncSession,
):
    config = make_settings(rate_limit_ip_per_minute=5, rate_limit_employee_per_minute=2)
    await admit(db_session, config, client_address="198.51.100.1")
    await admit(db_session, config, client_address="198.51.100.2")

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await admit(db_session, config, client_address="198.51.100.3")

    assert exc_info.value.code is ClaimErrorCode.RATE_LIMIT_EXCEEDED
    counts = await bucket_counts(db_session)
    assert ("EMPLOYEE", hash_rate_limit_subject(EMPLOYEE_ID)) in counts
    assert counts[("EMPLOYEE", hash_rate_limit_subject(EMPLOYEE_ID))] == LIMIT_TWO
    assert ("IP", hash_rate_limit_subject("198.51.100.3")) not in counts


async def test_concurrent_requests_cannot_exceed_ip_limit(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
):
    config = make_settings(
        rate_limit_ip_per_minute=LIMIT_THREE,
        rate_limit_employee_per_minute=100,
    )
    factory = create_session_factory(db_engine)
    request_count = 12
    barrier = asyncio.Barrier(request_count)

    async def attempt(index: int) -> None:
        async with factory() as session:
            await asyncio.wait_for(
                barrier.wait(),
                timeout=CONCURRENCY_TIMEOUT_SECONDS,
            )
            await admit(
                session,
                config,
                client_address=IP_CONCURRENCY_ADDRESS,
                employee_id=f"EMP{index:03d}",
            )

    results = await asyncio.gather(
        *(attempt(index) for index in range(request_count)),
        return_exceptions=True,
    )
    successes = [result for result in results if result is None]
    rejections = [
        result
        for result in results
        if isinstance(result, ClaimSubmissionError)
        and result.code is ClaimErrorCode.RATE_LIMIT_EXCEEDED
    ]
    assert len(successes) == EXPECTED_CONCURRENT_IP_SUCCESSES
    assert len(rejections) == request_count - EXPECTED_CONCURRENT_IP_SUCCESSES
    counts = await bucket_counts(db_session)
    assert counts[("IP", hash_rate_limit_subject(IP_CONCURRENCY_ADDRESS))] == LIMIT_THREE
    assert (
        sum(amount for (scope, _hash), amount in counts.items() if scope == "EMPLOYEE")
        == EXPECTED_CONCURRENT_IP_SUCCESSES
    )


async def test_concurrent_requests_cannot_exceed_employee_limit(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
):
    config = make_settings(
        rate_limit_ip_per_minute=100,
        rate_limit_employee_per_minute=LIMIT_TWO,
    )
    factory = create_session_factory(db_engine)
    request_count = 12
    barrier = asyncio.Barrier(request_count)

    async def attempt(index: int) -> None:
        async with factory() as session:
            await asyncio.wait_for(
                barrier.wait(),
                timeout=CONCURRENCY_TIMEOUT_SECONDS,
            )
            await admit(
                session,
                config,
                client_address=f"198.51.100.{index + 1}",
                employee_id=EMPLOYEE_ID,
            )

    results = await asyncio.gather(
        *(attempt(index) for index in range(request_count)),
        return_exceptions=True,
    )
    successes = [result for result in results if result is None]
    rejections = [
        result
        for result in results
        if isinstance(result, ClaimSubmissionError)
        and result.code is ClaimErrorCode.RATE_LIMIT_EXCEEDED
    ]
    assert len(successes) == EXPECTED_CONCURRENT_EMPLOYEE_SUCCESSES
    assert len(rejections) == request_count - EXPECTED_CONCURRENT_EMPLOYEE_SUCCESSES
    counts = await bucket_counts(db_session)
    assert counts[("EMPLOYEE", hash_rate_limit_subject(EMPLOYEE_ID))] == LIMIT_TWO
    assert (
        sum(amount for (scope, _hash), amount in counts.items() if scope == "IP")
        == EXPECTED_CONCURRENT_EMPLOYEE_SUCCESSES
    )


async def test_rate_limits_survive_engine_restart(
    test_database_url,
    db_session: AsyncSession,
):
    config = make_settings(rate_limit_ip_per_minute=2, rate_limit_employee_per_minute=2)
    first_engine = create_database_engine(test_database_url)
    try:
        first_factory = create_session_factory(first_engine)
        async with first_factory() as first_session:
            await admit(first_session, config)
    finally:
        await first_engine.dispose()

    second_engine = create_database_engine(test_database_url)
    try:
        second_factory = create_session_factory(second_engine)
        async with second_factory() as second_session:
            await admit(second_session, config)
            with pytest.raises(ClaimSubmissionError) as exc_info:
                await admit(second_session, config)
        assert exc_info.value.code is ClaimErrorCode.RATE_LIMIT_EXCEEDED
    finally:
        await second_engine.dispose()

    assert await bucket_counts(db_session) == {
        ("IP", hash_rate_limit_subject(DIRECT_IP)): 2,
        ("EMPLOYEE", hash_rate_limit_subject(EMPLOYEE_ID)): 2,
    }


async def test_retry_after_matches_remaining_database_window(db_session: AsyncSession):
    config = make_settings(rate_limit_ip_per_minute=1, rate_limit_employee_per_minute=1)
    await admit(db_session, config)

    with pytest.raises(ClaimSubmissionError) as exc_info:
        await admit(db_session, config)

    error = exc_info.value
    assert error.retry_after_seconds is not None
    assert MIN_RETRY_AFTER_SECONDS <= error.retry_after_seconds <= MAX_RETRY_AFTER_SECONDS
    assert error.headers == {"Retry-After": str(error.retry_after_seconds)}


def test_direct_client_address_is_used_without_trusted_proxy():
    config = make_settings()
    request = make_request(
        client_host=DIRECT_IP,
        headers=[(b"x-forwarded-for", FORWARDED_IP.encode())],
    )

    assert resolve_client_address(request, config) == DIRECT_IP


def test_forwarded_client_address_is_used_from_explicit_trusted_proxy():
    config = make_settings(trusted_proxy_addresses=(TRUSTED_PROXY_IP,))
    request = make_request(
        client_host=TRUSTED_PROXY_IP,
        headers=[(b"x-forwarded-for", f"198.51.100.99, {FORWARDED_IP}".encode())],
    )

    assert resolve_client_address(request, config) == FORWARDED_IP


def test_forwarded_header_is_ignored_from_untrusted_direct_address():
    config = make_settings(trusted_proxy_addresses=(TRUSTED_PROXY_IP,))
    request = make_request(
        client_host=DIRECT_IP,
        headers=[(b"x-forwarded-for", FORWARDED_IP.encode())],
    )

    assert resolve_client_address(request, config) == DIRECT_IP


async def test_replays_and_conflicts_count_and_rate_limited_request_creates_no_claim(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
):
    config = make_settings(
        document_storage,
        rate_limit_ip_per_minute=5,
        rate_limit_employee_per_minute=3,
    )
    image = make_image()
    files = [("scan.png", image, "image/png")]

    async def submit(
        *,
        idempotency_key: str,
        claimed_amount: str = CLAIMED_AMOUNT,
    ) -> ClaimSubmissionResponse:
        body = build_submission_body(
            files,
            idempotency_key=idempotency_key,
            claimed_amount=claimed_amount,
        )
        staged = await ingest_claim_submission(
            make_request(body),
            db_session,
            storage=document_storage,
            config=config,
        )
        return await persist_claim_submission(
            staged,
            db_session,
            storage=document_storage,
            catalog=CATALOG,
        )

    first_response = await submit(idempotency_key=IDEMPOTENCY_KEY)
    replay_response = await submit(idempotency_key=IDEMPOTENCY_KEY)
    assert replay_response == first_response

    with pytest.raises(ClaimSubmissionError) as conflict:
        await submit(
            idempotency_key=IDEMPOTENCY_KEY,
            claimed_amount=SECOND_CLAIMED_AMOUNT,
        )
    assert conflict.value.code is ClaimErrorCode.IDEMPOTENCY_CONFLICT
    assert await row_count(db_session, Claim) == EXPECTED_INITIAL_CLAIMS

    with pytest.raises(ClaimSubmissionError) as limited:
        await submit(idempotency_key="rate-limit-004")

    error = limited.value
    assert error.code is ClaimErrorCode.RATE_LIMIT_EXCEEDED
    assert http_status_for(error.code) is HTTPStatus.TOO_MANY_REQUESTS
    assert error.retry_after_seconds is not None
    assert error.headers == {"Retry-After": str(error.retry_after_seconds)}
    assert await row_count(db_session, Claim) == EXPECTED_INITIAL_CLAIMS
    assert await row_count(db_session, Document) == EXPECTED_INITIAL_CLAIMS
    assert await row_count(db_session, ClaimEvent) == EXPECTED_INITIAL_CLAIMS

    claim = await db_session.get(Claim, first_response.claim_id)
    assert claim is not None
    documents = list((await db_session.execute(select(Document))).scalars())
    assert len(documents) == 1
    assert documents[0].sha256 == hashlib.sha256(image).hexdigest()
    assert stored_file_keys(document_storage) == {documents[0].storage_key}

    attempts = list((await db_session.execute(select(UploadAttempt))).scalars())
    assert len(attempts) == EXPECTED_INTEGRATION_ATTEMPTS
    committed = [attempt for attempt in attempts if attempt.state == "COMMITTED"]
    abandoned = [attempt for attempt in attempts if attempt.state == "ABANDONED"]
    assert len(committed) == EXPECTED_INITIAL_CLAIMS
    assert committed[0].claim_id == first_response.claim_id
    assert len(abandoned) == EXPECTED_ABANDONED_ATTEMPTS
    assert await bucket_counts(db_session) == {
        ("IP", hash_rate_limit_subject(DIRECT_IP)): LIMIT_THREE,
        ("EMPLOYEE", hash_rate_limit_subject(EMPLOYEE_ID)): LIMIT_THREE,
    }
    assert claim.treatment_date == date(2024, 11, 1)
