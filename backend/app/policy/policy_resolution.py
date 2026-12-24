from __future__ import annotations

from datetime import date
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel

from app.policy.policy_catalog import (
    COVERED_RELATIONSHIP_ORDER,
    RELATIONSHIP_COVERAGE_KEY,
    Catalog,
    DependentRecord,
    EmployeeRecord,
    Gender,
    PolicyVersion,
    Relationship,
)


class ResolutionErrorCode(StrEnum):
    EMPLOYEE_NOT_FOUND = "EMPLOYEE_NOT_FOUND"
    COMPANY_INACTIVE = "COMPANY_INACTIVE"
    EMPLOYEE_NOT_ENROLLED = "EMPLOYEE_NOT_ENROLLED"
    TREATMENT_DATE_OUTSIDE_COVERAGE = "TREATMENT_DATE_OUTSIDE_COVERAGE"
    PATIENT_NOT_ELIGIBLE = "PATIENT_NOT_ELIGIBLE"


class ResolutionError(Exception):
    def __init__(self, code: ResolutionErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


class CoveredPerson(BaseModel):
    person_id: str
    name: str
    relationship: Relationship
    kind: Literal["EMPLOYEE", "DEPENDENT"]
    date_of_birth: date
    gender: Gender


class CoveredPeople(BaseModel):
    employee: CoveredPerson
    patients: list[CoveredPerson]


class ClaimPolicyContext(BaseModel):
    company_id: str
    policy_id: str
    version: str
    content_hash: str
    treatment_date: date
    employee: CoveredPerson
    patient: CoveredPerson


def get_patient_options(catalog: Catalog, employee_id: str) -> CoveredPeople:
    employee = _require_employee(catalog, employee_id)
    _require_active_company(catalog, employee)
    covered = catalog.covered_relationships(employee.company_id)
    employee_person = _employee_person(employee)

    eligible = [
        dependent
        for dependent in catalog.dependents_of(employee_id)
        if _is_eligible(dependent, covered)
    ]
    eligible.sort(key=_dependent_sort_key)

    return CoveredPeople(
        employee=employee_person,
        patients=[employee_person, *(_dependent_person(item) for item in eligible)],
    )


def build_claim_policy_context(
    catalog: Catalog,
    employee_id: str,
    treatment_date: date,
    patient_id: str | None = None,
) -> ClaimPolicyContext:
    employee = _require_employee(catalog, employee_id)
    _require_active_company(catalog, employee)
    _require_enrolled(employee, treatment_date)

    version = catalog.version_on(employee.company_id, treatment_date)
    if version is None:
        message = (
            f"No policy version covers {treatment_date.isoformat()} "
            f"for company {employee.company_id}"
        )
        raise ResolutionError(ResolutionErrorCode.TREATMENT_DATE_OUTSIDE_COVERAGE, message)

    return ClaimPolicyContext(
        company_id=version.company_id,
        policy_id=version.policy_id,
        version=version.version,
        content_hash=version.content_hash,
        treatment_date=treatment_date,
        employee=_employee_person(employee),
        patient=_resolve_patient(catalog, employee, version, patient_id, treatment_date),
    )


def _require_employee(catalog: Catalog, employee_id: str) -> EmployeeRecord:
    employee = catalog.employees.get(employee_id)
    if employee is None:
        message = f"Unknown employee: {employee_id}"
        raise ResolutionError(ResolutionErrorCode.EMPLOYEE_NOT_FOUND, message)
    return employee


def _require_active_company(catalog: Catalog, employee: EmployeeRecord) -> None:
    company = catalog.companies[employee.company_id]
    if not company.active:
        message = f"Company {company.company_id} is inactive"
        raise ResolutionError(ResolutionErrorCode.COMPANY_INACTIVE, message)


def _require_enrolled(employee: EmployeeRecord, treatment_date: date) -> None:
    not_enrolled = treatment_date < employee.enrolled_from or (
        employee.enrolled_to is not None and treatment_date > employee.enrolled_to
    )
    if not_enrolled:
        message = (
            f"Employee {employee.employee_id} is not enrolled on {treatment_date.isoformat()}"
        )
        raise ResolutionError(ResolutionErrorCode.EMPLOYEE_NOT_ENROLLED, message)


def _resolve_patient(
    catalog: Catalog,
    employee: EmployeeRecord,
    version: PolicyVersion,
    patient_id: str | None,
    treatment_date: date,
) -> CoveredPerson:
    if patient_id is None or patient_id == employee.employee_id:
        return _employee_person(employee)

    dependent = catalog.dependents.get(patient_id)
    if dependent is None or dependent.primary_employee_id != employee.employee_id:
        message = f"Patient {patient_id} is not a dependent of employee {employee.employee_id}"
        raise ResolutionError(ResolutionErrorCode.PATIENT_NOT_ELIGIBLE, message)

    if not dependent.active:
        message = f"Patient {patient_id} is not active"
        raise ResolutionError(ResolutionErrorCode.PATIENT_NOT_ELIGIBLE, message)

    if not _covered_on(dependent, version, treatment_date):
        message = f"Patient {patient_id} is not covered by policy {version.policy_id}"
        raise ResolutionError(ResolutionErrorCode.PATIENT_NOT_ELIGIBLE, message)

    return _dependent_person(dependent)


def _is_eligible(dependent: DependentRecord, covered: set[str]) -> bool:
    return dependent.active and RELATIONSHIP_COVERAGE_KEY[dependent.relationship] in covered


def _covered_on(dependent: DependentRecord, version: PolicyVersion, on: date) -> bool:
    relationship_covered = (
        RELATIONSHIP_COVERAGE_KEY[dependent.relationship] in version.covered_relationships
    )
    if not relationship_covered:
        return False
    if dependent.covered_from is not None and on < dependent.covered_from:
        return False
    return dependent.covered_to is None or on <= dependent.covered_to


def _dependent_sort_key(dependent: DependentRecord) -> tuple[int, date, str]:
    coverage_key = RELATIONSHIP_COVERAGE_KEY[dependent.relationship]
    return (
        COVERED_RELATIONSHIP_ORDER[coverage_key],
        dependent.date_of_birth,
        dependent.name,
    )


def _employee_person(employee: EmployeeRecord) -> CoveredPerson:
    return CoveredPerson(
        person_id=employee.employee_id,
        name=employee.name,
        relationship="SELF",
        kind="EMPLOYEE",
        date_of_birth=employee.date_of_birth,
        gender=employee.gender,
    )


def _dependent_person(dependent: DependentRecord) -> CoveredPerson:
    return CoveredPerson(
        person_id=dependent.person_id,
        name=dependent.name,
        relationship=dependent.relationship,
        kind="DEPENDENT",
        date_of_birth=dependent.date_of_birth,
        gender=dependent.gender,
    )
