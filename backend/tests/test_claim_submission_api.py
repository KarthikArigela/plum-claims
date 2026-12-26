from __future__ import annotations

import hashlib
from datetime import date
from http import HTTPStatus
from io import BytesIO
from typing import Any
from uuid import UUID

import httpx
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession

from app.app_settings import Settings
from app.db.db_tables import Claim, ClaimEvent, Document, UploadAttempt
from app.document_storage import LocalDocumentStorage
from app.main import create_app
from app.policy.policy_catalog import load_catalog
from app.policy.policy_resolution import build_claim_policy_context

CATALOG = load_catalog()
EMPLOYEE_ID = "EMP001"
PATIENT_ID = "DEP001"
CATEGORY = "CONSULTATION"
TREATMENT_DATE = "2024-11-01"
TREATMENT_DATE_VALUE = date(2024, 11, 1)
CLAIMED_AMOUNT = "1250.50"
CLAIMED_AMOUNT_MINOR = 125050
CURRENCY = "INR"
IDEMPOTENCY_KEY = "api-restart-001"
SECOND_IDEMPOTENCY_KEY = "api-restart-002"
MAX_FILES = 10
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_TOTAL_PAGES = 50
MAX_REQUEST_BODY_BYTES = 52 * 1024 * 1024
MAX_FORM_FIELD_BYTES = 4096
RATE_LIMIT = 5
SMALL_IMAGE_SIZE = (20, 20)
SHA256_HEX_LENGTH = 64
MIN_RETRY_AFTER_SECONDS = 1
MAX_RETRY_AFTER_SECONDS = 60
EXPECTED_ATTEMPTS_AFTER_REPLAY = 2


