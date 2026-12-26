import hashlib
import json
from collections.abc import Sequence
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.claims.claim_contracts import (
    ClaimErrorCode,
    ClaimStatus,
    ClaimSubmission,
    ClaimSubmissionError,
    ClaimSubmissionResponse,
)
from app.claims.claim_submission_receiver import StagedClaimSubmission
from app.claims.temporary_upload_attempts import (
    SUBMISSION_UNAVAILABLE_MESSAGE,
    StagedDocument,
    abandon_upload_attempt,
)
from app.db.db_tables import Claim, ClaimEvent, Document, UploadAttempt, utc_now
from app.document_storage import DocumentStorage
from app.policy.policy_catalog import Catalog, load_catalog
from app.policy.policy_resolution import ResolutionError, build_claim_policy_context

PROMOTING_ATTEMPT_STATE = "PROMOTING"
COMMITTED_ATTEMPT_STATE = "COMMITTED"
SUBMITTED_EVENT_TYPE = "CLAIM_SUBMITTED"
MEMBER_ACTOR = "MEMBER"
IDEMPOTENCY_CONFLICT_MESSAGE = (
    "An idempotency key can only be reused with the same claim details and documents."
)


def compute_request_digest(
    submission: ClaimSubmission,
    documents: Sequence[StagedDocument],
) -> str:
    canonical_patient_id = submission.patient_id or submission.employee_id
    payload = {
        "employee_id": submission.employee_id,
        "patient_id": canonical_patient_id,
        "category": submission.category.value,
        "treatment_date": submission.treatment_date.isoformat(),
        "claimed_amount_minor": int(submission.claimed_amount * 100),
        "currency": submission.currency.value,
        "documents": sorted(document.sha256 for document in documents),
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _claim_storage_prefix(claim_id: UUID) -> str:
    return f"claims/{claim_id}"


def _document_storage_key(claim_id: UUID, document_id: UUID) -> str:
    return f"{_claim_storage_prefix(claim_id)}/documents/{document_id}"


def _claim_response(claim: Claim) -> ClaimSubmissionResponse:
    return ClaimSubmissionResponse(
        claim_id=claim.id,
        status=ClaimStatus(claim.status),
    )


async def _ensure_attempt_lease(
    session: AsyncSession,
    storage: DocumentStorage,
    attempt: UploadAttempt,
    *,
    attempt_id: UUID,
    storage_prefix: str,
) -> None:
    if attempt.lease_expires_at > utc_now():
        return
    await abandon_upload_attempt(
        session,
        storage,
        attempt_id=attempt_id,
        storage_prefix=storage_prefix,
    )
    raise ClaimSubmissionError(
        ClaimErrorCode.SUBMISSION_UNAVAILABLE,
        SUBMISSION_UNAVAILABLE_MESSAGE,
    )


async def _promote_document(
    storage: DocumentStorage,
    source_key: str,
    destination_key: str,
) -> None:
    await storage.promote(source_key, destination_key)
    if await storage.exists(destination_key):
        return
    message = "The promoted document could not be verified. Please retry the submission."
    raise ClaimSubmissionError(ClaimErrorCode.SUBMISSION_UNAVAILABLE, message)


async def _find_claim_by_idempotency_key(
    session: AsyncSession,
    idempotency_key: str,
) -> Claim | None:
    idempotency_column = cast(Any, Claim.idempotency_key)
    result = await session.execute(
        select(Claim).where(idempotency_column == idempotency_key)
    )
    return result.scalar_one_or_none()


def _replay_or_conflict(
    existing_claim: Claim,
    request_digest: str,
) -> ClaimSubmissionResponse:
    if existing_claim.request_digest != request_digest:
        raise ClaimSubmissionError(
            ClaimErrorCode.IDEMPOTENCY_CONFLICT,
            IDEMPOTENCY_CONFLICT_MESSAGE,
        )
    return _claim_response(existing_claim)


async def _replay_or_conflict_for_existing_attempt(
    session: AsyncSession,
    storage: DocumentStorage,
    staged: StagedClaimSubmission,
    request_digest: str,
) -> ClaimSubmissionResponse | None:
    upload = staged.upload
    try:
        existing_claim = await _find_claim_by_idempotency_key(
            session,
            staged.submission.idempotency_key,
        )
    except Exception as exc:
        await abandon_upload_attempt(
            session,
            storage,
            attempt_id=upload.attempt_id,
            storage_prefix=upload.storage_prefix,
        )
        raise ClaimSubmissionError(
            ClaimErrorCode.SUBMISSION_UNAVAILABLE,
            SUBMISSION_UNAVAILABLE_MESSAGE,
        ) from exc

    if existing_claim is None:
        return None
    try:
        return _replay_or_conflict(existing_claim, request_digest)
    finally:
        await abandon_upload_attempt(
            session,
            storage,
            attempt_id=upload.attempt_id,
            storage_prefix=upload.storage_prefix,
        )


async def persist_claim_submission(
    staged: StagedClaimSubmission,
    session: AsyncSession,
    *,
    storage: DocumentStorage,
    catalog: Catalog | None = None,
) -> ClaimSubmissionResponse:
    submission = staged.submission
    upload = staged.upload
    resolved_catalog = catalog or load_catalog()

    try:
        attempt = await session.get(UploadAttempt, upload.attempt_id)
    except Exception as exc:
        await abandon_upload_attempt(
            session,
            storage,
            attempt_id=upload.attempt_id,
            storage_prefix=upload.storage_prefix,
        )
        raise ClaimSubmissionError(
            ClaimErrorCode.SUBMISSION_UNAVAILABLE,
            SUBMISSION_UNAVAILABLE_MESSAGE,
        ) from exc

    if attempt is None or attempt.state != PROMOTING_ATTEMPT_STATE:
        raise ClaimSubmissionError(
            ClaimErrorCode.SUBMISSION_UNAVAILABLE,
            SUBMISSION_UNAVAILABLE_MESSAGE,
        )

    final_prefix: str | None = None
    request_digest = compute_request_digest(submission, upload.documents)

    existing_response = await _replay_or_conflict_for_existing_attempt(
        session,
        storage,
        staged,
        request_digest,
    )
    if existing_response is not None:
        return existing_response

    await _ensure_attempt_lease(
        session,
        storage,
        attempt,
        attempt_id=upload.attempt_id,
        storage_prefix=upload.storage_prefix,
    )

    try:
        policy = build_claim_policy_context(
            resolved_catalog,
            submission.employee_id,
            submission.treatment_date,
            submission.patient_id,
        )
        claim_id = uuid4()
        final_prefix = _claim_storage_prefix(claim_id)
        document_rows: list[Document] = []
        for staged_document in upload.documents:
            document_id = uuid4()
            storage_key = _document_storage_key(claim_id, document_id)
            await _promote_document(
                storage,
                staged_document.storage_key,
                storage_key,
            )
            document_rows.append(
                Document(
                    id=document_id,
                    claim_id=claim_id,
                    storage_key=storage_key,
                    original_filename=staged_document.original_filename,
                    media_type=staged_document.media_type,
                    size_bytes=staged_document.size_bytes,
                    sha256=staged_document.sha256,
                    page_count=staged_document.page_count,
                    upload_order=staged_document.upload_order,
                )
            )

        claim = Claim(
            id=claim_id,
            employee_id=submission.employee_id,
            patient_id=policy.patient.person_id,
            category=submission.category.value,
            treatment_date=submission.treatment_date,
            claimed_amount_minor=int(submission.claimed_amount * 100),
            currency=submission.currency.value,
            status=ClaimStatus.VALIDATING_DOCUMENTS.value,
            policy_id=policy.policy_id,
            policy_version=policy.version,
            policy_content_hash=policy.content_hash,
            idempotency_key=submission.idempotency_key,
            request_digest=request_digest,
        )
        event = ClaimEvent(
            claim_id=claim_id,
            actor=MEMBER_ACTOR,
            event_type=SUBMITTED_EVENT_TYPE,
            payload={"status": ClaimStatus.VALIDATING_DOCUMENTS.value},
        )
        attempt.state = COMMITTED_ATTEMPT_STATE
        attempt.claim_id = claim_id
        attempt.updated_at = utc_now()
        session.add_all([claim, *document_rows, event])
        await session.commit()
        return _claim_response(claim)
    except IntegrityError as exc:
        await abandon_upload_attempt(
            session,
            storage,
            attempt_id=upload.attempt_id,
            storage_prefix=upload.storage_prefix,
            extra_prefixes=(final_prefix,) if final_prefix is not None else (),
        )
        try:
            existing_claim = await _find_claim_by_idempotency_key(
                session,
                submission.idempotency_key,
            )
        except Exception as lookup_exc:
            raise ClaimSubmissionError(
                ClaimErrorCode.SUBMISSION_UNAVAILABLE,
                SUBMISSION_UNAVAILABLE_MESSAGE,
            ) from lookup_exc
        if existing_claim is None:
            raise ClaimSubmissionError(
                ClaimErrorCode.SUBMISSION_UNAVAILABLE,
                SUBMISSION_UNAVAILABLE_MESSAGE,
            ) from exc
        return _replay_or_conflict(existing_claim, request_digest)
    except Exception as exc:
        await abandon_upload_attempt(
            session,
            storage,
            attempt_id=upload.attempt_id,
            storage_prefix=upload.storage_prefix,
            extra_prefixes=(final_prefix,) if final_prefix is not None else (),
        )
        if isinstance(exc, (ClaimSubmissionError, ResolutionError)):
            raise
        raise ClaimSubmissionError(
            ClaimErrorCode.SUBMISSION_UNAVAILABLE,
            SUBMISSION_UNAVAILABLE_MESSAGE,
        ) from exc
