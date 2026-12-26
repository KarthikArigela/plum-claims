import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.claims.claim_contracts import ClaimErrorCode, ClaimSubmissionError
from app.db.db_tables import UploadAttempt, utc_now
from app.document_storage import DocumentStorage

UPLOAD_LEASE_DURATION = timedelta(minutes=5)
MAX_DISPLAY_FILENAME_LENGTH = 512
BYTES_PER_MEGABYTE = 1024 * 1024
BYTES_PER_KILOBYTE = 1024
SUBMISSION_UNAVAILABLE_MESSAGE = "Claim submission is temporarily unavailable. Please try again."


@dataclass(frozen=True)
class StagedDocument:
    storage_key: str
    original_filename: str
    media_type: str
    size_bytes: int
    sha256: str
    page_count: int
    upload_order: int


@dataclass(frozen=True)
class StagedUpload:
    attempt_id: UUID
    storage_prefix: str
    lease_expires_at: datetime
    documents: tuple[StagedDocument, ...]


def normalize_display_filename(filename: str | None) -> str:
    if filename is None:
        message = "Each uploaded file must include a filename."
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)

    normalized = filename.replace("\\", "/")
    name = normalized.rsplit("/", 1)[-1].strip()
    if (
        not name
        or "\x00" in name
        or len(name) > MAX_DISPLAY_FILENAME_LENGTH
        or not name.isprintable()
    ):
        message = (
            "Each uploaded file must include a printable filename "
            f"of at most {MAX_DISPLAY_FILENAME_LENGTH} characters."
        )
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)
    return name


def format_size_limit(size_bytes: int) -> str:
    if size_bytes % BYTES_PER_MEGABYTE == 0:
        return f"{size_bytes // BYTES_PER_MEGABYTE} MB"
    if size_bytes % BYTES_PER_KILOBYTE == 0:
        return f"{size_bytes // BYTES_PER_KILOBYTE} KB"
    return f"{size_bytes} bytes"


async def _rollback_quietly(session: AsyncSession) -> None:
    with contextlib.suppress(Exception):
        await session.rollback()


async def abandon_upload_attempt(
    session: AsyncSession,
    storage: DocumentStorage,
    *,
    attempt_id: UUID,
    storage_prefix: str,
    extra_prefixes: Sequence[str] = (),
) -> None:
    cleaned = True
    for prefix in (storage_prefix, *extra_prefixes):
        try:
            await storage.delete_prefix(prefix)
        except Exception:
            cleaned = False

    await _rollback_quietly(session)
    if not cleaned:
        return

    try:
        attempt = await session.get(UploadAttempt, attempt_id)
        if attempt is not None and attempt.state != "COMMITTED":
            attempt.state = "ABANDONED"
            attempt.updated_at = utc_now()
            await session.commit()
    except Exception:
        await _rollback_quietly(session)


async def create_upload_attempt(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> UploadAttempt:
    attempt_id = uuid4()
    created_at = now or utc_now()
    attempt = UploadAttempt(
        id=attempt_id,
        state="ACTIVE",
        claim_id=None,
        storage_prefix=f"uploads/{attempt_id}",
        lease_expires_at=created_at + UPLOAD_LEASE_DURATION,
        created_at=created_at,
        updated_at=created_at,
    )
    session.add(attempt)
    try:
        await session.commit()
    except Exception as exc:
        await _rollback_quietly(session)
        raise ClaimSubmissionError(
            ClaimErrorCode.SUBMISSION_UNAVAILABLE,
            SUBMISSION_UNAVAILABLE_MESSAGE,
        ) from exc
    return attempt


async def reconcile_expired_upload_attempts(
    session: AsyncSession,
    *,
    storage: DocumentStorage,
    now: datetime | None = None,
) -> int:
    cutoff = now or utc_now()
    attempt_state = cast(Any, UploadAttempt.state)
    lease_expires_at = cast(Any, UploadAttempt.lease_expires_at)
    try:
        result = await session.execute(
            select(UploadAttempt).where(
                attempt_state.in_(("ACTIVE", "PROMOTING")),
                lease_expires_at <= cutoff,
            )
        )
        attempts = list(result.scalars())
        for attempt in attempts:
            await storage.delete_prefix(attempt.storage_prefix)
            attempt.state = "ABANDONED"
            attempt.updated_at = cutoff
        await session.commit()
    except Exception:
        await _rollback_quietly(session)
        raise
    return len(attempts)
