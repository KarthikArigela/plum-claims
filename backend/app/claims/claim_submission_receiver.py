import asyncio
import codecs
import contextlib
import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from pydantic import ValidationError
from python_multipart.multipart import END, MultipartParser, parse_options_header
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect, Request

from app.app_settings import Settings, settings
from app.claims.claim_contracts import (
    IDEMPOTENCY_KEY_HEADER,
    ClaimErrorCode,
    ClaimSubmission,
    ClaimSubmissionError,
)
from app.claims.claim_submission_rate_limits import (
    enforce_submission_rate_limits,
    resolve_client_address,
)
from app.claims.document_validation import validate_document
from app.claims.temporary_upload_attempts import (
    SUBMISSION_UNAVAILABLE_MESSAGE,
    UPLOAD_LEASE_DURATION,
    StagedDocument,
    StagedUpload,
    abandon_upload_attempt,
    create_upload_attempt,
    format_size_limit,
    normalize_display_filename,
)
from app.db.db_tables import UploadAttempt, utc_now
from app.document_storage import DocumentStorage, DocumentWriter

if TYPE_CHECKING:
    from python_multipart.multipart import MultipartCallbacks

PARSER_FEED_CHUNK_BYTES = 64 * 1024
FILE_FIELD_NAME = "files"
IDEMPOTENCY_FORM_FIELD = "idempotency_key"
ALLOWED_FORM_FIELDS = frozenset(
    {
        "employee_id",
        "patient_id",
        "category",
        "treatment_date",
        "claimed_amount",
        "currency",
        IDEMPOTENCY_FORM_FIELD,
    }
)
INVALID_CONTENT_TYPE_MESSAGE = (
    "Submit the claim as multipart/form-data with claim fields and files."
)
INVALID_MULTIPART_MESSAGE = (
    "The multipart request is malformed. Submit valid multipart/form-data fields and files."
)
TRUNCATED_MULTIPART_MESSAGE = (
    "The multipart request ended before all fields and files were complete. "
    "Retry the full submission."
)
INTERRUPTED_UPLOAD_MESSAGE = (
    "The upload was interrupted before the request completed. Retry the full submission."
)
MISSING_IDEMPOTENCY_MESSAGE = (
    "Provide an idempotency key using the Idempotency-Key header or the "
    "idempotency_key form field."
)
DUPLICATE_IDEMPOTENCY_MESSAGE = (
    "Provide exactly one idempotency key using either the Idempotency-Key header "
    "or the idempotency_key form field."
)
INVALID_IDEMPOTENCY_MESSAGE = (
    "The idempotency key is invalid. Use 1-255 characters from letters, numbers, "
    "'.', '_', ':', or '-'."
)
MISSING_FILES_MESSAGE = "At least one document file is required."
EMPTY_FILE_MESSAGE = "The uploaded file is empty. Upload a readable PDF or image."


@dataclass(frozen=True)
class StagedClaimSubmission:
    submission: ClaimSubmission
    upload: StagedUpload


@dataclass
class _StagedFilePart:
    original_filename: str
    upload_order: int
    storage_key: str | None = None
    writer: DocumentWriter | None = None
    sha256: Any = field(default_factory=hashlib.sha256)
    size_bytes: int = 0


@dataclass
class _CurrentPart:
    field_name: str
    file_part: _StagedFilePart | None = None
    data: bytearray = field(default_factory=bytearray)


@dataclass(frozen=True)
class _CompletedFile:
    storage_key: str
    original_filename: str
    size_bytes: int
    sha256: str
    upload_order: int


def _parse_content_type(value: str | None) -> tuple[bytes, str]:
    if value is None:
        message = INVALID_CONTENT_TYPE_MESSAGE
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)

    try:
        content_type, params = parse_options_header(value)
    except Exception as exc:
        raise ClaimSubmissionError(
            ClaimErrorCode.INVALID_REQUEST,
            INVALID_CONTENT_TYPE_MESSAGE,
        ) from exc

    if content_type.lower() != b"multipart/form-data":
        message = INVALID_CONTENT_TYPE_MESSAGE
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)

    boundary = params.get(b"boundary")
    if not boundary:
        message = "The multipart request is missing a boundary."
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)

    charset_bytes = params.get(b"charset", b"utf-8")
    try:
        charset_name = charset_bytes.decode("latin-1")
        codec_name = codecs.lookup(charset_name).name
    except (AttributeError, UnicodeDecodeError, LookupError) as exc:
        message = "The multipart request uses an unsupported character set."
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message) from exc

    return bytes(boundary), codec_name


