from __future__ import annotations

import hashlib
from collections.abc import Sequence
from io import BytesIO
from typing import Any

import pymupdf
import pytest
from PIL import Image
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request

from app.app_settings import Settings
from app.claims.claim_contracts import ClaimErrorCode, ClaimSubmissionError
from app.claims.claim_submission_receiver import ingest_claim_submission
from app.db.db_tables import UploadAttempt
from app.document_storage import LocalDocumentStorage

BOUNDARY = "plum-test-boundary"
MAX_FILES = 3
MAX_FILE_BYTES = 100_000
MAX_TOTAL_BYTES = 200_000
MAX_TOTAL_PAGES = 10
MAX_REQUEST_BODY_BYTES = 300_000
MAX_FORM_FIELD_BYTES = 4096
RATE_LIMIT = 5
TWO_DOCUMENTS = 2
TWO_PAGES = 2
SECOND_COMMIT_CALL = 2
SECOND_WRITE_CALL = 2
SMALL_IMAGE_SIZE = (20, 20)
CHUNK_SIZE = 19
SIMULATED_DATABASE_FAILURE = "simulated database failure"
SIMULATED_STORAGE_FAILURE = "simulated storage failure"


def make_settings(storage: LocalDocumentStorage, **overrides: object) -> Settings:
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
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def make_image(image_format: str = "PNG") -> bytes:
    buffer = BytesIO()
    Image.new("RGB", SMALL_IMAGE_SIZE, "white").save(buffer, format=image_format)
    return bytes(buffer.getvalue())


def make_pdf(page_count: int = 1) -> bytes:
    document = pymupdf.open()
    for page_number in range(page_count):
        page = document.new_page()
        page.insert_text((72, 72), f"Synthetic page {page_number + 1}")
    content = document.tobytes()
    document.close()
    return bytes(content)


def base_fields(
    *,
    include_idempotency_key: bool = True,
    **overrides: str | None,
) -> list[tuple[str, str]]:
    values: dict[str, str] = {
        "employee_id": "EMP001",
        "patient_id": "DEP001",
        "category": "CONSULTATION",
        "treatment_date": "2024-11-01",
        "claimed_amount": "1250.50",
        "currency": "INR",
        "idempotency_key": "submission-001",
    }
    if not include_idempotency_key:
        values.pop("idempotency_key")
    for key, value in overrides.items():
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
    return list(values.items())


def build_multipart(
    *,
    fields: Sequence[tuple[str, str]] = (),
    files: Sequence[tuple[str, str, bytes]] = (),
    boundary: str = BOUNDARY,
) -> bytes:
    parts: list[bytes] = []
    for name, value in fields:
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        )
        parts.append(value.encode())
        parts.append(b"\r\n")
    for field_name, filename, content in files:
        parts.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; '
                f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'
            ).encode()
        )
        parts.append(content)
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts)


def make_request(  # noqa: PLR0913
    body: bytes,
    *,
    content_type: str = f"multipart/form-data; boundary={BOUNDARY}",
    headers: Sequence[tuple[bytes, bytes]] = (),
    chunks: Sequence[bytes] | None = None,
    disconnect: bool = False,
    delivered: list[int] | None = None,
) -> Request:
    raw_headers = [
        (name.lower(), value)
        for name, value in [(b"content-type", content_type.encode("latin-1")), *headers]
    ]
    pieces = list(chunks) if chunks is not None else ([body] if body else [])
    index = 0

    async def receive() -> dict[str, object]:
        nonlocal index
        if index < len(pieces):
            piece = pieces[index]
            index += 1
            if delivered is not None:
                delivered.append(len(piece))
            more_body = True if disconnect else index < len(pieces)
            return {"type": "http.request", "body": piece, "more_body": more_body}
        if disconnect:
            return {"type": "http.disconnect"}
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
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    return Request(scope, receive)


def split_chunks(body: bytes, size: int = CHUNK_SIZE) -> list[bytes]:
    return [body[index : index + size] for index in range(0, len(body), size)]


async def upload_attempt_rows(db_session) -> list[tuple[str, str, object]]:
    result = await db_session.execute(
        text("SELECT state, storage_prefix, claim_id FROM upload_attempts")
    )
    return [tuple(row) for row in result.all()]


async def count_claims(db_session) -> int:
    count = await db_session.scalar(text("SELECT count(*) FROM claims"))
    assert count is not None
    return int(count)


