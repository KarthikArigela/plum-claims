from decimal import Decimal
from http import HTTPStatus
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.claims.claim_contracts import (
    ERROR_HTTP_STATUS,
    ClaimCategory,
    ClaimErrorCode,
    ClaimStatus,
    ClaimSubmission,
    ClaimSubmissionError,
    ClaimSubmissionResponse,
    CurrencyCode,
    ErrorCode,
    ErrorResponse,
    http_status_for,
)
from app.policy.policy_resolution import ResolutionErrorCode


def valid_submission_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "employee_id": "EMP001",
        "patient_id": "DEP001",
        "category": "CONSULTATION",
        "treatment_date": "2024-11-01",
        "claimed_amount": "1250.50",
        "currency": "INR",
        "idempotency_key": "submission-001",
    }
    payload.update(overrides)
    return payload


def test_submission_accepts_valid_multipart_strings():
    submission = ClaimSubmission.model_validate(valid_submission_payload())

    assert submission.category is ClaimCategory.CONSULTATION
    assert submission.currency is CurrencyCode.INR
    assert submission.claimed_amount == Decimal("1250.50")
    assert submission.patient_id == "DEP001"


def test_submission_defaults_currency_and_omits_blank_patient():
    payload = valid_submission_payload(patient_id="   ")
    del payload["currency"]

    submission = ClaimSubmission.model_validate(payload)

    assert submission.currency is CurrencyCode.INR
    assert submission.patient_id is None


def test_submission_normalizes_surrounding_identifier_and_key_whitespace():
    submission = ClaimSubmission.model_validate(
        valid_submission_payload(
            employee_id="  EMP001  ",
            idempotency_key="  submission-001  ",
        )
    )

    assert submission.employee_id == "EMP001"
    assert submission.idempotency_key == "submission-001"


@pytest.mark.parametrize(
    "overrides",
    [
        {"employee_id": "   "},
        {"employee_id": "E" * 65},
        {"category": "MATERNITY"},
        {"treatment_date": "2024-02-30"},
        {"claimed_amount": "0"},
        {"claimed_amount": "-10"},
        {"claimed_amount": "10.001"},
        {"claimed_amount": "10000000000.00"},
        {"currency": "USD"},
        {"patient_id": "P" * 65},
        {"idempotency_key": "   "},
        {"idempotency_key": "invalid key with spaces"},
        {"idempotency_key": "k" * 256},
        {"unexpected_field": "value"},
    ],
)
def test_submission_rejects_invalid_fields(overrides: dict[str, object]):
    with pytest.raises(ValidationError):
        ClaimSubmission.model_validate(valid_submission_payload(**overrides))


def test_submission_response_serializes_claim_id_and_initial_status():
    claim_id = UUID("12345678-1234-5678-1234-567812345678")
    response = ClaimSubmissionResponse(claim_id=claim_id)

    assert response.model_dump(mode="json") == {
        "claim_id": "12345678-1234-5678-1234-567812345678",
        "status": "VALIDATING_DOCUMENTS",
    }
    assert response.status is ClaimStatus.VALIDATING_DOCUMENTS


def test_every_error_code_has_an_http_status():
    all_codes = {
        *(code.value for code in ClaimErrorCode),
        *(code.value for code in ResolutionErrorCode),
    }

    assert set(ERROR_HTTP_STATUS) == all_codes
    assert all(isinstance(http_status_for(code), HTTPStatus) for code in ERROR_HTTP_STATUS)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (ClaimErrorCode.IDEMPOTENCY_CONFLICT, HTTPStatus.CONFLICT),
        (ClaimErrorCode.RATE_LIMIT_EXCEEDED, HTTPStatus.TOO_MANY_REQUESTS),
        (ClaimErrorCode.UPLOAD_TOO_LARGE, HTTPStatus.CONTENT_TOO_LARGE),
        (ClaimErrorCode.UNSUPPORTED_DOCUMENT_TYPE, HTTPStatus.UNSUPPORTED_MEDIA_TYPE),
        (ClaimErrorCode.SUBMISSION_UNAVAILABLE, HTTPStatus.SERVICE_UNAVAILABLE),
        (ResolutionErrorCode.EMPLOYEE_NOT_FOUND, HTTPStatus.NOT_FOUND),
        (ResolutionErrorCode.PATIENT_NOT_ELIGIBLE, HTTPStatus.UNPROCESSABLE_ENTITY),
    ],
)
def test_http_status_for_key_contract_errors(code: ErrorCode, expected: HTTPStatus):
    assert http_status_for(code) is expected


def test_error_response_accepts_claim_and_policy_resolution_codes():
    claim_error = ErrorResponse(
        code=ClaimErrorCode.INVALID_DOCUMENT,
        message="The uploaded PDF is corrupt. Upload a readable replacement.",
    )
    resolution_error = ErrorResponse(
        code=ResolutionErrorCode.EMPLOYEE_NOT_FOUND,
        message="Unknown employee: EMP999",
    )

    assert claim_error.model_dump(mode="json")["code"] == "INVALID_DOCUMENT"
    assert resolution_error.model_dump(mode="json")["code"] == "EMPLOYEE_NOT_FOUND"


def test_error_response_requires_a_message():
    with pytest.raises(ValidationError):
        ErrorResponse(code=ClaimErrorCode.INVALID_REQUEST, message="")


def test_rate_limit_error_exposes_retry_after_header():
    error = ClaimSubmissionError(
        ClaimErrorCode.RATE_LIMIT_EXCEEDED,
        "Too many claim submission attempts.",
        retry_after_seconds=17,
    )

    assert http_status_for(error.code) is HTTPStatus.TOO_MANY_REQUESTS
    assert error.to_response().code is ClaimErrorCode.RATE_LIMIT_EXCEEDED
    assert error.headers == {"Retry-After": "17"}


def test_submission_error_without_retry_after_has_no_extra_headers():
    error = ClaimSubmissionError(ClaimErrorCode.INVALID_REQUEST, "Invalid request.")

    assert error.headers == {}
