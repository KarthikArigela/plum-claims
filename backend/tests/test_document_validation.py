import hashlib
from io import BytesIO

import pymupdf
import pytest
from PIL import Image

from app.claims.claim_contracts import ClaimErrorCode, ClaimSubmissionError
from app.claims.document_validation import validate_document

DEFAULT_MAX_PAGES = 50
IMAGE_SIZE = (40, 40)
IMAGE_PIXEL_LIMIT = 100
THREE_PAGES = 3


def make_image(image_format: str) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", IMAGE_SIZE, "white").save(buffer, format=image_format)
    return buffer.getvalue()


def make_animated_webp() -> bytes:
    frames = [
        Image.new("RGB", (10, 10), "red"),
        Image.new("RGB", (10, 10), "blue"),
    ]
    buffer = BytesIO()
    frames[0].save(
        buffer,
        format="WEBP",
        save_all=True,
        append_images=frames[1:],
    )
    return buffer.getvalue()


def make_pdf(page_count: int = 1, *, encrypted: bool = False) -> bytes:
    document = pymupdf.open()
    for page_number in range(page_count):
        page = document.new_page()
        page.insert_text((72, 72), f"Synthetic page {page_number + 1}")
    if encrypted:
        content = document.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw="secret",
            owner_pw="owner-secret",
        )
    else:
        content = document.tobytes()
    document.close()
    return bytes(content)


@pytest.mark.parametrize(
    ("image_format", "expected_media_type"),
    [
        ("JPEG", "image/jpeg"),
        ("PNG", "image/png"),
        ("WEBP", "image/webp"),
    ],
)
def test_valid_images_are_detected_from_content(
    image_format: str,
    expected_media_type: str,
):
    content = make_image(image_format)

    metadata = validate_document(content, max_pages=DEFAULT_MAX_PAGES)

    assert metadata.media_type == expected_media_type
    assert metadata.size_bytes == len(content)
    assert metadata.sha256 == hashlib.sha256(content).hexdigest()
    assert metadata.page_count == 1


def test_valid_pdf_reports_page_count_and_hash():
    content = make_pdf(page_count=THREE_PAGES)

    metadata = validate_document(content, max_pages=DEFAULT_MAX_PAGES)

    assert metadata.media_type == "application/pdf"
    assert metadata.page_count == THREE_PAGES
    assert metadata.sha256 == hashlib.sha256(content).hexdigest()


@pytest.mark.parametrize(
    "content",
    [
        b"GIF89a" + b"\x00" * 20,
        b"plain text pretending to be a document",
    ],
)
def test_unsupported_content_is_rejected(content: bytes):
    with pytest.raises(ClaimSubmissionError) as exc_info:
        validate_document(content, max_pages=DEFAULT_MAX_PAGES)

    assert exc_info.value.code is ClaimErrorCode.UNSUPPORTED_DOCUMENT_TYPE


def test_empty_document_is_rejected():
    with pytest.raises(ClaimSubmissionError) as exc_info:
        validate_document(b"", max_pages=DEFAULT_MAX_PAGES)

    assert exc_info.value.code is ClaimErrorCode.INVALID_DOCUMENT


@pytest.mark.parametrize(
    "content",
    [
        b"%PDF-1.7\nnot a valid pdf",
        b"\x89PNG\r\n\x1a\nnot a valid png",
        b"\xff\xd8\xffnot a valid jpeg",
    ],
)
def test_corrupt_documents_are_rejected_as_invalid(content: bytes):
    with pytest.raises(ClaimSubmissionError) as exc_info:
        validate_document(content, max_pages=DEFAULT_MAX_PAGES)

    assert exc_info.value.code is ClaimErrorCode.INVALID_DOCUMENT


def test_encrypted_pdf_is_rejected():
    with pytest.raises(ClaimSubmissionError) as exc_info:
        validate_document(make_pdf(encrypted=True), max_pages=DEFAULT_MAX_PAGES)

    assert exc_info.value.code is ClaimErrorCode.ENCRYPTED_DOCUMENT


def test_oversized_image_dimensions_are_rejected_as_unsafe(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", IMAGE_PIXEL_LIMIT)

    with pytest.raises(ClaimSubmissionError) as exc_info:
        validate_document(make_image("PNG"), max_pages=DEFAULT_MAX_PAGES)

    assert exc_info.value.code is ClaimErrorCode.UNSAFE_DOCUMENT


def test_animated_webp_is_rejected():
    with pytest.raises(ClaimSubmissionError) as exc_info:
        validate_document(make_animated_webp(), max_pages=DEFAULT_MAX_PAGES)

    assert exc_info.value.code is ClaimErrorCode.UNSUPPORTED_DOCUMENT_TYPE


def test_pdf_page_limit_is_enforced_during_validation():
    with pytest.raises(ClaimSubmissionError) as exc_info:
        validate_document(make_pdf(page_count=THREE_PAGES), max_pages=2)

    assert exc_info.value.code is ClaimErrorCode.TOO_MANY_PAGES


def test_image_page_limit_is_enforced_during_validation():
    with pytest.raises(ClaimSubmissionError) as exc_info:
        validate_document(make_image("PNG"), max_pages=0)

    assert exc_info.value.code is ClaimErrorCode.TOO_MANY_PAGES