def stored_files_exist(storage: LocalDocumentStorage) -> bool:
    if not storage.root.exists():
        return False
    return any(path.is_file() for path in storage.root.rglob("*"))


class FailingStreamWriter:
    def __init__(
        self,
        delegate,
        storage: FailingStreamingStorage,
    ) -> None:
        self._delegate = delegate
        self._storage = storage

    async def write(self, content: bytes) -> None:
        self._storage.write_calls += 1
        if self._storage.write_calls == self._storage.fail_on_write:
            await self._delegate.abort()
            raise OSError(SIMULATED_STORAGE_FAILURE)
        await self._delegate.write(content)

    async def commit(self) -> None:
        await self._delegate.commit()

    async def abort(self) -> None:
        await self._delegate.abort()


class FailingStreamingStorage:
    def __init__(self, delegate: LocalDocumentStorage, *, fail_on_write: int) -> None:
        self.delegate = delegate
        self.fail_on_write = fail_on_write
        self.write_calls = 0

    async def write(self, key: str, content: bytes) -> None:
        await self.delegate.write(key, content)

    async def open_writer(self, key: str):
        delegate_writer = await self.delegate.open_writer(key)
        return FailingStreamWriter(delegate_writer, self)

    async def read(self, key: str) -> bytes:
        return await self.delegate.read(key)

    async def promote(self, source_key: str, destination_key: str) -> None:
        await self.delegate.promote(source_key, destination_key)

    async def delete_prefix(self, prefix: str) -> None:
        await self.delegate.delete_prefix(prefix)

    async def exists(self, key: str) -> bool:
        return await self.delegate.exists(key)


async def test_valid_chunked_multipart_submission_streams_and_stages_files(
    db_session,
    document_storage: LocalDocumentStorage,
):
    pdf = make_pdf(page_count=TWO_PAGES)
    image = make_image()
    fields = base_fields()
    body = build_multipart(
        fields=fields,
        files=[
            ("files", "../../prescription.pdf", pdf),
            ("files", r"C:\sensitive\scan.png", image),
        ],
    )
    config = make_settings(document_storage)

    staged = await ingest_claim_submission(
        make_request(body, chunks=split_chunks(body)),
        db_session,
        storage=document_storage,
        config=config,
    )

    assert staged.submission.employee_id == "EMP001"
    assert staged.submission.patient_id == "DEP001"
    assert staged.submission.idempotency_key == "submission-001"
    assert len(staged.upload.documents) == TWO_DOCUMENTS
    first, second = staged.upload.documents
    assert first.original_filename == "prescription.pdf"
    assert first.media_type == "application/pdf"
    assert first.size_bytes == len(pdf)
    assert first.sha256 == hashlib.sha256(pdf).hexdigest()
    assert first.page_count == TWO_PAGES
    assert first.upload_order == 1
    assert second.original_filename == "scan.png"
    assert second.media_type == "image/png"
    assert second.sha256 == hashlib.sha256(image).hexdigest()
    assert second.page_count == 1
    assert second.upload_order == TWO_DOCUMENTS
    assert "prescription" not in first.storage_key
    assert "sensitive" not in second.storage_key
    assert first.storage_key.startswith(f"{staged.upload.storage_prefix}/documents/")
    assert second.storage_key.startswith(f"{staged.upload.storage_prefix}/documents/")
    assert await document_storage.read(first.storage_key) == pdf
    assert await document_storage.read(second.storage_key) == image
    assert not list(document_storage.root.rglob(".upload-*.tmp"))

    attempt = await db_session.get(UploadAttempt, staged.upload.attempt_id)
    assert attempt is not None
    assert attempt.state == "PROMOTING"
    assert attempt.claim_id is None
    assert await count_claims(db_session) == 0


async def test_idempotency_key_can_come_from_header(
    db_session,
    document_storage: LocalDocumentStorage,
):
    body = build_multipart(
        fields=base_fields(include_idempotency_key=False),
        files=[("files", "scan.png", make_image())],
    )

    staged = await ingest_claim_submission(
        make_request(body, headers=[(b"idempotency-key", b"header-key-1")]),
        db_session,
        storage=document_storage,
        config=make_settings(document_storage),
    )

    assert staged.submission.idempotency_key == "header-key-1"
    assert len(staged.upload.documents) == 1


