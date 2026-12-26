from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKeyConstraint,
    Identity,
    Index,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlmodel import Field, SQLModel


def utc_now() -> datetime:
    return datetime.now(UTC)


CLAIM_CATEGORIES_SQL = (
    "'ALTERNATIVE_MEDICINE', 'CONSULTATION', 'DENTAL', "
    "'DIAGNOSTIC', 'PHARMACY', 'VISION'"
)


class Claim(SQLModel, table=True):
    __tablename__ = "claims"
    __table_args__ = (
        CheckConstraint(
            "char_length(btrim(employee_id)) > 0",
            name="ck_claims_employee_id_not_blank",
        ),
        CheckConstraint(
            "char_length(btrim(patient_id)) > 0",
            name="ck_claims_patient_id_not_blank",
        ),
        CheckConstraint(
            f"category IN ({CLAIM_CATEGORIES_SQL})",
            name="ck_claims_category",
        ),
        CheckConstraint(
            "claimed_amount_minor > 0 AND claimed_amount_minor <= 999999999999",
            name="ck_claims_claimed_amount_minor",
        ),
        CheckConstraint("currency IN ('INR')", name="ck_claims_currency"),
        CheckConstraint(
            "status IN ('VALIDATING_DOCUMENTS')",
            name="ck_claims_status",
        ),
        CheckConstraint(
            "char_length(btrim(policy_id)) > 0",
            name="ck_claims_policy_id_not_blank",
        ),
        CheckConstraint(
            "char_length(btrim(policy_version)) > 0",
            name="ck_claims_policy_version_not_blank",
        ),
        CheckConstraint(
            "policy_content_hash ~ '^[0-9a-f]{64}$'",
            name="ck_claims_policy_content_hash",
        ),
        CheckConstraint(
            "char_length(btrim(idempotency_key)) > 0",
            name="ck_claims_idempotency_key_not_blank",
        ),
        CheckConstraint(
            "request_digest ~ '^[0-9a-f]{64}$'",
            name="ck_claims_request_digest",
        ),
        UniqueConstraint("idempotency_key", name="uq_claims_idempotency_key"),
    )

    id: UUID = Field(
        default_factory=uuid4,
        primary_key=True,
        sa_type=PGUUID(as_uuid=True),
    )
    employee_id: str = Field(max_length=64, nullable=False)
    patient_id: str = Field(max_length=64, nullable=False)
    category: str = Field(max_length=32, nullable=False)
    treatment_date: date = Field(nullable=False)
    claimed_amount_minor: int = Field(sa_type=BigInteger, nullable=False)
    currency: str = Field(max_length=3, nullable=False)
    status: str = Field(max_length=32, nullable=False)
    policy_id: str = Field(max_length=128, nullable=False)
    policy_version: str = Field(max_length=64, nullable=False)
    policy_content_hash: str = Field(max_length=64, nullable=False)
    idempotency_key: str = Field(max_length=255, nullable=False)
    request_digest: str = Field(max_length=64, nullable=False)
    created_at: datetime = Field(
        default_factory=utc_now,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={"server_default": func.now()},
    )
    updated_at: datetime = Field(
        default_factory=utc_now,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={"server_default": func.now()},
    )