def _validation_error(exc: ValidationError) -> ClaimSubmissionError:
    errors = exc.errors()
    if not errors:
        message = "Invalid claim submission."
        return ClaimSubmissionError(ClaimErrorCode.INVALID_CLAIM, message)
    first = errors[0]
    location = [str(part) for part in first.get("loc", ())]
    field_name = ".".join(part for part in location if part != "__root__") or "claim"

    if field_name == IDEMPOTENCY_FORM_FIELD:
        return ClaimSubmissionError(
            ClaimErrorCode.INVALID_IDEMPOTENCY_KEY,
            INVALID_IDEMPOTENCY_MESSAGE,
        )
    if first.get("type") == "missing":
        message = f"Missing required claim field: {field_name}."
        return ClaimSubmissionError(ClaimErrorCode.INVALID_CLAIM, message)
    message = f"Invalid value for claim field: {field_name}."
    return ClaimSubmissionError(ClaimErrorCode.INVALID_CLAIM, message)


class _MultipartIntake:
    def __init__(
        self,
        request: Request,
        session: AsyncSession,
        *,
        storage: DocumentStorage,
        config: Settings,
        idempotency_header: str | None,
        now: datetime | None,
    ) -> None:
        self._request = request
        self._session = session
        self._storage = storage
        self._config = config
        self._idempotency_header = idempotency_header
        self._now = now
        self._charset = "utf-8"
        self._fields: dict[str, str] = {}
        self._seen_fields: set[str] = set()
        self._current: _CurrentPart | None = None
        self._header_name = bytearray()
        self._header_value = bytearray()
        self._raw_headers: list[tuple[bytes, bytes]] = []
        self._file_count = 0
        self._total_file_bytes = 0
        self._all_file_parts: list[_StagedFilePart] = []
        self._pending_started: list[_StagedFilePart] = []
        self._pending_writes: list[tuple[_StagedFilePart, bytes]] = []
        self._pending_finished: list[_StagedFilePart] = []
        self._completed_files: list[_CompletedFile] = []
        self._attempt: UploadAttempt | None = None
        self._attempt_id: UUID | None = None
        self._attempt_storage_prefix: str | None = None

    async def run(self) -> StagedClaimSubmission:
        try:
            return await self._execute()
        except ClaimSubmissionError:
            await self._cleanup_failure()
            raise
        except ClientDisconnect as exc:
            await self._cleanup_failure()
            raise ClaimSubmissionError(
                ClaimErrorCode.INVALID_REQUEST,
                INTERRUPTED_UPLOAD_MESSAGE,
            ) from exc
        except Exception as exc:
            await self._cleanup_failure()
            raise ClaimSubmissionError(
                ClaimErrorCode.SUBMISSION_UNAVAILABLE,
                SUBMISSION_UNAVAILABLE_MESSAGE,
            ) from exc

    async def _execute(self) -> StagedClaimSubmission:
        await self._receive_and_parse()
        await enforce_submission_rate_limits(
            self._session,
            client_address=resolve_client_address(self._request, self._config),
            employee_id=self._fields.get("employee_id"),
            config=self._config,
        )
        submission = self._build_submission()
        staged_documents = await self._validate_staged_files()
        attempt = self._attempt
        if attempt is None:
            message = MISSING_FILES_MESSAGE
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)

        promoted_at = self._now or utc_now()
        attempt.state = "PROMOTING"
        attempt.updated_at = promoted_at
        attempt.lease_expires_at = max(
            attempt.lease_expires_at,
            promoted_at + UPLOAD_LEASE_DURATION,
        )
        await self._session.commit()
        return StagedClaimSubmission(
            submission=submission,
            upload=StagedUpload(
                attempt_id=attempt.id,
                storage_prefix=attempt.storage_prefix,
                lease_expires_at=attempt.lease_expires_at,
                documents=staged_documents,
            ),
        )

    async def _receive_and_parse(self) -> None:
        boundary, charset = _parse_content_type(self._request.headers.get("content-type"))
        self._charset = charset
        self._validate_content_length()
        parser = self._make_parser(boundary)
        received_bytes = 0
        try:
            async for chunk in self._request.stream():
                received_bytes += len(chunk)
                if received_bytes > self._config.max_request_body_bytes:
                    raise self._request_body_too_large()
                if not chunk:
                    continue
                for offset in range(0, len(chunk), PARSER_FEED_CHUNK_BYTES):
                    piece = chunk[offset : offset + PARSER_FEED_CHUNK_BYTES]
                    try:
                        parser.write(piece)
                    except ClaimSubmissionError:
                        raise
                    except Exception as exc:
                        raise ClaimSubmissionError(
                            ClaimErrorCode.INVALID_REQUEST,
                            INVALID_MULTIPART_MESSAGE,
                        ) from exc
                    await self._flush_pending()
        except ClientDisconnect as exc:
            raise ClaimSubmissionError(
                ClaimErrorCode.INVALID_REQUEST,
                INTERRUPTED_UPLOAD_MESSAGE,
            ) from exc

        try:
            parser.finalize()
        except Exception as exc:
            raise ClaimSubmissionError(
                ClaimErrorCode.INVALID_REQUEST,
                INVALID_MULTIPART_MESSAGE,
            ) from exc
        if parser.state != END:
            message = TRUNCATED_MULTIPART_MESSAGE
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)
        await self._flush_pending()

    def _validate_content_length(self) -> None:
        raw_length = self._request.headers.get("content-length")
        if raw_length is None:
            return
        try:
            content_length = int(raw_length)
        except ValueError as exc:
            message = "The Content-Length header must be a non-negative integer."
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message) from exc
        if content_length < 0:
            message = "The Content-Length header must be a non-negative integer."
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)
        if content_length > self._config.max_request_body_bytes:
            raise self._request_body_too_large()

    def _request_body_too_large(self) -> ClaimSubmissionError:
        limit = format_size_limit(self._config.max_request_body_bytes)
        message = f"The submission request exceeds the {limit} request-body limit."
        return ClaimSubmissionError(ClaimErrorCode.UPLOAD_TOO_LARGE, message)

    def _make_parser(self, boundary: bytes) -> MultipartParser:
        callbacks: MultipartCallbacks = {
            "on_part_begin": self._on_part_begin,
            "on_part_data": self._on_part_data,
            "on_part_end": self._on_part_end,
            "on_header_field": self._on_header_field,
            "on_header_value": self._on_header_value,
            "on_header_end": self._on_header_end,
            "on_headers_finished": self._on_headers_finished,
            "on_end": self._on_end,
        }
        try:
            return MultipartParser(boundary, callbacks)
        except Exception as exc:
            raise ClaimSubmissionError(
                ClaimErrorCode.INVALID_REQUEST,
                INVALID_MULTIPART_MESSAGE,
            ) from exc

    def _on_part_begin(self) -> None:
        self._current = None
        self._header_name.clear()
        self._header_value.clear()
        self._raw_headers = []

    def _on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._header_name.extend(data[start:end])

    def _on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._header_value.extend(data[start:end])

    def _on_header_end(self) -> None:
        self._raw_headers.append((bytes(self._header_name).lower(), bytes(self._header_value)))
        self._header_name.clear()
        self._header_value.clear()

    def _on_headers_finished(self) -> None:
        disposition_value = next(
            (value for name, value in self._raw_headers if name == b"content-disposition"),
            None,
        )
        if disposition_value is None:
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, INVALID_MULTIPART_MESSAGE)

        try:
            disposition, options = parse_options_header(disposition_value)
        except Exception as exc:
            raise ClaimSubmissionError(
                ClaimErrorCode.INVALID_REQUEST,
                INVALID_MULTIPART_MESSAGE,
            ) from exc
        if disposition != b"form-data":
            raise ClaimSubmissionError(
                ClaimErrorCode.INVALID_REQUEST,
                INVALID_MULTIPART_MESSAGE,
            )
        try:
            raw_field_name = options[b"name"]
        except KeyError as exc:
            raise ClaimSubmissionError(
                ClaimErrorCode.INVALID_REQUEST,
                INVALID_MULTIPART_MESSAGE,
            ) from exc
        field_name = self._decode_part_value(raw_field_name, "field name")

        if b"filename" in options:
            filename = self._decode_part_value(options[b"filename"], "filename")
            self._start_file_part(field_name, filename)
        else:
            self._start_form_field(field_name)

    def _decode_part_value(self, value: bytes, label: str) -> str:
        try:
            return value.decode(self._charset)
        except UnicodeDecodeError as exc:
            message = f"The multipart {label} is not valid {self._charset} text."
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message) from exc

    def _start_file_part(self, field_name: str, filename: str) -> None:
        if field_name != FILE_FIELD_NAME:
            message = "Upload document files using the 'files' form field."
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)
        self._file_count += 1
        if self._file_count > self._config.max_document_files:
            message = (
                f"Upload at most {self._config.max_document_files} document files per submission."
            )
            raise ClaimSubmissionError(ClaimErrorCode.TOO_MANY_DOCUMENTS, message)

        part = _StagedFilePart(
            original_filename=normalize_display_filename(filename),
            upload_order=self._file_count,
        )
        self._all_file_parts.append(part)
        self._pending_started.append(part)
        self._current = _CurrentPart(field_name=field_name, file_part=part)

    def _start_form_field(self, field_name: str) -> None:
        if field_name not in ALLOWED_FORM_FIELDS:
            if field_name == FILE_FIELD_NAME:
                message = "'files' must be uploaded as a file part."
                raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)
            message = "Unexpected form field. Submit only the documented claim fields and files."
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)
        if field_name in self._seen_fields:
            if field_name == IDEMPOTENCY_FORM_FIELD:
                message = DUPLICATE_IDEMPOTENCY_MESSAGE
                raise ClaimSubmissionError(ClaimErrorCode.INVALID_IDEMPOTENCY_KEY, message)
            message = f"Submit the '{field_name}' form field at most once."
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)
        self._seen_fields.add(field_name)
        self._current = _CurrentPart(field_name=field_name)

    def _on_part_data(self, data: bytes, start: int, end: int) -> None:
        current = self._current
        if current is None:
            return
        chunk = bytes(data[start:end])
        if not chunk:
            return

        if current.file_part is not None:
            part = current.file_part
            next_file_size = part.size_bytes + len(chunk)
            if next_file_size > self._config.max_document_file_bytes:
                message = (
                    "An uploaded file exceeds the "
                    f"{format_size_limit(self._config.max_document_file_bytes)} per-file limit."
                )
                raise ClaimSubmissionError(ClaimErrorCode.UPLOAD_TOO_LARGE, message)
            if self._total_file_bytes + len(chunk) > self._config.max_document_total_bytes:
                message = (
                    "The uploaded files exceed the "
                    f"{format_size_limit(self._config.max_document_total_bytes)} "
                    "total upload limit."
                )
                raise ClaimSubmissionError(ClaimErrorCode.UPLOAD_TOO_LARGE, message)
            part.size_bytes = next_file_size
            self._total_file_bytes += len(chunk)
            self._pending_writes.append((part, chunk))
            return

        if len(current.data) + len(chunk) > self._config.max_form_field_bytes:
            message = (
                f"The '{current.field_name}' form field exceeds the "
                f"{self._config.max_form_field_bytes}-byte limit."
            )
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)
        current.data.extend(chunk)

    def _on_part_end(self) -> None:
        current = self._current
        if current is None:
            return
        if current.file_part is not None:
            self._pending_finished.append(current.file_part)
        else:
            try:
                self._fields[current.field_name] = current.data.decode(self._charset)
            except UnicodeDecodeError as exc:
                message = (
                    f"The '{current.field_name}' form field is not valid "
                    f"{self._charset} text."
                )
                raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message) from exc
        self._current = None

    def _on_end(self) -> None:
        pass

    async def _flush_pending(self) -> None:
        for part in self._pending_started:
            await self._ensure_writer(part)
        self._pending_started.clear()

        for part, chunk in self._pending_writes:
            if part.writer is None:
                message = "Document staging failed before the upload was complete."
                raise ClaimSubmissionError(ClaimErrorCode.SUBMISSION_UNAVAILABLE, message)
            await part.writer.write(chunk)
            part.sha256.update(chunk)
        self._pending_writes.clear()

        for part in self._pending_finished:
            await self._finish_part(part)
        self._pending_finished.clear()

    async def _ensure_writer(self, part: _StagedFilePart) -> None:
        if self._attempt is None:
            self._attempt = await create_upload_attempt(self._session, now=self._now)
            self._attempt_id = self._attempt.id
            self._attempt_storage_prefix = self._attempt.storage_prefix
        if part.storage_key is None:
            part.storage_key = f"{self._attempt.storage_prefix}/documents/{uuid4()}"
        if part.writer is None:
            part.writer = await self._storage.open_writer(part.storage_key)

    async def _finish_part(self, part: _StagedFilePart) -> None:
        if part.size_bytes == 0:
            message = EMPTY_FILE_MESSAGE
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_DOCUMENT, message)
        if part.writer is None or part.storage_key is None:
            message = "Document staging failed before the upload was complete."
            raise ClaimSubmissionError(ClaimErrorCode.SUBMISSION_UNAVAILABLE, message)
        await part.writer.commit()
        part.writer = None
        self._completed_files.append(
            _CompletedFile(
                storage_key=part.storage_key,
                original_filename=part.original_filename,
                size_bytes=part.size_bytes,
                sha256=part.sha256.hexdigest(),
                upload_order=part.upload_order,
            )
        )

    def _build_submission(self) -> ClaimSubmission:
        fields = dict(self._fields)
        has_form_key = IDEMPOTENCY_FORM_FIELD in fields
        has_header_key = self._idempotency_header is not None
        if has_form_key and has_header_key:
            message = DUPLICATE_IDEMPOTENCY_MESSAGE
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_IDEMPOTENCY_KEY, message)
        if not has_form_key and not has_header_key:
            message = MISSING_IDEMPOTENCY_MESSAGE
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_IDEMPOTENCY_KEY, message)
        if has_header_key:
            assert self._idempotency_header is not None
            fields[IDEMPOTENCY_FORM_FIELD] = self._idempotency_header

        try:
            return ClaimSubmission.model_validate(fields)
        except ValidationError as exc:
            raise _validation_error(exc) from exc

    async def _validate_staged_files(self) -> tuple[StagedDocument, ...]:
        if not self._completed_files:
            message = MISSING_FILES_MESSAGE
            raise ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, message)

        staged_documents: list[StagedDocument] = []
        total_pages = 0
        for staged_file in self._completed_files:
            content = await self._storage.read(staged_file.storage_key)
            remaining_pages = self._config.max_document_total_pages - total_pages
            metadata = await asyncio.to_thread(
                validate_document,
                content,
                max_pages=remaining_pages,
            )
            if (
                metadata.size_bytes != staged_file.size_bytes
                or metadata.sha256 != staged_file.sha256
            ):
                message = "The staged document could not be verified. Please retry the submission."
                raise ClaimSubmissionError(ClaimErrorCode.SUBMISSION_UNAVAILABLE, message)
            total_pages += metadata.page_count
            staged_documents.append(
                StagedDocument(
                    storage_key=staged_file.storage_key,
                    original_filename=staged_file.original_filename,
                    media_type=metadata.media_type,
                    size_bytes=metadata.size_bytes,
                    sha256=staged_file.sha256,
                    page_count=metadata.page_count,
                    upload_order=staged_file.upload_order,
                )
            )
        return tuple(staged_documents)

    async def _cleanup_failure(self) -> None:
        await self._abort_open_writers()
        attempt_id = self._attempt_id
        storage_prefix = self._attempt_storage_prefix
        if attempt_id is None or storage_prefix is None:
            return
        await abandon_upload_attempt(
            self._session,
            self._storage,
            attempt_id=attempt_id,
            storage_prefix=storage_prefix,
        )

    async def _abort_open_writers(self) -> None:
        for part in self._all_file_parts:
            writer = part.writer
            if writer is None:
                continue
            with contextlib.suppress(Exception):
                await writer.abort()
            part.writer = None


async def ingest_claim_submission(
    request: Request,
    session: AsyncSession,
    *,
    storage: DocumentStorage,
    config: Settings | None = None,
    now: datetime | None = None,
) -> StagedClaimSubmission:
    resolved_config = config or settings
    idempotency_values = request.headers.getlist(IDEMPOTENCY_KEY_HEADER)
    if len(idempotency_values) > 1:
        message = DUPLICATE_IDEMPOTENCY_MESSAGE
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_IDEMPOTENCY_KEY, message)

    intake = _MultipartIntake(
        request,
        session,
        storage=storage,
        config=resolved_config,
        idempotency_header=idempotency_values[0] if idempotency_values else None,
        now=now,
    )
    return await intake.run()
