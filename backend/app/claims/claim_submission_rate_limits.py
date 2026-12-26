import contextlib
import hashlib
import ipaddress
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.app_settings import Settings, settings
from app.claims.claim_contracts import ClaimErrorCode, ClaimSubmissionError
from app.claims.temporary_upload_attempts import SUBMISSION_UNAVAILABLE_MESSAGE

IP_RATE_LIMIT_SCOPE = "IP"
EMPLOYEE_RATE_LIMIT_SCOPE = "EMPLOYEE"
RATE_LIMIT_EXCEEDED_MESSAGE = (
    "Too many claim submission attempts. Try again after the rate-limit window resets."
)

_CLOCK_QUERY = text(
    """
    WITH clock AS (
        SELECT clock_timestamp() AS now
    ),
    bounded AS (
        SELECT
            now,
            date_trunc('minute', now AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS window_start
        FROM clock
    )
    SELECT
        window_start,
        GREATEST(
            1,
            CEIL(EXTRACT(EPOCH FROM (window_start + interval '1 minute' - now)))
        )::integer AS retry_after_seconds
    FROM bounded
    """
)

_ADMIT_QUERY = text(
    """
    INSERT INTO rate_limit_buckets (
        scope,
        subject_hash,
        window_start,
        request_count,
        updated_at
    )
    VALUES (
        :scope,
        :subject_hash,
        :window_start,
        1,
        clock_timestamp()
    )
    ON CONFLICT (scope, subject_hash, window_start)
    DO UPDATE SET
        request_count = rate_limit_buckets.request_count + 1,
        updated_at = clock_timestamp()
    WHERE rate_limit_buckets.request_count < :limit
    RETURNING request_count
    """
)


def hash_rate_limit_subject(subject: str) -> str:
    return hashlib.sha256(subject.encode("utf-8")).hexdigest()


def _normalize_address(address: str) -> str:
    candidate = address.strip()
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return candidate


def _is_trusted_proxy(address: str, trusted_proxy_addresses: tuple[str, ...]) -> bool:
    try:
        host = ipaddress.ip_address(address)
    except ValueError:
        return False
    for configured in trusted_proxy_addresses:
        try:
            network = ipaddress.ip_network(configured, strict=False)
        except ValueError:
            continue
        if host in network:
            return True
    return False


def _forwarded_for_addresses(request: Request) -> list[str]:
    addresses: list[str] = []
    for header_value in request.headers.getlist("x-forwarded-for"):
        for part in header_value.split(","):
            candidate = _normalize_address(part)
            if candidate:
                addresses.append(candidate)
    return addresses


def resolve_client_address(request: Request, config: Settings | None = None) -> str:
    resolved_config = config or settings
    direct_address = (
        _normalize_address(request.client.host) if request.client is not None else "unknown"
    )
    if not _is_trusted_proxy(direct_address, resolved_config.trusted_proxy_addresses):
        return direct_address

    forwarded_addresses = _forwarded_for_addresses(request)
    for candidate in reversed(forwarded_addresses):
        if not _is_trusted_proxy(candidate, resolved_config.trusted_proxy_addresses):
            return candidate
    if forwarded_addresses:
        return forwarded_addresses[0]
    return direct_address


async def _rollback_quietly(session: AsyncSession) -> None:
    with contextlib.suppress(Exception):
        await session.rollback()


async def enforce_submission_rate_limits(
    session: AsyncSession,
    *,
    client_address: str,
    employee_id: str | None,
    config: Settings | None = None,
) -> None:
    resolved_config = config or settings
    quotas: list[tuple[str, str, int]] = [
        (
            IP_RATE_LIMIT_SCOPE,
            hash_rate_limit_subject(client_address),
            resolved_config.rate_limit_ip_per_minute,
        )
    ]
    normalized_employee_id = employee_id.strip() if employee_id else ""
    if normalized_employee_id:
        quotas.append(
            (
                EMPLOYEE_RATE_LIMIT_SCOPE,
                hash_rate_limit_subject(normalized_employee_id),
                resolved_config.rate_limit_employee_per_minute,
            )
        )

    admitted_all = True
    retry_after_seconds = 1
    try:
        clock_row = (await session.execute(_CLOCK_QUERY)).one()
        window_start: datetime = clock_row[0]
        retry_after_seconds = int(clock_row[1])

        for scope, subject_hash, limit in quotas:
            admitted = await session.execute(
                _ADMIT_QUERY,
                {
                    "scope": scope,
                    "subject_hash": subject_hash,
                    "window_start": window_start,
                    "limit": limit,
                },
            )
            if admitted.first() is None:
                admitted_all = False
                break

        if admitted_all:
            await session.commit()
        else:
            await session.rollback()
    except Exception as exc:
        await _rollback_quietly(session)
        raise ClaimSubmissionError(
            ClaimErrorCode.SUBMISSION_UNAVAILABLE,
            SUBMISSION_UNAVAILABLE_MESSAGE,
        ) from exc

    if not admitted_all:
        raise ClaimSubmissionError(
            ClaimErrorCode.RATE_LIMIT_EXCEEDED,
            RATE_LIMIT_EXCEEDED_MESSAGE,
            retry_after_seconds=retry_after_seconds,
        )
