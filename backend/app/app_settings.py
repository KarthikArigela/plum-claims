import ipaddress
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

class Settings(BaseSettings):
    frontend_origin: str = "http://localhost:3000"
    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5432
    postgres_user: str | None = None
    postgres_password: str | None = None
    postgres_db: str | None = None

    document_storage_root: Path = REPOSITORY_ROOT / "storage" / "claim-documents"
    max_document_files: int = Field(default=10, gt=0)
    max_document_file_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    max_document_total_bytes: int = Field(default=50 * 1024 * 1024, gt=0)
    max_document_total_pages: int = Field(default=50, gt=0)
    max_request_body_bytes: int = Field(default=52 * 1024 * 1024, gt=0)
    max_form_field_bytes: int = Field(default=4096, gt=0)
    rate_limit_ip_per_minute: int = Field(default=5, gt=0)
    rate_limit_employee_per_minute: int = Field(default=3, gt=0)
    trusted_proxy_addresses: Annotated[tuple[str, ...], NoDecode] = ()

    model_config = SettingsConfigDict(
        env_file=REPOSITORY_ROOT / ".env",
        extra="ignore",
    )

    @field_validator("document_storage_root")
    @classmethod
    def resolve_storage_root(cls, value: Path) -> Path:
        if value.is_absolute():
            return value
        return (REPOSITORY_ROOT / value).resolve()

    @field_validator("trusted_proxy_addresses", mode="before")
    @classmethod
    def parse_trusted_proxy_addresses(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            entries = tuple(part.strip() for part in value.split(",") if part.strip())
        elif isinstance(value, (tuple, list, set, frozenset)):
            entries = tuple(str(part).strip() for part in value if str(part).strip())
        else:
            entries = (str(value).strip(),)
        for entry in entries:
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError as exc:
                message = (
                    "trusted_proxy_addresses must contain IP addresses or CIDR ranges"
                )
                raise ValueError(message) from exc
        return entries

    @model_validator(mode="after")
    def validate_upload_totals(self) -> Settings:
        if self.max_document_file_bytes > self.max_document_total_bytes:
            message = "max_document_file_bytes must not exceed max_document_total_bytes"
            raise ValueError(message)
        if self.max_document_total_bytes > self.max_request_body_bytes:
            message = "max_document_total_bytes must not exceed max_request_body_bytes"
            raise ValueError(message)
        return self

settings =  Settings()
