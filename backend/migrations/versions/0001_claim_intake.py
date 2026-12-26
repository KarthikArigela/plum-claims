"""Create durable claim intake tables.

Revision ID: 0001_claim_intake
Revises:
Create Date: 2026-12-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_claim_intake"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "claims",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("employee_id", sa.String(length=64), nullable=False),
        sa.Column("patient_id", sa.String(length=64), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("treatment_date", sa.Date(), nullable=False),
        sa.Column("claimed_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("policy_id", sa.String(length=128), nullable=False),
        sa.Column("policy_version", sa.String(length=64), nullable=False),
        sa.Column("policy_content_hash", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("request_digest", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "char_length(btrim(employee_id)) > 0",
            name="ck_claims_employee_id_not_blank",
        ),
        sa.CheckConstraint(
            "char_length(btrim(patient_id)) > 0",
            name="ck_claims_patient_id_not_blank",
        ),
        sa.CheckConstraint(
            "category IN ('ALTERNATIVE_MEDICINE', 'CONSULTATION', 'DENTAL', "
            "'DIAGNOSTIC', 'PHARMACY', 'VISION')",
            name="ck_claims_category",
        ),
        sa.CheckConstraint(
            "claimed_amount_minor > 0 AND claimed_amount_minor <= 999999999999",
            name="ck_claims_claimed_amount_minor",
        ),
        sa.CheckConstraint("currency IN ('INR')", name="ck_claims_currency"),
        sa.CheckConstraint(
            "status IN ('VALIDATING_DOCUMENTS')",
            name="ck_claims_status",
        ),
        sa.CheckConstraint(
            "char_length(btrim(policy_id)) > 0",
            name="ck_claims_policy_id_not_blank",
        ),
        sa.CheckConstraint(
            "char_length(btrim(policy_version)) > 0",
            name="ck_claims_policy_version_not_blank",
        ),
        sa.CheckConstraint(
            "policy_content_hash ~ '^[0-9a-f]{64}$'",
            name="ck_claims_policy_content_hash",
        ),
        sa.CheckConstraint(
            "char_length(btrim(idempotency_key)) > 0",
            name="ck_claims_idempotency_key_not_blank",
        ),
        sa.CheckConstraint(
            "request_digest ~ '^[0-9a-f]{64}$'",
            name="ck_claims_request_digest",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_claims"),
        sa.UniqueConstraint("idempotency_key", name="uq_claims_idempotency_key"),
    )

    op.create_table(
        "upload_attempts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "state",
            sa.String(length=16),
            server_default=sa.text("'ACTIVE'"),
            nullable=False,
        ),
        sa.Column("claim_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("storage_prefix", sa.String(length=512), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "state IN ('ACTIVE', 'PROMOTING', 'COMMITTED', 'ABANDONED')",
            name="ck_upload_attempts_state",
        ),
        sa.CheckConstraint(
            "char_length(btrim(storage_prefix)) > 0",
            name="ck_upload_attempts_storage_prefix_not_blank",
        ),
        sa.CheckConstraint(
            "lease_expires_at > created_at",
            name="ck_upload_attempts_lease_after_created",
        ),
        sa.CheckConstraint(
            "(state = 'COMMITTED' AND claim_id IS NOT NULL) OR "
            "(state <> 'COMMITTED' AND claim_id IS NULL)",
            name="ck_upload_attempts_claim_state_consistency",
        ),
        sa.ForeignKeyConstraint(
            ["claim_id"],
            ["claims.id"],
            name="fk_upload_attempts_claim_id_claims",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_upload_attempts"),
        sa.UniqueConstraint("claim_id", name="uq_upload_attempts_claim_id"),
        sa.UniqueConstraint(
            "storage_prefix",
            name="uq_upload_attempts_storage_prefix",
        ),
    )
    op.create_index(
        "ix_upload_attempts_state_lease",
        "upload_attempts",
        ["state", "lease_expires_at"],
    )

    op.create_table(
        "documents",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("claim_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("storage_key", sa.String(length=512), nullable=False),
        sa.Column("original_filename", sa.String(length=512), nullable=False),
        sa.Column("media_type", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=False),
        sa.Column("upload_order", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "char_length(btrim(storage_key)) > 0",
            name="ck_documents_storage_key_not_blank",
        ),
        sa.CheckConstraint(
            "char_length(btrim(original_filename)) > 0",
            name="ck_documents_original_filename_not_blank",
        ),
        sa.CheckConstraint(
            "media_type IN ('application/pdf', 'image/jpeg', 'image/png', 'image/webp')",
            name="ck_documents_media_type",
        ),
        sa.CheckConstraint("size_bytes > 0", name="ck_documents_size_bytes_positive"),
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="ck_documents_sha256"),
        sa.CheckConstraint("page_count > 0", name="ck_documents_page_count_positive"),
        sa.CheckConstraint(
            "upload_order > 0",
            name="ck_documents_upload_order_positive",
        ),
        sa.ForeignKeyConstraint(
            ["claim_id"],
            ["claims.id"],
            name="fk_documents_claim_id_claims",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_documents"),
        sa.UniqueConstraint("storage_key", name="uq_documents_storage_key"),
        sa.UniqueConstraint(
            "claim_id",
            "upload_order",
            name="uq_documents_claim_order",
        ),
    )

    op.create_table(
        "claim_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("claim_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("actor", sa.String(length=16), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("correlation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.CheckConstraint(
            "actor IN ('MEMBER', 'SYSTEM', 'WORKER', 'OPERATOR')",
            name="ck_claim_events_actor",
        ),
        sa.CheckConstraint(
            "char_length(btrim(event_type)) > 0",
            name="ck_claim_events_event_type_not_blank",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(payload) = 'object'",
            name="ck_claim_events_payload_object",
        ),
        sa.ForeignKeyConstraint(
            ["claim_id"],
            ["claims.id"],
            name="fk_claim_events_claim_id_claims",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_claim_events"),
    )
    op.create_index(
        "ix_claim_events_claim_id_id",
        "claim_events",
        ["claim_id", "id"],
    )
    op.create_index(
        "uq_claim_events_claim_id_submitted",
        "claim_events",
        ["claim_id"],
        unique=True,
        postgresql_where=sa.text("event_type = 'CLAIM_SUBMITTED'"),
    )

    op.create_table(
        "rate_limit_buckets",
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("subject_hash", sa.String(length=64), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "request_count",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "scope IN ('IP', 'EMPLOYEE')",
            name="ck_rate_limit_buckets_scope",
        ),
        sa.CheckConstraint(
            "subject_hash ~ '^[0-9a-f]{64}$'",
            name="ck_rate_limit_buckets_subject_hash",
        ),
        sa.CheckConstraint(
            "request_count >= 0",
            name="ck_rate_limit_buckets_request_count",
        ),
        sa.PrimaryKeyConstraint(
            "scope",
            "subject_hash",
            "window_start",
            name="pk_rate_limit_buckets",
        ),
    )
    op.create_index(
        "ix_rate_limit_buckets_window_start",
        "rate_limit_buckets",
        ["window_start"],
    )


def downgrade() -> None:
    op.drop_table("rate_limit_buckets")
    op.drop_table("claim_events")
    op.drop_table("documents")
    op.drop_table("upload_attempts")
    op.drop_table("claims")
