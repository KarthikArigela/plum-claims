from datetime import date
from http import HTTPStatus

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.app_settings import settings
from app.db.db_connection import check_database
from app.policy.policy_catalog import load_catalog
from app.policy.policy_resolution import (
    CoveredPeople,
    ResolutionError,
    ResolutionErrorCode,
    get_patient_options,
)

app = FastAPI(title="Plum Claims API")

catalog = load_catalog()

# Local CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_origin],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

class ClaimPreview(BaseModel):
    employee_id: str = Field(min_length=1)
    patient_name: str = Field(min_length=1)
    treatment_date: date

@app.post("/claims/preview")
def preview_claim(claim: ClaimPreview):
    return {
        "message": "Input accepted for preview",
        "claim": claim,
    }

@app.get("/")
def root():
    return {"message": "Plum Claims API is running"}

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/ready")
async def readiness():
    if not await check_database():
        raise HTTPException(status_code=503, detail="Database unavailable")

    return {"status": "ready"}

@app.get("/employees/{employee_id}/covered-people", response_model=CoveredPeople)
def get_covered_people(employee_id: str) -> CoveredPeople:
    try:
        return get_patient_options(catalog, employee_id)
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

