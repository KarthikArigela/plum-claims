import asyncio
import contextlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.app_settings import settings
from app.db.db_connection import create_database_engine, create_session_factory
from app.db.db_tables import Document, UploadAttempt, utc_now
from app.document_storage import DocumentStorage, LocalDocumentStorage

ACTIVE_ATTEMPT_STATE = "ACTIVE"
PROMOTING_ATTEMPT_STATE = "PROMOTING"
ABANDONED_ATTEMPT_STATE = "ABANDONED"
FINAL_STORAGE_PREFIX = "claims"


class ReconcilableDocumentStorage(DocumentStorage, Protocol):
    async def list_keys(self, prefix: str) -> list[str]: ...


@dataclass(frozen=True)
class ReconciliationResult:
    abandoned_attempts: int
    cleaned_attempt_prefixes: int
    removed_unreferenced_files: int


async def _rollback_quietly(session: AsyncSession) -> None:
    with contextlib.suppress(Exception):
        await session.rollback()


async def reconcile_claim_storage(
    session: AsyncSession,
    *,
    storage: ReconcilableDocumentStorage,
    now: datetime | None = None,
) -> ReconciliationResult:
    cutoff = now or utc_now()
    attempt_state = cast(Any, UploadAttempt.state)
    lease_expires_at = cast(Any, UploadAttempt.lease_expires_at)
    abandoned_attempts = 0
    cleaned_attempt_prefixes = 0
    unreferenced_keys: list[str] = []

    try:
        result = await session.execute(
            select(UploadAttempt).where(
                or_(
                    attempt_state == ABANDONED_ATTEMPT_STATE,
                    and_(
                        attempt_state.in_(
                            (ACTIVE_ATTEMPT_STATE, PROMOTING_ATTEMPT_STATE)
                        ),
                        lease_expires_at <= cutoff,
                    ),
                )
            )
        )
        for attempt in result.scalars():
            await storage.delete_prefix(attempt.storage_prefix)
            cleaned_attempt_prefixes += 1
            if attempt.state != ABANDONED_ATTEMPT_STATE:
                attempt.state = ABANDONED_ATTEMPT_STATE
                attempt.updated_at = cutoff
                abandoned_attempts += 1

        storage_key_column = cast(Any, Document.storage_key)
        referenced_keys = set(
            (await session.execute(select(storage_key_column))).scalars()
        )
        final_keys = await storage.list_keys(FINAL_STORAGE_PREFIX)
        unreferenced_keys = [
            key for key in final_keys if key not in referenced_keys
        ]
        for key in unreferenced_keys:
            await storage.delete_prefix(key)

        await session.commit()
    except Exception:
        await _rollback_quietly(session)
        raise

    return ReconciliationResult(
        abandoned_attempts=abandoned_attempts,
        cleaned_attempt_prefixes=cleaned_attempt_prefixes,
        removed_unreferenced_files=len(unreferenced_keys),
    )


async def reconcile_storage_command() -> ReconciliationResult:
    engine = create_database_engine()
    storage = LocalDocumentStorage(settings.document_storage_root)
    try:
        factory = create_session_factory(engine)
        async with factory() as session:
            return await reconcile_claim_storage(session, storage=storage)
    finally:
        await engine.dispose()


def main() -> None:
    result = asyncio.run(reconcile_storage_command())
    print(
        "Reconciled "
        f"{result.abandoned_attempts} expired upload attempts, "
        f"cleaned {result.cleaned_attempt_prefixes} abandoned attempt prefixes, "
        f"and removed {result.removed_unreferenced_files} unreferenced final files."
    )


if __name__ == "__main__":
    main()
