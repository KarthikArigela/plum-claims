from sqlalchemy import inspect, text

EXPECTED_TABLES = {
    "alembic_version",
    "claim_events",
    "claims",
    "documents",
    "rate_limit_buckets",
    "upload_attempts",
}
EXPECTED_CONSTRAINTS = {
    "uq_claims_idempotency_key",
    "uq_documents_storage_key",
    "uq_documents_claim_order",
    "fk_documents_claim_id_claims",
    "fk_claim_events_claim_id_claims",
    "fk_upload_attempts_claim_id_claims",
    "pk_rate_limit_buckets",
    "ck_upload_attempts_claim_state_consistency",
    "ck_claim_events_payload_object",
}


def inspect_public_schema(sync_connection):
    inspector = inspect(sync_connection)
    tables = set(inspector.get_table_names(schema="public"))
    columns = {
        table: {column["name"] for column in inspector.get_columns(table, schema="public")}
        for table in tables
        if table != "alembic_version"
    }
    return tables, columns


async def test_initial_migration_creates_claim_intake_schema(db_engine):
    async with db_engine.connect() as connection:
        tables, columns = await connection.run_sync(inspect_public_schema)
        revision = await connection.scalar(text("SELECT version_num FROM alembic_version"))
        constraint_rows = await connection.execute(
            text(
                """
                SELECT conname
                FROM pg_constraint
                WHERE conrelid = ANY(
                    ARRAY[
                        'claims',
                        'documents',
                        'claim_events',
                        'upload_attempts',
                        'rate_limit_buckets'
                    ]::regclass[]
                )
                """
            )
        )

        index_rows = await connection.execute(
            text(
                """
                SELECT indexname
                FROM pg_indexes
                WHERE schemaname = 'public'
                """
            )
        )

    assert tables == EXPECTED_TABLES
    assert revision == "0001_claim_intake"
    assert set(constraint_rows.scalars()) >= EXPECTED_CONSTRAINTS
    assert "uq_claim_events_claim_id_submitted" in set(index_rows.scalars())

    assert {
        "employee_id",
        "patient_id",
        "category",
        "treatment_date",
        "claimed_amount_minor",
        "currency",
        "policy_id",
        "policy_version",
        "policy_content_hash",
        "idempotency_key",
        "request_digest",
    } <= columns["claims"]
    assert {
        "claim_id",
        "storage_key",
        "original_filename",
        "media_type",
        "size_bytes",
        "sha256",
        "page_count",
        "upload_order",
    } <= columns["documents"]
    assert not {"bytes", "content", "file_bytes"} & columns["documents"]