class UploadAttempt(SQLModel, table=True):
    __tablename__ = "upload_attempts"
    __table_args__ = (
        CheckConstraint(
            "state IN ('ACTIVE', 'PROMOTING', 'COMMITTED', 'ABANDONED')",
            name="ck_upload_attempts_state",
        ),
        CheckConstraint(
            "char_length(btrim(storage_prefix)) > 0",
            name="ck_upload_attempts_storage_prefix_not_blank",
        ),
        CheckConstraint(
            "lease_expires_at > created_at",
            name="ck_upload_attempts_lease_after_created",
        ),
        CheckConstraint(
            "(state = 'COMMITTED' AND claim_id IS NOT NULL) OR "
            "(state <> 'COMMITTED' AND claim_id IS NULL)",
            name="ck_upload_attempts_claim_state_consistency",
        ),
        ForeignKeyConstraint(
            ["claim_id"],
            ["claims.id"],
            name="fk_upload_attempts_claim_id_claims",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("claim_id", name="uq_upload_attempts_claim_id"),
        UniqueConstraint("storage_prefix", name="uq_upload_attempts_storage_prefix"),
        Index("ix_upload_attempts_state_lease", "state", "lease_expires_at"),
    )

    id: UUID = Field(
        default_factory=uuid4,
        primary_key=True,
        sa_type=PGUUID(as_uuid=True),
    )
    state: str = Field(
        default="ACTIVE",
        max_length=16,
        nullable=False,
        sa_column_kwargs={"server_default": text("'ACTIVE'")},
    )
    claim_id: UUID | None = Field(
        default=None,
        sa_type=PGUUID(as_uuid=True),
        nullable=True,
    )
    storage_prefix: str = Field(max_length=512, nullable=False)
    lease_expires_at: datetime = Field(
        sa_type=DateTime(timezone=True),
        nullable=False,
    )
    created_at: datetime = Field(
        default_factory=utc_now,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={"server_default": func.now()},
    )
    updated_at: datetime = Field(
        default_factory=utc_now,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={"server_default": func.now()},
    )


class Document(SQLModel, table=True):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(
            "char_length(btrim(storage_key)) > 0",
            name="ck_documents_storage_key_not_blank",
        ),
        CheckConstraint(
            "char_length(btrim(original_filename)) > 0",
            name="ck_documents_original_filename_not_blank",
        ),
        CheckConstraint(
            "media_type IN ('application/pdf', 'image/jpeg', 'image/png', 'image/webp')",
            name="ck_documents_media_type",
        ),
        CheckConstraint("size_bytes > 0", name="ck_documents_size_bytes_positive"),
        CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_documents_sha256",
        ),
        CheckConstraint("page_count > 0", name="ck_documents_page_count_positive"),
        CheckConstraint("upload_order > 0", name="ck_documents_upload_order_positive"),
        ForeignKeyConstraint(
            ["claim_id"],
            ["claims.id"],
            name="fk_documents_claim_id_claims",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("storage_key", name="uq_documents_storage_key"),
        UniqueConstraint(
            "claim_id",
            "upload_order",
            name="uq_documents_claim_order",
        ),
    )

    id: UUID = Field(
        default_factory=uuid4,
        primary_key=True,
        sa_type=PGUUID(as_uuid=True),
    )
    claim_id: UUID = Field(sa_type=PGUUID(as_uuid=True), nullable=False)
    storage_key: str = Field(max_length=512, nullable=False)
    original_filename: str = Field(max_length=512, nullable=False)
    media_type: str = Field(max_length=64, nullable=False)
    size_bytes: int = Field(sa_type=BigInteger, nullable=False)
    sha256: str = Field(max_length=64, nullable=False)
    page_count: int = Field(nullable=False)
    upload_order: int = Field(nullable=False)
    created_at: datetime = Field(
        default_factory=utc_now,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={"server_default": func.now()},
    )


class ClaimEvent(SQLModel, table=True):
    __tablename__ = "claim_events"
    __table_args__ = (
        CheckConstraint(
            "actor IN ('MEMBER', 'SYSTEM', 'WORKER', 'OPERATOR')",
            name="ck_claim_events_actor",
        ),
        CheckConstraint(
            "char_length(btrim(event_type)) > 0",
            name="ck_claim_events_event_type_not_blank",
        ),
        CheckConstraint(
            "jsonb_typeof(payload) = 'object'",
            name="ck_claim_events_payload_object",
        ),
        ForeignKeyConstraint(
            ["claim_id"],
            ["claims.id"],
            name="fk_claim_events_claim_id_claims",
            ondelete="RESTRICT",
        ),
        Index("ix_claim_events_claim_id_id", "claim_id", "id"),
        Index(
            "uq_claim_events_claim_id_submitted",
            "claim_id",
            unique=True,
            postgresql_where=text("event_type = 'CLAIM_SUBMITTED'"),
        ),
    )

    id: int | None = Field(
        default=None,
        sa_column=Column(BigInteger, Identity(), primary_key=True),
    )
    claim_id: UUID = Field(sa_type=PGUUID(as_uuid=True), nullable=False)
    occurred_at: datetime = Field(
        default_factory=utc_now,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={"server_default": func.now()},
    )
    actor: str = Field(max_length=16, nullable=False)
    event_type: str = Field(max_length=64, nullable=False)
    payload: dict[str, Any] = Field(
        default_factory=dict,
        sa_type=JSONB,
        sa_column_kwargs={"server_default": text("'{}'::jsonb")},
    )
    correlation_id: UUID | None = Field(
        default=None,
        sa_type=PGUUID(as_uuid=True),
        nullable=True,
    )


class RateLimitBucket(SQLModel, table=True):
    __tablename__ = "rate_limit_buckets"
    __table_args__ = (
        CheckConstraint("scope IN ('IP', 'EMPLOYEE')", name="ck_rate_limit_buckets_scope"),
        CheckConstraint(
            "subject_hash ~ '^[0-9a-f]{64}$'",
            name="ck_rate_limit_buckets_subject_hash",
        ),
        CheckConstraint(
            "request_count >= 0",
            name="ck_rate_limit_buckets_request_count",
        ),
        Index("ix_rate_limit_buckets_window_start", "window_start"),
    )

    scope: str = Field(max_length=16, primary_key=True)
    subject_hash: str = Field(max_length=64, primary_key=True)
    window_start: datetime = Field(
        primary_key=True,
        sa_type=DateTime(timezone=True),
    )
    request_count: int = Field(
        default=1,
        nullable=False,
        sa_column_kwargs={"server_default": text("1")},
    )
    updated_at: datetime = Field(
        default_factory=utc_now,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={"server_default": func.now()},
    )
