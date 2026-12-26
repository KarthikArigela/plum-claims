import hashlib
import math
import warnings
from dataclasses import dataclass
from io import BytesIO

import pymupdf
from PIL import Image, UnidentifiedImageError

from app.claims.claim_contracts import ClaimErrorCode, ClaimSubmissionError

PDF_MAGIC = b"%PDF-"
JPEG_MAGIC = b"\xff\xd8\xff"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
RIFF_MAGIC = b"RIFF"
WEBP_MAGIC = b"WEBP"
WEBP_MAGIC_OFFSET = 8
WEBP_HEADER_SIZE = 12
MAX_PDF_PAGE_EDGE_POINTS = 14_400.0
PDF_VALIDATION_RENDER_SCALE = 0.1


@dataclass(frozen=True)
class ValidatedDocumentMetadata:
    media_type: str
    size_bytes: int
    sha256: str
    page_count: int


def validate_document(content: bytes, *, max_pages: int) -> ValidatedDocumentMetadata:
    if not content:
        message = "The uploaded file is empty. Upload a readable PDF or image."
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_DOCUMENT, message)

    if content.startswith(PDF_MAGIC):
        media_type = "application/pdf"
        page_count = _validate_pdf(content, max_pages=max_pages)
    elif content.startswith(JPEG_MAGIC):
        _validate_image(content, expected_format="JPEG")
        media_type = "image/jpeg"
        page_count = 1
    elif content.startswith(PNG_MAGIC):
        _validate_image(content, expected_format="PNG")
        media_type = "image/png"
        page_count = 1
    elif (
        len(content) >= WEBP_HEADER_SIZE
        and content.startswith(RIFF_MAGIC)
        and content[WEBP_MAGIC_OFFSET:WEBP_HEADER_SIZE] == WEBP_MAGIC
    ):
        _validate_image(content, expected_format="WEBP")
        media_type = "image/webp"
        page_count = 1
    else:
        message = "Only PDF, JPEG, PNG, and WEBP documents are supported."
        raise ClaimSubmissionError(ClaimErrorCode.UNSUPPORTED_DOCUMENT_TYPE, message)

    if page_count > max_pages:
        message = (
            f"Uploaded document has {page_count} page(s), but only {max_pages} page(s) "
            "remain within the submission page limit."
        )
        raise ClaimSubmissionError(ClaimErrorCode.TOO_MANY_PAGES, message)

    return ValidatedDocumentMetadata(
        media_type=media_type,
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        page_count=page_count,
    )


def _validate_image(content: bytes, *, expected_format: str) -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(content), formats=(expected_format,)) as image:
                _check_supported_image(image, expected_format=expected_format)
                _require_safe_image_dimensions(image)
                image.verify()

            with Image.open(BytesIO(content), formats=(expected_format,)) as image:
                _require_safe_image_dimensions(image)
                image.load()
    except ClaimSubmissionError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, MemoryError) as exc:
        message = (
            "The uploaded image is too large or unsafe to decode. "
            "Upload a smaller, normally sized image."
        )
        raise ClaimSubmissionError(ClaimErrorCode.UNSAFE_DOCUMENT, message) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, EOFError) as exc:
        message = "The uploaded image is corrupt or unreadable. Upload a valid replacement."
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_DOCUMENT, message) from exc


def _check_supported_image(image: Image.Image, *, expected_format: str) -> None:
    if image.format != expected_format:
        message = "The uploaded image content does not match a supported image type."
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_DOCUMENT, message)
    if getattr(image, "n_frames", 1) != 1:
        message = (
            "Animated or multi-frame images are not supported. "
            "Upload a single-page PDF, JPEG, PNG, or WEBP."
        )
        raise ClaimSubmissionError(ClaimErrorCode.UNSUPPORTED_DOCUMENT_TYPE, message)


def _require_safe_image_dimensions(image: Image.Image) -> None:
    width, height = image.size
    max_pixels = Image.MAX_IMAGE_PIXELS
    if (
        width <= 0
        or height <= 0
        or (max_pixels is not None and width * height > max_pixels)
    ):
        message = (
            "The uploaded image dimensions are unsafe to process. "
            "Upload a smaller, normally sized image."
        )
        raise ClaimSubmissionError(ClaimErrorCode.UNSAFE_DOCUMENT, message)


def _validate_pdf(content: bytes, *, max_pages: int) -> int:
    document: pymupdf.Document | None = None
    page_count = 0
    try:
        document = pymupdf.open(stream=content, filetype="pdf")
        page_count = _inspect_pdf_document(document, max_pages=max_pages)
    except ClaimSubmissionError:
        raise
    except MemoryError as exc:
        message = "The uploaded PDF is too large or unsafe to process."
        raise ClaimSubmissionError(ClaimErrorCode.UNSAFE_DOCUMENT, message) from exc
    except Exception as exc:
        message = "The uploaded PDF is corrupt or unreadable. Upload a valid replacement."
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_DOCUMENT, message) from exc
    finally:
        if document is not None:
            document.close()
    return page_count


def _inspect_pdf_document(document: pymupdf.Document, *, max_pages: int) -> int:
    metadata = document.metadata or {}
    if document.needs_pass or document.is_encrypted or metadata.get("encryption"):
        message = (
            "The uploaded PDF is password-protected or encrypted. "
            "Upload an unlocked PDF."
        )
        raise ClaimSubmissionError(ClaimErrorCode.ENCRYPTED_DOCUMENT, message)

    page_count = int(document.page_count)
    if page_count <= 0:
        message = "The uploaded PDF has no pages. Upload a readable PDF."
        raise ClaimSubmissionError(ClaimErrorCode.INVALID_DOCUMENT, message)
    if page_count > max_pages:
        message = (
            f"Uploaded PDF has {page_count} pages, but only {max_pages} page(s) "
            "remain within the submission page limit."
        )
        raise ClaimSubmissionError(ClaimErrorCode.TOO_MANY_PAGES, message)

    for page_number in range(page_count):
        page = document.load_page(page_number)
        rectangle = page.rect
        width, height = rectangle.width, rectangle.height
        if (
            not math.isfinite(width)
            or not math.isfinite(height)
            or width <= 0
            or height <= 0
            or width > MAX_PDF_PAGE_EDGE_POINTS
            or height > MAX_PDF_PAGE_EDGE_POINTS
        ):
            message = "The PDF contains an unsafe or invalid page size."
            raise ClaimSubmissionError(ClaimErrorCode.UNSAFE_DOCUMENT, message)

        page.get_pixmap(
            matrix=pymupdf.Matrix(
                PDF_VALIDATION_RENDER_SCALE,
                PDF_VALIDATION_RENDER_SCALE,
            ),
            alpha=False,
        )
    return page_count