async def test_missing_duplicate_and_conflicting_idempotency_keys_are_rejected(
    db_session,
    document_storage: LocalDocumentStorage,
):
    image = make_image()
    config = make_settings(document_storage)

    missing_body = build_multipart(
        fields=base_fields(include_idempotency_key=False),
        files=[("files", "scan.png", image)],
    )
    with pytest.raises(ClaimSubmissionError) as missing:
        await ingest_claim_submission(
            make_request(missing_body),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert missing.value.code is ClaimErrorCode.INVALID_IDEMPOTENCY_KEY
    assert "idempotency key" in missing.value.message.lower()
    assert all(row[0] == "ABANDONED" for row in await upload_attempt_rows(db_session))
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    duplicate_field_body = build_multipart(
        fields=[*base_fields(), ("idempotency_key", "second-key")],
        files=[("files", "scan.png", image)],
    )
    with pytest.raises(ClaimSubmissionError) as duplicate_field:
        await ingest_claim_submission(
            make_request(duplicate_field_body),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert duplicate_field.value.code is ClaimErrorCode.INVALID_IDEMPOTENCY_KEY
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    delivered: list[int] = []
    duplicate_header_body = build_multipart(
        fields=base_fields(include_idempotency_key=False),
        files=[("files", "scan.png", image)],
    )
    with pytest.raises(ClaimSubmissionError) as duplicate_header:
        await ingest_claim_submission(
            make_request(
                duplicate_header_body,
                headers=[
                    (b"idempotency-key", b"header-key-1"),
                    (b"idempotency-key", b"header-key-2"),
                ],
                delivered=delivered,
            ),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert duplicate_header.value.code is ClaimErrorCode.INVALID_IDEMPOTENCY_KEY
    assert delivered == []
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    conflicting_body = build_multipart(
        fields=base_fields(),
        files=[("files", "scan.png", image)],
    )
    with pytest.raises(ClaimSubmissionError) as conflicting:
        await ingest_claim_submission(
            make_request(
                conflicting_body,
                headers=[(b"idempotency-key", b"header-key-1")],
            ),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert conflicting.value.code is ClaimErrorCode.INVALID_IDEMPOTENCY_KEY
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_malformed_form_fields_are_rejected(
    db_session,
    document_storage: LocalDocumentStorage,
):
    image = make_image()
    config = make_settings(document_storage)

    duplicate_body = build_multipart(
        fields=[*base_fields(), ("category", "DENTAL")],
        files=[("files", "scan.png", image)],
    )
    with pytest.raises(ClaimSubmissionError) as duplicate:
        await ingest_claim_submission(
            make_request(duplicate_body),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert duplicate.value.code is ClaimErrorCode.INVALID_REQUEST
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    unknown_body = build_multipart(
        fields=[*base_fields(), ("unexpected_field", "value")],
        files=[("files", "scan.png", image)],
    )
    with pytest.raises(ClaimSubmissionError) as unknown:
        await ingest_claim_submission(
            make_request(unknown_body),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert unknown.value.code is ClaimErrorCode.INVALID_REQUEST
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    invalid_value_body = build_multipart(
        fields=base_fields(treatment_date="2024-02-30"),
        files=[("files", "scan.png", image)],
    )
    with pytest.raises(ClaimSubmissionError) as invalid_value:
        await ingest_claim_submission(
            make_request(invalid_value_body),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert invalid_value.value.code is ClaimErrorCode.INVALID_CLAIM
    assert "treatment_date" in invalid_value.value.message
    assert "2024-02-30" not in invalid_value.value.message
    assert all(row[0] == "ABANDONED" for row in await upload_attempt_rows(db_session))
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_missing_and_empty_files_are_rejected(
    db_session,
    document_storage: LocalDocumentStorage,
):
    config = make_settings(document_storage)

    no_files_body = build_multipart(fields=base_fields())
    with pytest.raises(ClaimSubmissionError) as no_files:
        await ingest_claim_submission(
            make_request(no_files_body),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert no_files.value.code is ClaimErrorCode.INVALID_REQUEST
    assert await upload_attempt_rows(db_session) == []
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    empty_file_body = build_multipart(
        fields=base_fields(),
        files=[("files", "empty.png", b"")],
    )
    with pytest.raises(ClaimSubmissionError) as empty_file:
        await ingest_claim_submission(
            make_request(empty_file_body),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert empty_file.value.code is ClaimErrorCode.INVALID_DOCUMENT
    assert all(row[0] == "ABANDONED" for row in await upload_attempt_rows(db_session))
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_malformed_truncated_and_wrong_content_type_requests_are_rejected(
    db_session,
    document_storage: LocalDocumentStorage,
):
    image = make_image()
    config = make_settings(document_storage)
    body = build_multipart(fields=base_fields(), files=[("files", "scan.png", image)])

    with pytest.raises(ClaimSubmissionError) as wrong_type:
        await ingest_claim_submission(
            make_request(body, content_type="application/json"),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert wrong_type.value.code is ClaimErrorCode.INVALID_REQUEST
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    with pytest.raises(ClaimSubmissionError) as missing_boundary:
        await ingest_claim_submission(
            make_request(body, content_type="multipart/form-data"),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert missing_boundary.value.code is ClaimErrorCode.INVALID_REQUEST
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    with pytest.raises(ClaimSubmissionError) as truncated:
        await ingest_claim_submission(
            make_request(body[:-10]),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert truncated.value.code is ClaimErrorCode.INVALID_REQUEST
    assert "ended before" in truncated.value.message.lower()
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    malformed_part = (
        f"--{BOUNDARY}\r\nContent-Disposition: form-data\r\n\r\n"
        f"value\r\n--{BOUNDARY}--\r\n"
    ).encode()
    with pytest.raises(ClaimSubmissionError) as malformed:
        await ingest_claim_submission(
            make_request(malformed_part),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert malformed.value.code is ClaimErrorCode.INVALID_REQUEST
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_invalid_staged_content_cleans_up_staged_files(
    db_session,
    document_storage: LocalDocumentStorage,
):
    corrupt_image = b"\x89PNG\r\n\x1a\ncorrupt"
    body = build_multipart(
        fields=base_fields(),
        files=[("files", "corrupt.png", corrupt_image)],
    )

    with pytest.raises(ClaimSubmissionError) as invalid:
        await ingest_claim_submission(
            make_request(body),
            db_session,
            storage=document_storage,
            config=make_settings(document_storage),
        )

    assert invalid.value.code is ClaimErrorCode.INVALID_DOCUMENT
    assert all(row[0] == "ABANDONED" for row in await upload_attempt_rows(db_session))
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_invalid_later_document_cleans_up_earlier_staged_document(
    db_session,
    document_storage: LocalDocumentStorage,
):
    corrupt_image = b"\x89PNG\r\n\x1a\ncorrupt"
    body = build_multipart(
        fields=base_fields(),
        files=[
            ("files", "valid.png", make_image()),
            ("files", "corrupt.png", corrupt_image),
        ],
    )

    with pytest.raises(ClaimSubmissionError) as invalid:
        await ingest_claim_submission(
            make_request(body),
            db_session,
            storage=document_storage,
            config=make_settings(document_storage),
        )

    assert invalid.value.code is ClaimErrorCode.INVALID_DOCUMENT
    rows = await upload_attempt_rows(db_session)
    assert len(rows) == 1
    assert rows[0][0] == "ABANDONED"
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_total_page_limit_is_enforced_across_documents(
    db_session,
    document_storage: LocalDocumentStorage,
):
    body = build_multipart(
        fields=base_fields(),
        files=[
            ("files", "two-pages.pdf", make_pdf(page_count=TWO_PAGES)),
            ("files", "one-page.png", make_image()),
        ],
    )
    config = make_settings(document_storage, max_document_total_pages=TWO_PAGES)

    with pytest.raises(ClaimSubmissionError) as too_many_pages:
        await ingest_claim_submission(
            make_request(body),
            db_session,
            storage=document_storage,
            config=config,
        )

    assert too_many_pages.value.code is ClaimErrorCode.TOO_MANY_PAGES
    rows = await upload_attempt_rows(db_session)
    assert len(rows) == 1
    assert rows[0][0] == "ABANDONED"
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_exact_upload_limits_are_accepted(
    db_session,
    document_storage: LocalDocumentStorage,
):
    image = make_image()
    fields = base_fields()
    files = [
        ("files", "one.png", image),
        ("files", "two.png", image),
    ]
    body = build_multipart(fields=fields, files=files)
    max_field_bytes = max(len(value) for _, value in fields)
    config = make_settings(
        document_storage,
        max_document_files=2,
        max_document_file_bytes=len(image),
        max_document_total_bytes=2 * len(image),
        max_document_total_pages=2,
        max_request_body_bytes=len(body),
        max_form_field_bytes=max_field_bytes,
    )

    staged = await ingest_claim_submission(
        make_request(
            body,
            headers=[(b"Content-Length", str(len(body)).encode())],
        ),
        db_session,
        storage=document_storage,
        config=config,
    )

    assert len(staged.upload.documents) == TWO_DOCUMENTS
    assert [document.upload_order for document in staged.upload.documents] == [1, 2]
    assert await count_claims(db_session) == 0


async def test_exceeding_file_count_per_file_total_and_field_limits_cleans_up(
    db_session,
    document_storage: LocalDocumentStorage,
):
    image = make_image()

    too_many_body = build_multipart(
        fields=base_fields(),
        files=[
            ("files", "one.png", image),
            ("files", "two.png", image),
        ],
    )
    too_many_config = make_settings(document_storage, max_document_files=1)
    with pytest.raises(ClaimSubmissionError) as too_many:
        await ingest_claim_submission(
            make_request(too_many_body, chunks=split_chunks(too_many_body, 32)),
            db_session,
            storage=document_storage,
            config=too_many_config,
        )
    assert too_many.value.code is ClaimErrorCode.TOO_MANY_DOCUMENTS
    assert all(row[0] == "ABANDONED" for row in await upload_attempt_rows(db_session))
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    per_file_body = build_multipart(
        fields=base_fields(),
        files=[("files", "large.png", image)],
    )
    per_file_config = make_settings(
        document_storage,
        max_document_file_bytes=len(image) - 1,
        max_document_total_bytes=10 * len(image),
    )
    with pytest.raises(ClaimSubmissionError) as per_file:
        await ingest_claim_submission(
            make_request(per_file_body, chunks=split_chunks(per_file_body)),
            db_session,
            storage=document_storage,
            config=per_file_config,
        )
    assert per_file.value.code is ClaimErrorCode.UPLOAD_TOO_LARGE
    assert "per-file" in per_file.value.message
    assert all(row[0] == "ABANDONED" for row in await upload_attempt_rows(db_session))
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    total_body = build_multipart(
        fields=base_fields(),
        files=[
            ("files", "one.png", image),
            ("files", "two.png", image),
        ],
    )
    total_config = make_settings(
        document_storage,
        max_document_file_bytes=len(image),
        max_document_total_bytes=(2 * len(image)) - 1,
    )
    with pytest.raises(ClaimSubmissionError) as total:
        await ingest_claim_submission(
            make_request(total_body, chunks=split_chunks(total_body)),
            db_session,
            storage=document_storage,
            config=total_config,
        )
    assert total.value.code is ClaimErrorCode.UPLOAD_TOO_LARGE
    assert "total" in total.value.message
    assert all(row[0] == "ABANDONED" for row in await upload_attempt_rows(db_session))
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    field_body = build_multipart(
        fields=base_fields(),
        files=[("files", "scan.png", image)],
    )
    field_config = make_settings(
        document_storage,
        max_form_field_bytes=len("EMP001") - 1,
    )
    with pytest.raises(ClaimSubmissionError) as field_limit:
        await ingest_claim_submission(
            make_request(field_body),
            db_session,
            storage=document_storage,
            config=field_config,
        )
    assert field_limit.value.code is ClaimErrorCode.INVALID_REQUEST
    assert "form field" in field_limit.value.message
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_request_body_limit_uses_content_length_and_streaming_cap(
    db_session,
    document_storage: LocalDocumentStorage,
):
    image = make_image()
    body = build_multipart(
        fields=base_fields(),
        files=[("files", "scan.png", image)],
    )
    request_body_limit = len(body) // 2
    assert len(image) < request_body_limit < len(body)
    config = make_settings(
        document_storage,
        max_document_file_bytes=len(image),
        max_document_total_bytes=len(image),
        max_request_body_bytes=request_body_limit,
    )

    delivered: list[int] = []
    with pytest.raises(ClaimSubmissionError) as declared_too_large:
        await ingest_claim_submission(
            make_request(
                body,
                headers=[(b"Content-Length", str(len(body)).encode())],
                delivered=delivered,
            ),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert declared_too_large.value.code is ClaimErrorCode.UPLOAD_TOO_LARGE
    assert "request-body" in declared_too_large.value.message
    assert delivered == []
    assert await upload_attempt_rows(db_session) == []
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    chunks = split_chunks(body, 32)
    delivered = []
    with pytest.raises(ClaimSubmissionError) as streamed_too_large:
        await ingest_claim_submission(
            make_request(body, chunks=chunks, delivered=delivered),
            db_session,
            storage=document_storage,
            config=config,
        )
    assert streamed_too_large.value.code is ClaimErrorCode.UPLOAD_TOO_LARGE
    assert "request-body" in streamed_too_large.value.message
    assert len(delivered) < len(chunks)
    assert all(row[0] == "ABANDONED" for row in await upload_attempt_rows(db_session))
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_client_disconnect_mid_upload_cleans_up(
    db_session,
    document_storage: LocalDocumentStorage,
):
    image = make_image()
    body = build_multipart(
        fields=base_fields(),
        files=[("files", "scan.png", image)],
    )
    chunks = split_chunks(body, 16)
    file_header_marker = body.index(b'filename="scan.png"')
    file_header_end = body.index(b"\r\n\r\n", file_header_marker) + 4
    served_chunk_count = 0
    cumulative_bytes = 0
    for chunk in chunks:
        cumulative_bytes += len(chunk)
        served_chunk_count += 1
        if cumulative_bytes > file_header_end + 8:
            break
    assert cumulative_bytes < len(body)

    delivered: list[int] = []
    request = make_request(
        b"",
        chunks=chunks[:served_chunk_count],
        disconnect=True,
        delivered=delivered,
    )
    with pytest.raises(ClaimSubmissionError) as interrupted:
        await ingest_claim_submission(
            request,
            db_session,
            storage=document_storage,
            config=make_settings(document_storage),
        )

    assert interrupted.value.code is ClaimErrorCode.INVALID_REQUEST
    assert "interrupted" in interrupted.value.message.lower()
    assert delivered
    rows = await upload_attempt_rows(db_session)
    assert rows
    assert all(row[0] == "ABANDONED" for row in rows)
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_streaming_storage_failure_cleans_up(
    db_session,
    document_storage: LocalDocumentStorage,
):
    image = make_image()
    body = build_multipart(
        fields=base_fields(),
        files=[
            ("files", "one.png", image),
            ("files", "two.png", image),
        ],
    )
    storage = FailingStreamingStorage(document_storage, fail_on_write=2)

    with pytest.raises(ClaimSubmissionError) as unavailable:
        await ingest_claim_submission(
            make_request(body, chunks=split_chunks(body, 32)),
            db_session,
            storage=storage,
            config=make_settings(document_storage),
        )

    assert unavailable.value.code is ClaimErrorCode.SUBMISSION_UNAVAILABLE
    assert storage.write_calls >= SECOND_WRITE_CALL
    assert all(row[0] == "ABANDONED" for row in await upload_attempt_rows(db_session))
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0


async def test_attempt_creation_and_promoting_commit_failures_clean_up(
    db_session,
    document_storage: LocalDocumentStorage,
    monkeypatch: pytest.MonkeyPatch,
):
    body = build_multipart(
        fields=base_fields(),
        files=[("files", "scan.png", make_image())],
    )

    async def failing_initial_commit() -> None:
        raise SQLAlchemyError(SIMULATED_DATABASE_FAILURE)

    monkeypatch.setattr(db_session, "commit", failing_initial_commit)
    with pytest.raises(ClaimSubmissionError) as initial_failure:
        await ingest_claim_submission(
            make_request(body),
            db_session,
            storage=document_storage,
            config=make_settings(document_storage),
        )
    assert initial_failure.value.code is ClaimErrorCode.SUBMISSION_UNAVAILABLE
    assert await upload_attempt_rows(db_session) == []
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0

    original_commit = db_session.commit
    commit_calls = 0

    async def failing_promoting_commit() -> None:
        nonlocal commit_calls
        commit_calls += 1
        if commit_calls == SECOND_COMMIT_CALL:
            raise SQLAlchemyError(SIMULATED_DATABASE_FAILURE)
        await original_commit()

    monkeypatch.setattr(db_session, "commit", failing_promoting_commit)
    with pytest.raises(ClaimSubmissionError) as promoting_failure:
        await ingest_claim_submission(
            make_request(body),
            db_session,
            storage=document_storage,
            config=make_settings(document_storage),
        )
    assert promoting_failure.value.code is ClaimErrorCode.SUBMISSION_UNAVAILABLE
    assert all(row[0] == "ABANDONED" for row in await upload_attempt_rows(db_session))
    assert not stored_files_exist(document_storage)
    assert await count_claims(db_session) == 0