def make_settings(
    database_url: URL,
    storage: LocalDocumentStorage,
    **overrides: Any,
) -> Settings:
    values: dict[str, Any] = {
        "postgres_user": database_url.username,
        "postgres_password": database_url.password,
        "postgres_db": database_url.database,
        "postgres_host": database_url.host,
        "postgres_port": database_url.port or 5432,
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
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def make_image(color: str = "white") -> bytes:
    buffer = BytesIO()
    Image.new("RGB", SMALL_IMAGE_SIZE, color).save(buffer, format="PNG")
    return bytes(buffer.getvalue())


def submission_form(*, idempotency_key: str = IDEMPOTENCY_KEY) -> dict[str, str]:
    return {
        "employee_id": EMPLOYEE_ID,
        "patient_id": PATIENT_ID,
        "category": CATEGORY,
        "treatment_date": TREATMENT_DATE,
        "claimed_amount": CLAIMED_AMOUNT,
        "currency": CURRENCY,
        "idempotency_key": idempotency_key,
    }


def submission_files(image: bytes) -> list[tuple[str, tuple[str, bytes, str]]]:
    return [("files", ("scan.png", image, "image/png"))]


async def post_submission(
    client: httpx.AsyncClient,
    *,
    image: bytes,
    idempotency_key: str = IDEMPOTENCY_KEY,
) -> httpx.Response:
    return await client.post(
        "/claims",
        data=submission_form(idempotency_key=idempotency_key),
        files=submission_files(image),
    )


async def row_count(db_session: AsyncSession, model: type[Any]) -> int:
    count = await db_session.scalar(select(func.count()).select_from(model))
    assert count is not None
    return int(count)


async def assert_persisted_claim(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
    claim_id: UUID,
    image: bytes,
) -> None:
    assert await row_count(db_session, Claim) == 1
    assert await row_count(db_session, ClaimEvent) == 1
    assert await row_count(db_session, Document) == 1
    assert await row_count(db_session, UploadAttempt) == EXPECTED_ATTEMPTS_AFTER_REPLAY

    claim = await db_session.get(Claim, claim_id)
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
    assert claim.status == "VALIDATING_DOCUMENTS"
    assert claim.policy_id == expected_policy.policy_id
    assert claim.policy_version == expected_policy.version
    assert claim.policy_content_hash == expected_policy.content_hash
    assert claim.idempotency_key == IDEMPOTENCY_KEY
    assert len(claim.request_digest) == SHA256_HEX_LENGTH

    event = (await db_session.execute(select(ClaimEvent))).scalar_one()
    assert event.claim_id == claim_id
    assert event.actor == "MEMBER"
    assert event.event_type == "CLAIM_SUBMITTED"
    assert event.payload == {"status": "VALIDATING_DOCUMENTS"}

    document = (await db_session.execute(select(Document))).scalar_one()
    assert document.claim_id == claim_id
    assert document.original_filename == "scan.png"
    assert document.media_type == "image/png"
    assert document.size_bytes == len(image)
    assert document.sha256 == hashlib.sha256(image).hexdigest()
    assert document.page_count == 1
    assert document.upload_order == 1
    assert document.storage_key.startswith(f"claims/{claim_id}/documents/")
    assert "scan" not in document.storage_key
    assert await document_storage.exists(document.storage_key)
    assert await document_storage.read(document.storage_key) == image

    attempts = list((await db_session.execute(select(UploadAttempt))).scalars())
    committed_attempts = [
        attempt for attempt in attempts if attempt.state == "COMMITTED"
    ]
    assert len(committed_attempts) == 1
    assert committed_attempts[0].claim_id == claim_id
    abandoned_attempts = [
        attempt for attempt in attempts if attempt.state == "ABANDONED"
    ]
    assert len(abandoned_attempts) == 1
    assert abandoned_attempts[0].claim_id is None


async def test_api_submission_survives_restart_and_replays_after_restart(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
    test_database_url: URL,
):
    config = make_settings(test_database_url, document_storage)
    image = make_image()

    first_app = create_app(config=config, storage=document_storage)
    async with first_app.router.lifespan_context(first_app):
        transport = httpx.ASGITransport(app=first_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            first_response = await post_submission(client, image=image)

    assert first_response.status_code == HTTPStatus.OK
    first_body = first_response.json()
    assert first_body["status"] == "VALIDATING_DOCUMENTS"
    claim_id = UUID(first_body["claim_id"])

    restarted_app = create_app(config=config, storage=document_storage)
    async with restarted_app.router.lifespan_context(restarted_app):
        transport = httpx.ASGITransport(app=restarted_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            replay_response = await post_submission(client, image=image)

    assert replay_response.status_code == HTTPStatus.OK
    assert replay_response.json() == first_body
    await assert_persisted_claim(db_session, document_storage, claim_id, image)


async def test_api_submission_returns_rate_limit_error_and_retry_after(
    db_session: AsyncSession,
    document_storage: LocalDocumentStorage,
    test_database_url: URL,
):
    config = make_settings(
        test_database_url,
        document_storage,
        rate_limit_ip_per_minute=1,
        rate_limit_employee_per_minute=1,
    )
    image = make_image()
    application = create_app(config=config, storage=document_storage)

    async with application.router.lifespan_context(application):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            first_response = await post_submission(client, image=image)
            limited_response = await post_submission(
                client,
                image=image,
                idempotency_key=SECOND_IDEMPOTENCY_KEY,
            )

    assert first_response.status_code == HTTPStatus.OK
    assert limited_response.status_code == HTTPStatus.TOO_MANY_REQUESTS
    retry_after = int(limited_response.headers["Retry-After"])
    assert MIN_RETRY_AFTER_SECONDS <= retry_after <= MAX_RETRY_AFTER_SECONDS
    assert limited_response.json()["code"] == "RATE_LIMIT_EXCEEDED"
    assert limited_response.json()["message"]
    assert await row_count(db_session, Claim) == 1
    assert await row_count(db_session, Document) == 1
    assert await row_count(db_session, ClaimEvent) == 1
