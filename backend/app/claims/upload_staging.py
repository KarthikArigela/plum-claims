import asyncio
import contextlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.claims.contracts import ClaimErrorCode, ClaimSubmissionError
from app.claims.document_validation import validate_document
from app.config import Settings, settings
from app.db.models import UploadAttempt
from app.storage import DocumentStorage

UPLOAD_LEASE_DURATION = timedelta(minutes=5)
UPLOAD_READ_CHUNK_BYTES = 1024 * 1024
MAX_DISPLAY_FILENAME_LENGTH = 512
BYTES_PER_MEGABYTE = 1024 * 1024
BYTES_PER_KILOBYTE = 1024
SUBMISSION_UNAVAILABLE_MESSAGE = "Claim submission is temporarily unavailable. Please try again."


class UploadSource(Protocol):
    filename: str | None

    async def read(self, size: int = -1) -> bytes: ...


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


def _utc_now() -> datetime:
    return datetime.now(UTC)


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


async def _read_bounded(
    upload: UploadSource,
    *,
    max_file_bytes: int,
    max_total_bytes: int,
    current_total_bytes: int,
) -> bytes:
    content = bytearray()
    while True:
        chunk = await upload.read(UPLOAD_READ_CHUNK_BYTES)
        if not chunk:
            return bytes(content)

        next_file_size = len(content) + len(chunk)
        if next_file_size > max_file_bytes:
            message = (
                "An uploaded file exceeds the "
                f"{format_size_limit(max_file_bytes)} per-file limit."
            )
            raise ClaimSubmissionError(ClaimErrorCode.UPLOAD_TOO_LARGE, message)

        if current_total_bytes + next_file_size > max_total_bytes:
            message = (
                "The uploaded files exceed the "
                f"{format_size_limit(max_total_bytes)} total upload limit."
            )
            raise ClaimSubmissionError(ClaimErrorCode.UPLOAD_TOO_LARGE, message)

        content.extend(chunk)


async def _rollback_quietly(session: AsyncSession) -> None:
    with contextlib.suppress(Exception):
        await session.rollback()


async def abandon_upload_attempt(
    session: AsyncSession,
    storage: DocumentStorage,
    *,
    attempt_id: UUID,
    storage_prefix: str,
) -> None:
    cleaned = True
    try:
        await storage.delete_prefix(storage_prefix)
    except Exception:
        cleaned = False

    await _rollback_quietly(session)
    if not cleaned:
        return

    try:
        attempt = await session.get(UploadAttempt, attempt_id)
        if attempt is not None and attempt.state != "COMMITTED":
            attempt.state = "ABANDONED"
            attempt.updated_at = _utc_now()
            await session.commit()
    except Exception:
        await _rollback_quietly(session)


async def create_upload_attempt(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> UploadAttempt:
    attempt_id = uuid4()
    created_at = now or _utc_now()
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


async def stage_document_uploads(
    session: AsyncSession,
    uploads: Sequence[UploadSource],
    *,
    storage: DocumentStorage,
    config: Settings | None = None,
    now: datetime | None = None,
) -> StagedUpload:
    resolved_config = config or settings
    upload_list = list(uploads)
    if not upload_list:
        message = "At least one document file is required."
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)
    if len(upload_list) > resolved_config.max_document_files:
        message = (
            f"Upload at most {resolved_config.max_document_files} document files per submission."
        )
        raise ClaimSubmissionError(ClaimErrorCode.TOO_MANY_DOCUMENTS, message)

    filenames = [normalize_display_filename(upload.filename) for upload in upload_list]
    attempt = await create_upload_attempt(session, now=now)
    staged_documents: list[StagedDocument] = []
    total_bytes = 0
    total_pages = 0
    try:
        for upload_order, (upload, filename) in enumerate(
            zip(upload_list, filenames, strict=True),
            start=1,
        ):
            content = await _read_bounded(
                upload,
                max_file_bytes=resolved_config.max_document_file_bytes,
                max_total_bytes=resolved_config.max_document_total_bytes,
                current_total_bytes=total_bytes,
            )
            total_bytes += len(content)
            remaining_pages = resolved_config.max_document_total_pages - total_pages
            metadata = await asyncio.to_thread(
                validate_document,
                content,
                max_pages=remaining_pages,
            )
            total_pages += metadata.page_count

            storage_key = f"{attempt.storage_prefix}/documents/{uuid4()}"
            await storage.write(storage_key, content)
            staged_documents.append(
                StagedDocument(
                    storage_key=storage_key,
                    original_filename=filename,
                    media_type=metadata.media_type,
                    size_bytes=metadata.size_bytes,
                    sha256=metadata.sha256,
                    page_count=metadata.page_count,
                    upload_order=upload_order,
                )
            )

        attempt.state = "PROMOTING"
        attempt.updated_at = _utc_now()
        await session.commit()
    except ClaimSubmissionError:
        await abandon_upload_attempt(
            session,
            storage,
            attempt_id=attempt.id,
            storage_prefix=attempt.storage_prefix,
        )
        raise
    except Exception as exc:
        await abandon_upload_attempt(
            session,
            storage,
            attempt_id=attempt.id,
            storage_prefix=attempt.storage_prefix,
        )
        raise ClaimSubmissionError(
            ClaimErrorCode.SUBMISSION_UNAVAILABLE,
            SUBMISSION_UNAVAILABLE_MESSAGE,
        ) from exc

    return StagedUpload(
        attempt_id=attempt.id,
        storage_prefix=attempt.storage_prefix,
        lease_expires_at=attempt.lease_expires_at,
        documents=tuple(staged_documents),
    )


async def reconcile_expired_upload_attempts(
    session: AsyncSession,
    *,
    storage: DocumentStorage,
    now: datetime | None = None,
) -> int:
    cutoff = now or _utc_now()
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
