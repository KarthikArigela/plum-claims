from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.db.db_tables import (
    Claim,
    ClaimEvent,
    Document,
    RateLimitBucket,
    UploadAttempt,
)

CLAIMED_AMOUNT_MINOR = 150000
RATE_WINDOW_START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def valid_claim_values(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "id": uuid4(),
        "employee_id": "EMP001",
        "patient_id": "DEP001",
        "category": "CONSULTATION",
        "treatment_date": date(2024, 11, 1),
        "claimed_amount_minor": CLAIMED_AMOUNT_MINOR,
        "currency": "INR",
        "status": "VALIDATING_DOCUMENTS",
        "policy_id": "TECHCORP-GROUP-2025",
        "policy_version": "2025-04_2026-03_e0",
        "policy_content_hash": "a" * 64,
        "idempotency_key": f"submission-{uuid4()}",
        "request_digest": "b" * 64,
    }
    values.update(overrides)
    return values


def valid_document_values(claim_id: UUID, **overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "id": uuid4(),
        "claim_id": claim_id,
        "storage_key": f"objects/attempt-1/{uuid4()}.bin",
        "original_filename": "prescription.pdf",
        "media_type": "application/pdf",
        "size_bytes": 1024,
        "sha256": "c" * 64,
        "page_count": 1,
        "upload_order": 1,
    }
    values.update(overrides)
    return values


def valid_attempt_values(**overrides: object) -> dict[str, object]:
    now = datetime.now(UTC)
    values: dict[str, object] = {
        "id": uuid4(),
        "state": "ACTIVE",
        "storage_prefix": f"attempts/{uuid4()}",
        "lease_expires_at": now + timedelta(minutes=5),
    }
    values.update(overrides)
    return values


async def expect_integrity_error(session: AsyncSession) -> None:
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()


async def test_claim_document_event_attempt_and_bucket_persist(db_session):
    claim = Claim.model_validate(valid_claim_values())
    db_session.add(claim)
    await db_session.flush()

    document = Document.model_validate(valid_document_values(claim.id))
    event = ClaimEvent(
        claim_id=claim.id,
        actor="MEMBER",
        event_type="CLAIM_SUBMITTED",
        payload={"status": "VALIDATING_DOCUMENTS"},
    )
    attempt = UploadAttempt.model_validate(
        valid_attempt_values(
            state="COMMITTED",
            claim_id=claim.id,
        )
    )
    bucket = RateLimitBucket(
        scope="IP",
        subject_hash="d" * 64,
        window_start=RATE_WINDOW_START,
        request_count=1,
    )
    db_session.add_all([document, event, attempt, bucket])
    await db_session.commit()

    stored_claim = await db_session.get(Claim, claim.id)
    stored_document = await db_session.get(Document, document.id)
    assert event.id is not None
    stored_event = await db_session.get(ClaimEvent, event.id)
    stored_attempt = await db_session.get(UploadAttempt, attempt.id)
    stored_bucket = await db_session.get(
        RateLimitBucket,
        ("IP", "d" * 64, RATE_WINDOW_START),
    )

    assert stored_claim is not None
    assert stored_document is not None
    assert stored_event is not None
    assert stored_attempt is not None
    assert stored_bucket is not None
    assert stored_claim.employee_id == "EMP001"
    assert stored_claim.patient_id == "DEP001"
    assert stored_claim.claimed_amount_minor == CLAIMED_AMOUNT_MINOR
    assert stored_claim.policy_version == "2025-04_2026-03_e0"
    assert stored_claim.created_at.tzinfo is not None
    assert stored_document.claim_id == claim.id
    assert stored_document.sha256 == "c" * 64
    assert stored_event.payload == {"status": "VALIDATING_DOCUMENTS"}
    assert stored_attempt.claim_id == claim.id
    assert stored_bucket.request_count == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"employee_id": "   "},
        {"patient_id": "   "},
        {"category": "MATERNITY"},
        {"claimed_amount_minor": 0},
        {"claimed_amount_minor": 1_000_000_000_000},
        {"currency": "USD"},
        {"status": "PROCESSING"},
        {"policy_id": "   "},
        {"policy_version": "   "},
        {"policy_content_hash": "not-a-sha256"},
        {"request_digest": "A" * 64},
        {"idempotency_key": "   "},
    ],
)
async def test_claim_constraints_reject_invalid_rows(db_session, overrides):
    db_session.add(Claim.model_validate(valid_claim_values(**overrides)))

    await expect_integrity_error(db_session)


async def test_claim_idempotency_key_is_unique(db_session):
    db_session.add_all(
        [
            Claim.model_validate(valid_claim_values(idempotency_key="same-key")),
            Claim.model_validate(valid_claim_values(idempotency_key="same-key")),
        ]
    )

    await expect_integrity_error(db_session)


async def _persist_claim(session: AsyncSession) -> Claim:
    claim = Claim.model_validate(valid_claim_values())
    session.add(claim)
    await session.flush()
    return claim


@pytest.mark.parametrize(
    "overrides",
    [
        {"storage_key": "   "},
        {"original_filename": "   "},
        {"media_type": "text/plain"},
        {"size_bytes": 0},
        {"sha256": "invalid"},
        {"page_count": 0},
        {"upload_order": 0},
    ],
)
async def test_document_constraints_reject_invalid_metadata(db_session, overrides):
    claim = await _persist_claim(db_session)
    db_session.add(
        Document.model_validate(valid_document_values(claim.id, **overrides))
    )

    await expect_integrity_error(db_session)


