import pytest
from pydantic import ValidationError

from app.app_settings import Settings
from app.db.db_connection import DatabaseConfigurationError, build_database_url


def test_database_url_encodes_credentials_and_uses_configured_database():
    config = Settings(
        postgres_user="claim-user",
        postgres_password="p@ss:word/with?special#chars",
        postgres_db="plum_claims",
        postgres_host="127.0.0.1",
        postgres_port=5432,
        _env_file=None,  # type: ignore[call-arg]
    )

    url = build_database_url(config)

    assert url.drivername == "postgresql+asyncpg"
    assert url.username == "claim-user"
    assert url.password == "p@ss:word/with?special#chars"
    assert url.database == "plum_claims"


def test_database_url_accepts_an_explicit_database_name():
    config = Settings(
        postgres_user="claim-user",
        postgres_password="local-password",
        postgres_db="plum_claims",
        _env_file=None,  # type: ignore[call-arg]
    )

    url = build_database_url(config, database="plum_claims_test")

    assert url.database == "plum_claims_test"


def test_database_url_reports_missing_settings_without_echoing_values():
    config = Settings(
        postgres_user="claim-user",
        postgres_password=None,
        postgres_db=None,
        _env_file=None,  # type: ignore[call-arg]
    )

    with pytest.raises(DatabaseConfigurationError) as exc_info:
        build_database_url(config)

    message = str(exc_info.value)
    assert "POSTGRES_PASSWORD" in message
    assert "POSTGRES_DB" in message
    assert "claim-user" not in message


def test_settings_still_reject_invalid_upload_configuration():
    with pytest.raises(ValidationError):
        Settings(
            max_document_file_bytes=100,
            max_document_total_bytes=50,
            _env_file=None,  # type: ignore[call-arg]
        )
