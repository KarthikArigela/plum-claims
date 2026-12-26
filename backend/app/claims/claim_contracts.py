from datetime import date
from decimal import Decimal
from enum import StrEnum
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from app.policy.policy_resolution import ResolutionErrorCode

IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"

CoveredPersonId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=64,
    ),
]

IdempotencyKey = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9._:-]+$",
        ),
]

ClaimedAmount = Annotated[
    Decimal,
    Field(
        gt=0,
        max_digits=12,
        decimal_places=2,
        ),
]

class ClaimCategory(StrEnum):
    ALTERNATIVE_MEDICINE = "ALTERNATIVE_MEDICINE"
    CONSULTATION = "CONSULTATION"
    DENTAL = "DENTAL"
    DIAGNOSTIC = "DIAGNOSTIC"
    PHARMACY = "PHARMACY"
    VISION = "VISION"


class CurrencyCode(StrEnum):
    INR = "INR"


class ClaimStatus(StrEnum):
    VALIDATING_DOCUMENTS = "VALIDATING_DOCUMENTS"


class ClaimSubmission(BaseModel):
    employee_id: CoveredPersonId
    patient_id: CoveredPersonId | None = None
    category: ClaimCategory
    treatment_date: date
    claimed_amount: ClaimedAmount
    currency: CurrencyCode = CurrencyCode.INR
    idempotency_key: IdempotencyKey

    model_config = ConfigDict(extra="forbid")

    @field_validator("patient_id", mode="before")
    @classmethod
    def omit_blank_patient(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value


class ClaimSubmissionResponse(BaseModel):
    claim_id: UUID
    status: ClaimStatus = ClaimStatus.VALIDATING_DOCUMENTS


class ClaimErrorCode(StrEnum):
    INVALID_REQUEST = "INVALID_REQUEST"
    INVALID_CLAIM = "INVALID_CLAIM"
    INVALID_IDEMPOTENCY_KEY = "INVALID_IDEMPOTENCY_KEY"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    RATE_LIMIT_EXCEEDED = "RATE_LIMIT_EXCEEDED"
    UPLOAD_TOO_LARGE = "UPLOAD_TOO_LARGE"
    TOO_MANY_DOCUMENTS = "TOO_MANY_DOCUMENTS"
    TOO_MANY_PAGES = "TOO_MANY_PAGES"
    UNSUPPORTED_DOCUMENT_TYPE = "UNSUPPORTED_DOCUMENT_TYPE"
    INVALID_DOCUMENT = "INVALID_DOCUMENT"
    ENCRYPTED_DOCUMENT = "ENCRYPTED_DOCUMENT"
    UNSAFE_DOCUMENT = "UNSAFE_DOCUMENT"
    SUBMISSION_UNAVAILABLE = "SUBMISSION_UNAVAILABLE"


ErrorCode = ClaimErrorCode | ResolutionErrorCode

ERROR_HTTP_STATUS: dict[ErrorCode, HTTPStatus] = {
    ClaimErrorCode.INVALID_REQUEST: HTTPStatus.BAD_REQUEST,
    ClaimErrorCode.INVALID_CLAIM: HTTPStatus.UNPROCESSABLE_ENTITY,
    ClaimErrorCode.INVALID_IDEMPOTENCY_KEY: HTTPStatus.BAD_REQUEST,
    ClaimErrorCode.IDEMPOTENCY_CONFLICT: HTTPStatus.CONFLICT,
    ClaimErrorCode.RATE_LIMIT_EXCEEDED: HTTPStatus.TOO_MANY_REQUESTS,
    ClaimErrorCode.UPLOAD_TOO_LARGE: HTTPStatus.CONTENT_TOO_LARGE,
    ClaimErrorCode.TOO_MANY_DOCUMENTS: HTTPStatus.UNPROCESSABLE_ENTITY,
    ClaimErrorCode.TOO_MANY_PAGES: HTTPStatus.UNPROCESSABLE_ENTITY,
    ClaimErrorCode.UNSUPPORTED_DOCUMENT_TYPE: HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
    ClaimErrorCode.INVALID_DOCUMENT: HTTPStatus.UNPROCESSABLE_ENTITY,
    ClaimErrorCode.ENCRYPTED_DOCUMENT: HTTPStatus.UNPROCESSABLE_ENTITY,
    ClaimErrorCode.UNSAFE_DOCUMENT: HTTPStatus.UNPROCESSABLE_ENTITY,
    ClaimErrorCode.SUBMISSION_UNAVAILABLE: HTTPStatus.SERVICE_UNAVAILABLE,
    ResolutionErrorCode.EMPLOYEE_NOT_FOUND: HTTPStatus.NOT_FOUND,
    ResolutionErrorCode.COMPANY_INACTIVE: HTTPStatus.UNPROCESSABLE_ENTITY,
    ResolutionErrorCode.EMPLOYEE_NOT_ENROLLED: HTTPStatus.UNPROCESSABLE_ENTITY,
    ResolutionErrorCode.TREATMENT_DATE_OUTSIDE_COVERAGE: HTTPStatus.UNPROCESSABLE_ENTITY,
    ResolutionErrorCode.PATIENT_NOT_ELIGIBLE: HTTPStatus.UNPROCESSABLE_ENTITY,
}


class ErrorResponse(BaseModel):
    code: ErrorCode
    message: str = Field(min_length=1)


class ClaimSubmissionError(Exception):
    def __init__(
        self,
        code: ClaimErrorCode,
        message: str,
        *,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after_seconds = retry_after_seconds

    @property
    def headers(self) -> dict[str, str]:
        if self.retry_after_seconds is None:
            return {}
        return {"Retry-After": str(self.retry_after_seconds)}

    def to_response(self) -> ErrorResponse:
        return ErrorResponse(code=self.code, message=self.message)


def http_status_for(code: ErrorCode) -> HTTPStatus:
    return ERROR_HTTP_STATUS[code]
