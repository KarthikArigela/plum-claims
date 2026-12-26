from pathlib import Path

import pytest
from pydantic import ValidationError

from app.app_settings import REPOSITORY_ROOT, Settings

SETTING_ENV_NAMES = (
    "DOCUMENT_STORAGE_ROOT",
    "MAX_DOCUMENT_FILES",
    "MAX_DOCUMENT_FILE_BYTES",
    "MAX_DOCUMENT_TOTAL_BYTES",
    "MAX_DOCUMENT_TOTAL_PAGES",
    "MAX_REQUEST_BODY_BYTES",
    "MAX_FORM_FIELD_BYTES",
    "RATE_LIMIT_IP_PER_MINUTE",
    "RATE_LIMIT_EMPLOYEE_PER_MINUTE",
    "TRUSTED_PROXY_ADDRESSES",
)


def make_settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for name in SETTING_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings(_env_file=None)  # type: ignore[call-arg]


DEFAULT_LIMITS = {
    "max_document_files": 10,
    "max_document_file_bytes": 20 * 1024 * 1024,
    "max_document_total_bytes": 50 * 1024 * 1024,
    "max_document_total_pages": 50,
    "max_request_body_bytes": 52 * 1024 * 1024,
    "max_form_field_bytes": 4096,
    "rate_limit_ip_per_minute": 5,
    "rate_limit_employee_per_minute": 3,
}

OVERRIDDEN_LIMITS = {
    "max_document_files": 4,
    "max_document_file_bytes": 2000,
    "max_document_total_bytes": 8000,
    "max_document_total_pages": 12,
    "max_request_body_bytes": 12000,
    "max_form_field_bytes": 512,
    "rate_limit_ip_per_minute": 7,
    "rate_limit_employee_per_minute": 2,
}


def test_submission_defaults_match_ticket_limits(monkeypatch: pytest.MonkeyPatch):
    settings = make_settings(monkeypatch)

    for field, expected in DEFAULT_LIMITS.items():
        assert getattr(settings, field) == expected
    assert settings.trusted_proxy_addresses == ()
    expected_root = REPOSITORY_ROOT / "storage" / "claim-documents"
    assert settings.document_storage_root == expected_root


def test_submission_limits_can_be_overridden_by_environment(monkeypatch: pytest.MonkeyPatch):
    settings = make_settings(
        monkeypatch,
        MAX_DOCUMENT_FILES="4",
        MAX_DOCUMENT_FILE_BYTES="2000",
        MAX_DOCUMENT_TOTAL_BYTES="8000",
        MAX_DOCUMENT_TOTAL_PAGES="12",
        MAX_REQUEST_BODY_BYTES="12000",
        MAX_FORM_FIELD_BYTES="512",
        RATE_LIMIT_IP_PER_MINUTE="7",
        RATE_LIMIT_EMPLOYEE_PER_MINUTE="2",
    )

    for field, expected in OVERRIDDEN_LIMITS.items():
        assert getattr(settings, field) == expected


def test_trusted_proxy_addresses_are_parsed_and_validated(monkeypatch: pytest.MonkeyPatch):
    settings = make_settings(
        monkeypatch,
        TRUSTED_PROXY_ADDRESSES="127.0.0.1, 10.0.0.0/8",
    )

    assert settings.trusted_proxy_addresses == ("127.0.0.1", "10.0.0.0/8")


def test_invalid_trusted_proxy_addresses_are_rejected(monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(ValidationError, match="trusted_proxy_addresses"):
        make_settings(monkeypatch, TRUSTED_PROXY_ADDRESSES="not-an-ip")


def test_relative_storage_root_is_resolved_from_repository_root(monkeypatch: pytest.MonkeyPatch):
    settings = make_settings(monkeypatch, DOCUMENT_STORAGE_ROOT="local-test/claims")

    assert settings.document_storage_root == (REPOSITORY_ROOT / "local-test/claims").resolve()


def test_absolute_storage_root_is_preserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = make_settings(monkeypatch, DOCUMENT_STORAGE_ROOT=str(tmp_path / "claims"))

    assert settings.document_storage_root == tmp_path / "claims"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAX_DOCUMENT_FILES", "0"),
        ("MAX_DOCUMENT_FILE_BYTES", "-1"),
        ("MAX_DOCUMENT_TOTAL_BYTES", "0"),
        ("MAX_DOCUMENT_TOTAL_PAGES", "0"),
        ("MAX_REQUEST_BODY_BYTES", "0"),
        ("MAX_FORM_FIELD_BYTES", "-1"),
        ("RATE_LIMIT_IP_PER_MINUTE", "0"),
        ("RATE_LIMIT_EMPLOYEE_PER_MINUTE", "-2"),
    ],
)
def test_positive_submission_limits_are_required(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
):
    with pytest.raises(ValidationError):
        make_settings(monkeypatch, **{name: value})


def test_single_file_limit_cannot_exceed_total_limit(monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(ValidationError, match="max_document_file_bytes"):
        make_settings(
            monkeypatch,
            MAX_DOCUMENT_FILE_BYTES="2000",
            MAX_DOCUMENT_TOTAL_BYTES="1000",
        )


def test_total_upload_limit_cannot_exceed_request_body_limit(
    monkeypatch: pytest.MonkeyPatch,
):
    with pytest.raises(ValidationError, match="max_request_body_bytes"):
        make_settings(
            monkeypatch,
            MAX_DOCUMENT_FILE_BYTES="1000",
            MAX_DOCUMENT_TOTAL_BYTES="8000",
            MAX_REQUEST_BODY_BYTES="4000",
        )
