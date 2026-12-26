from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from http import HTTPStatus

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.app_settings import Settings, settings
from app.claims.claim_contracts import (
    ClaimSubmissionError,
    ClaimSubmissionResponse,
    ErrorResponse,
    http_status_for,
)
from app.claims.claim_submission_receiver import ingest_claim_submission
from app.claims.claim_submission_saver import persist_claim_submission
from app.db.db_connection import (
    build_database_url,
    check_database,
    create_database_engine,
    create_session_factory,
)
from app.document_storage import DocumentStorage, LocalDocumentStorage
from app.policy.policy_catalog import Catalog, load_catalog
from app.policy.policy_resolution import (
    CoveredPeople,
    ResolutionError,
    ResolutionErrorCode,
    get_patient_options,
)

catalog = load_catalog()
router = APIRouter()


class ClaimPreview(BaseModel):
    employee_id: str = Field(min_length=1)
    patient_name: str = Field(min_length=1)
    treatment_date: date


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    session_factory: async_sessionmaker[AsyncSession] | None = (
        request.app.state.session_factory
    )
    if session_factory is None:
        message = "Database session factory is not initialized."
        raise RuntimeError(message)
    async with session_factory() as session:
        yield session


@router.post("/claims", response_model=ClaimSubmissionResponse)
async def submit_claim(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> ClaimSubmissionResponse | JSONResponse:
    try:
        staged = await ingest_claim_submission(
            request,
            session,
            storage=request.app.state.storage,
            config=request.app.state.config,
        )
        return await persist_claim_submission(
            staged,
            session,
            storage=request.app.state.storage,
            catalog=request.app.state.catalog,
        )
    except ClaimSubmissionError as exc:
        return JSONResponse(
            status_code=int(http_status_for(exc.code)),
            content=exc.to_response().model_dump(mode="json"),
            headers=exc.headers,
        )
    except ResolutionError as exc:
        error = ErrorResponse(code=exc.code, message=str(exc))
        return JSONResponse(
            status_code=int(http_status_for(exc.code)),
            content=error.model_dump(mode="json"),
        )


@router.post("/claims/preview")
def preview_claim(claim: ClaimPreview):
    return {
        "message": "Input accepted for preview",
        "claim": claim,
    }


@router.get("/")
def root():
    return {"message": "Plum Claims API is running"}


@router.get("/health")
def health():
    return {"status": "ok"}


@router.get("/ready")
async def readiness():
    if not await check_database():
        raise HTTPException(status_code=503, detail="Database unavailable")

    return {"status": "ready"}


@router.get("/employees/{employee_id}/covered-people", response_model=CoveredPeople)
def get_covered_people(employee_id: str, request: Request) -> CoveredPeople:
    try:
        return get_patient_options(request.app.state.catalog, employee_id)
    except ResolutionError as exc:
        status_code = (
            HTTPStatus.NOT_FOUND
            if exc.code is ResolutionErrorCode.EMPLOYEE_NOT_FOUND
            else HTTPStatus.UNPROCESSABLE_ENTITY
        )
        raise HTTPException(
            status_code=status_code,
            detail={"code": exc.code.value, "message": str(exc)},
        ) from exc


def create_app(
    *,
    config: Settings | None = None,
    catalog_override: Catalog | None = None,
    storage: DocumentStorage | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> FastAPI:
    resolved_config = config or settings
    resolved_catalog = catalog_override or catalog
    resolved_storage = storage or LocalDocumentStorage(resolved_config.document_storage_root)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None]:
        engine: AsyncEngine | None = None
        if application.state.session_factory is None:
            engine = create_database_engine(build_database_url(application.state.config))
            application.state.session_factory = create_session_factory(engine)
        try:
            yield
        finally:
            if engine is not None:
                await engine.dispose()
                application.state.session_factory = None

    application = FastAPI(title="Plum Claims API", lifespan=lifespan)
    application.state.config = resolved_config
    application.state.catalog = resolved_catalog
    application.state.storage = resolved_storage
    application.state.session_factory = session_factory

    application.add_middleware(
        CORSMiddleware,
        allow_origins=[resolved_config.frontend_origin],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )
    application.include_router(router)
    return application


app = create_app()
