from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.claims.temporary_upload_attempts import (
    create_upload_attempt,
    reconcile_expired_upload_attempts,
)
from app.db.db_tables import Claim, UploadAttempt
from app.document_storage import LocalDocumentStorage

BASE_TIME = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
SIMULATED_CLEANUP_FAILURE = "simulated cleanup failure"


class FailingDeleteStorage:
    def __init__(self, delegate: LocalDocumentStorage) -> None:
        self.delegate = delegate

    async def write(self, key: str, content: bytes) -> None:
        await self.delegate.write(key, content)

    async def open_writer(self, key: str):
        return await self.delegate.open_writer(key)

    async def read(self, key: str) -> bytes:
        return await self.delegate.read(key)

    async def promote(self, source_key: str, destination_key: str) -> None:
        await self.delegate.promote(source_key, destination_key)

    async def delete_prefix(self, _prefix: str) -> None:
        raise OSError(SIMULATED_CLEANUP_FAILURE)

    async def exists(self, key: str) -> bool:
        return await self.delegate.exists(key)


async def create_promoting_attempt(
    db_session,
    document_storage: LocalDocumentStorage,
) -> tuple[UploadAttempt, str]:
    attempt = await create_upload_attempt(db_session, now=BASE_TIME)
    attempt.state = "PROMOTING"
    await db_session.commit()
    storage_key = f"{attempt.storage_prefix}/documents/{uuid4()}"
    await document_storage.write(storage_key, b"staged-document")
    return attempt, storage_key


async def test_expired_upload_attempt_is_reconciled_after_lease(
    db_session,
    document_storage: LocalDocumentStorage,
):
    attempt, storage_key = await create_promoting_attempt(db_session, document_storage)

    reconciled = await reconcile_expired_upload_attempts(
        db_session,
        storage=document_storage,
        now=attempt.lease_expires_at + timedelta(seconds=1),
    )

    assert reconciled == 1
    assert not await document_storage.exists(storage_key)
    stored_attempt = await db_session.get(UploadAttempt, attempt.id)
    assert stored_attempt is not None
    assert stored_attempt.state == "ABANDONED"


async def test_unexpired_and_committed_attempts_are_not_reconciled(
    db_session,
    document_storage: LocalDocumentStorage,
):
    attempt, storage_key = await create_promoting_attempt(db_session, document_storage)

    assert (
        await reconcile_expired_upload_attempts(
            db_session,
            storage=document_storage,
            now=attempt.lease_expires_at - timedelta(seconds=1),
        )
        == 0
    )
    assert await document_storage.exists(storage_key)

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
    await document_storage.write(committed_key, b"committed-document")
    old_created = BASE_TIME - timedelta(hours=2)
    committed_attempt = UploadAttempt(
        id=uuid4(),
        state="COMMITTED",
        claim_id=claim.id,
        storage_prefix=committed_prefix,
        lease_expires_at=old_created + timedelta(hours=1),
        created_at=old_created,
        updated_at=old_created,
    )
    db_session.add(claim)
    db_session.add(committed_attempt)
    await db_session.commit()

    reconciled = await reconcile_expired_upload_attempts(
        db_session,
        storage=document_storage,
        now=attempt.lease_expires_at + timedelta(seconds=1),
    )

    assert reconciled == 1
    assert not await document_storage.exists(storage_key)
    assert await document_storage.exists(committed_key)
    committed_state = (
        await db_session.execute(
            text("SELECT state FROM upload_attempts WHERE claim_id = :claim_id"),
            {"claim_id": claim.id},
        )
    ).scalar_one()
    assert committed_state == "COMMITTED"


async def test_reconcile_leaves_attempt_active_when_cleanup_fails(
    db_session,
    document_storage: LocalDocumentStorage,
):
    attempt, storage_key = await create_promoting_attempt(db_session, document_storage)
    attempt_id = attempt.id
    failing_storage = FailingDeleteStorage(document_storage)

    with pytest.raises(OSError):
        await reconcile_expired_upload_attempts(
            db_session,
            storage=failing_storage,
            now=attempt.lease_expires_at + timedelta(seconds=1),
        )

    stored_attempt = await db_session.get(UploadAttempt, attempt_id)
    assert stored_attempt is not None
    assert stored_attempt.state == "PROMOTING"
    assert await document_storage.exists(storage_key)