async def test_document_storage_key_and_order_are_unique_per_claim(db_session):
    claim = await _persist_claim(db_session)
    shared_key = "objects/attempt-1/shared.bin"
    db_session.add_all(
        [
            Document.model_validate(
                valid_document_values(claim.id, storage_key=shared_key)
            ),
            Document.model_validate(
                valid_document_values(
                    claim.id,
                    storage_key=shared_key,
                    upload_order=2,
                )
            ),
        ]
    )

    await expect_integrity_error(db_session)


async def test_document_upload_order_is_unique_per_claim(db_session):
    claim = await _persist_claim(db_session)
    db_session.add_all(
        [
            Document.model_validate(
                valid_document_values(claim.id, upload_order=1)
            ),
            Document.model_validate(
                valid_document_values(claim.id, upload_order=1)
            ),
        ]
    )

    await expect_integrity_error(db_session)


async def test_document_requires_an_existing_claim(db_session):
    db_session.add(Document.model_validate(valid_document_values(uuid4())))

    await expect_integrity_error(db_session)


async def test_claims_with_documents_cannot_be_deleted(db_session):
    claim = await _persist_claim(db_session)
    db_session.add(Document.model_validate(valid_document_values(claim.id)))
    await db_session.commit()

    await db_session.delete(claim)
    await expect_integrity_error(db_session)


@pytest.mark.parametrize(
    "overrides",
    [
        {"actor": "UNKNOWN"},
        {"event_type": "   "},
    ],
)
async def test_claim_event_constraints_reject_invalid_rows(db_session, overrides):
    claim = await _persist_claim(db_session)
    values: dict[str, object] = {
        "claim_id": claim.id,
        "actor": "MEMBER",
        "event_type": "CLAIM_SUBMITTED",
    }
    values.update(overrides)
    db_session.add(ClaimEvent.model_validate(values))

    await expect_integrity_error(db_session)


async def test_claim_event_payload_must_be_a_json_object(db_session):
    claim = await _persist_claim(db_session)
    await db_session.commit()

    with pytest.raises(IntegrityError):
        await db_session.execute(
            text(
                """
                INSERT INTO claim_events (claim_id, actor, event_type, payload)
                VALUES (:claim_id, 'MEMBER', 'CLAIM_SUBMITTED', '["not an object"]'::jsonb)
                """
            ),
            {"claim_id": claim.id},
        )
    await db_session.rollback()


async def test_only_one_claim_submitted_event_is_allowed_per_claim(db_session):
    claim = await _persist_claim(db_session)
    db_session.add_all(
        [
            ClaimEvent(
                claim_id=claim.id,
                actor="MEMBER",
                event_type="CLAIM_SUBMITTED",
            ),
            ClaimEvent(
                claim_id=claim.id,
                actor="SYSTEM",
                event_type="CLAIM_SUBMITTED",
            ),
        ]
    )

    await expect_integrity_error(db_session)


@pytest.mark.parametrize(
    "overrides",
    [
        {"state": "DONE"},
        {"state": "COMMITTED"},
        {"claim_id_needs_active_parent": True},
        {"lease_expires_at": datetime(2020, 1, 1, tzinfo=UTC)},
    ],
)
async def test_upload_attempt_state_and_lease_constraints(db_session, overrides):
    claim = await _persist_claim(db_session)
    claim_id = overrides.pop("claim_id_needs_active_parent", None)
    if claim_id:
        overrides["claim_id"] = claim.id
    db_session.add(
        UploadAttempt.model_validate(
            valid_attempt_values(**overrides)
        )
    )

    await expect_integrity_error(db_session)


async def test_committed_upload_attempt_claim_is_unique(db_session):
    claim = await _persist_claim(db_session)
    db_session.add(
        UploadAttempt.model_validate(
            valid_attempt_values(
                state="COMMITTED",
                claim_id=claim.id,
            )
        )
    )
    await db_session.flush()
    db_session.add(
        UploadAttempt.model_validate(
            valid_attempt_values(
                state="COMMITTED",
                claim_id=claim.id,
            )
        )
    )

    await expect_integrity_error(db_session)


@pytest.mark.parametrize(
    "overrides",
    [
        {"scope": "GLOBAL"},
        {"subject_hash": "not-a-sha256"},
        {"request_count": -1},
    ],
)
async def test_rate_limit_bucket_constraints_reject_invalid_rows(
    db_session,
    overrides,
):
    values: dict[str, object] = {
        "scope": "EMPLOYEE",
        "subject_hash": "e" * 64,
        "window_start": RATE_WINDOW_START,
        "request_count": 1,
    }
    values.update(overrides)
    db_session.add(RateLimitBucket.model_validate(values))

    await expect_integrity_error(db_session)


async def test_rate_limit_buckets_are_unique_per_window(db_session):
    values: dict[str, object] = {
        "scope": "EMPLOYEE",
        "subject_hash": "e" * 64,
        "window_start": RATE_WINDOW_START,
    }
    db_session.add_all(
        [
            RateLimitBucket.model_validate({**values, "request_count": 1}),
            RateLimitBucket.model_validate({**values, "request_count": 2}),
        ]
    )

    await expect_integrity_error(db_session)
