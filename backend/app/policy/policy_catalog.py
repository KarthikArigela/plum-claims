from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

CATALOG_DIR = Path(__file__).resolve().parents[2] / "data" / "catalog"

Gender = Literal["MALE", "FEMALE", "OTHER"]

Relationship = Literal["SELF", "SPOUSE", "SON", "DAUGHTER", "FATHER", "MOTHER"]

RELATIONSHIP_COVERAGE_KEY: dict[Relationship, str] = {
    "SELF": "SELF",
    "SPOUSE": "SPOUSE",
    "SON": "CHILDREN",
    "DAUGHTER": "CHILDREN",
    "FATHER": "PARENTS",
    "MOTHER": "PARENTS",
}

COVERED_RELATIONSHIP_ORDER: dict[str, int] = {
    "SELF": 0,
    "SPOUSE": 1,
    "CHILDREN": 2,
    "PARENTS": 3,
}


class CatalogError(Exception):
    """Raised when catalog configuration is missing, malformed, or inconsistent."""


class CompanyRecord(BaseModel):
    company_id: str
    name: str
    active: bool = True

    model_config = ConfigDict(extra="forbid")


class EmployeeRecord(BaseModel):
    employee_id: str
    name: str
    date_of_birth: date
    gender: Gender
    company_id: str
    enrolled_from: date
    enrolled_to: date | None = None
    # None in enrolled_to means still enrolled. A date is usually added if the
    # employee leaves the company or the employer unenrolls them from the policy.

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def reject_inverted_enrollment_window(self) -> EmployeeRecord:
        if self.enrolled_to is not None and self.enrolled_from > self.enrolled_to:
            message = "enrolled_to must not precede enrolled_from"
            raise ValueError(message)
        return self


class DependentRecord(BaseModel):
    person_id: str
    primary_employee_id: str
    name: str
    date_of_birth: date
    gender: Gender
    relationship: Relationship
    active: bool = True
    covered_from: date | None = None
    covered_to: date | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("relationship")
    @classmethod
    def reject_self_as_dependent(cls, value: Relationship) -> Relationship:
        if value == "SELF":
            raise ValueError
        return value

    @model_validator(mode="after")
    def reject_inverted_coverage_window(self) -> DependentRecord:
        if (
            self.covered_from is not None
            and self.covered_to is not None
            and self.covered_from > self.covered_to
        ):
            message = "covered_to must not precede covered_from"
            raise ValueError(message)
        return self


class PolicyVersionRecord(BaseModel):
    policy_id: str
    version: str
    effective_from: date
    effective_to: date
    file: str

    model_config = ConfigDict(extra="forbid")


class PolicyIndex(BaseModel):
    company_id: str
    versions: list[PolicyVersionRecord]

    model_config = ConfigDict(extra="forbid")


class PolicyVersion(BaseModel):
    company_id: str
    policy_id: str
    version: str
    effective_from: date
    effective_to: date
    terms: dict[str, Any]
    content_hash: str
    covered_relationships: tuple[str, ...]


@dataclass(frozen=True)
class Catalog:
    companies: dict[str, CompanyRecord]
    employees: dict[str, EmployeeRecord]
    dependents: dict[str, DependentRecord]
    policies: dict[str, list[PolicyVersion]]

    def dependents_of(self, employee_id: str) -> list[DependentRecord]:
        return [
            dependent
            for dependent in self.dependents.values()
            if dependent.primary_employee_id == employee_id
        ]

    def covered_relationships(self, company_id: str) -> set[str]:
        covered: set[str] = set()
        for version in self.policies[company_id]:
            covered.update(version.covered_relationships)
        return covered

    def version_on(self, company_id: str, on: date) -> PolicyVersion | None:
        for version in self.policies[company_id]:
            if version.effective_from <= on <= version.effective_to:
                return version
        return None

    def get_version(self, company_id: str, version: str) -> PolicyVersion | None:
        for item in self.policies.get(company_id, []):
            if item.version == version:
                return item
        return None


def _parse[RecordT: BaseModel](model: type[RecordT], data: Any, path: Path) -> RecordT:
    try:
        record = model.model_validate(data)
    except ValidationError as exc:
        message = f"Invalid catalog entry in {path}: {exc.error_count()} error(s)"
        raise CatalogError(message) from exc
    return record


def _read_json(path: Path) -> Any:
    if not path.is_file():
        message = f"Missing catalog file: {path}"
        raise CatalogError(message)

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        message = f"Unreadable catalog file: {path}"
        raise CatalogError(message) from exc

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        message = f"Invalid JSON in {path}: {exc.msg}"
        raise CatalogError(message) from exc

    return data


def _read_object(path: Path) -> dict[str, Any]:
    data = _read_json(path)
    if not isinstance(data, dict):
        message = f"Catalog file must contain a JSON object: {path}"
        raise CatalogError(message)
    return data


def _load_companies(path: Path) -> dict[str, CompanyRecord]:
    raw = _read_object(path)
    items = raw.get("companies")
    if not isinstance(items, list):
        message = f"Catalog file must contain a 'companies' list: {path}"
        raise CatalogError(message)

    companies: dict[str, CompanyRecord] = {}
    for item in items:
        record = _parse(CompanyRecord, item, path)
        if record.company_id in companies:
            message = f"Duplicate company_id: {record.company_id}"
            raise CatalogError(message)
        companies[record.company_id] = record
    return companies


def _load_people(
    path: Path, company_id: str
) -> tuple[dict[str, EmployeeRecord], dict[str, DependentRecord]]:
    raw = _read_object(path)
    employee_items = raw.get("employees")
    dependent_items = raw.get("dependents")
    if not isinstance(employee_items, list) or not isinstance(dependent_items, list):
        message = f"Catalog file must contain 'employees' and 'dependents' lists: {path}"
        raise CatalogError(message)

    employees: dict[str, EmployeeRecord] = {}
    for item in employee_items:
        record = _parse(EmployeeRecord, item, path)
        if record.company_id != company_id:
            message = (
                f"Employee {record.employee_id} belongs to {record.company_id}, "
                f"not folder {company_id}"
            )
            raise CatalogError(message)
        if record.employee_id in employees:
            message = f"Duplicate employee_id: {record.employee_id}"
            raise CatalogError(message)
        employees[record.employee_id] = record

    dependents: dict[str, DependentRecord] = {}
    for item in dependent_items:
        dependent = _parse(DependentRecord, item, path)
        if dependent.primary_employee_id not in employees:
            message = (
                f"Dependent {dependent.person_id} references unknown employee "
                f"{dependent.primary_employee_id} in {path}"
            )
            raise CatalogError(message)
        if dependent.person_id in dependents:
            message = f"Duplicate person_id: {dependent.person_id}"
            raise CatalogError(message)
        dependents[dependent.person_id] = dependent

    return employees, dependents


def _load_people_files(
    companies: dict[str, CompanyRecord], directory: Path
) -> tuple[dict[str, EmployeeRecord], dict[str, DependentRecord]]:
    root = directory / "companies"
    if not root.is_dir():
        message = f"Missing companies directory: {root}"
        raise CatalogError(message)

    folders = {path.name for path in root.iterdir() if path.is_dir()}
    for company_id in sorted(companies.keys() - folders):
        message = f"Missing folder for company: {company_id}"
        raise CatalogError(message)
    for company_id in sorted(folders - companies.keys()):
        message = f"Unknown company folder: {company_id}"
        raise CatalogError(message)

    employees: dict[str, EmployeeRecord] = {}
    dependents: dict[str, DependentRecord] = {}
    for company_id in sorted(companies):
        path = root / company_id / "people.json"
        file_employees, file_dependents = _load_people(path, company_id)
        for employee_id in file_employees.keys() & employees.keys():
            message = f"Duplicate employee_id: {employee_id}"
            raise CatalogError(message)
        for person_id in file_dependents.keys() & dependents.keys():
            message = f"Duplicate person_id: {person_id}"
            raise CatalogError(message)
        employees.update(file_employees)
        dependents.update(file_dependents)
    return employees, dependents


def _load_policies(company_id: str, directory: Path) -> list[PolicyVersion]:
    policies_dir = directory / "companies" / company_id / "policies"
    index_path = policies_dir / "index.json"
    index = _parse(PolicyIndex, _read_json(index_path), index_path)
    if index.company_id != company_id:
        message = (
            f"Policy index company_id {index.company_id} does not match folder {company_id}"
        )
        raise CatalogError(message)

    versions = [
        _load_policy_version(policies_dir, company_id, record)
        for record in index.versions
    ]
    _validate_versions(company_id, versions)
    return sorted(versions, key=lambda item: item.effective_from)


def _load_policy_version(
directory: Path, company_id: str, record: PolicyVersionRecord
) -> PolicyVersion:
    if record.file != f"{record.version}.json":
        message = (
            f"Policy version {record.version} for {company_id} "
            f"must reference file {record.version}.json"
        )
        raise CatalogError(message)

    path = directory / record.file
    terms = _read_object(path)
    if terms.get("policy_id") != record.policy_id:
        message = f"Policy id in {path} does not match {record.policy_id}"
        raise CatalogError(message)

    return PolicyVersion(
        company_id=company_id,
        policy_id=record.policy_id,
        version=record.version,
        effective_from=record.effective_from,
        effective_to=record.effective_to,
        terms=terms,
        content_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
        covered_relationships=_covered_relationships(terms, path),
    )


def _covered_relationships(terms: dict[str, Any], path: Path) -> tuple[str, ...]:
    try:
        values = terms["coverage"]["family_floater"]["covered_relationships"]
    except (KeyError, TypeError) as exc:
        message = f"Missing coverage.family_floater.covered_relationships in {path}"
        raise CatalogError(message) from exc

    if not isinstance(values, list) or not values:
        message = f"covered_relationships must be a non-empty list in {path}"
        raise CatalogError(message)

    invalid = [
        value
        for value in values
        if not isinstance(value, str) or value not in COVERED_RELATIONSHIP_ORDER
    ]
    if invalid:
        listed = ", ".join(str(value) for value in invalid)
        message = f"Invalid covered_relationships values in {path}: {listed}"
        raise CatalogError(message)
    if len(set(values)) != len(values):
        message = f"Duplicate covered_relationships values in {path}"
        raise CatalogError(message)
    return tuple(str(value) for value in values)


def _validate_versions(company_id: str, versions: list[PolicyVersion]) -> None:
    if not versions:
        message = f"Company {company_id} has no policy versions"
        raise CatalogError(message)

    seen: set[str] = set()
    for version in versions:
        if version.version in seen:
            message = f"Duplicate policy version {version.version} for {company_id}"
            raise CatalogError(message)
        seen.add(version.version)

    previous: PolicyVersion | None = None
    for version in sorted(versions, key=lambda item: item.effective_from):
        if version.effective_from > version.effective_to:
            message = (
                f"Policy version {version.version} for {company_id} ends before it starts"
            )
            raise CatalogError(message)
        if previous is not None and version.effective_from <= previous.effective_to:
            message = (
                f"Policy versions {previous.version} and {version.version} "
                f"for {company_id} overlap"
            )
            raise CatalogError(message)
        previous = version


def load_catalog(directory: Path = CATALOG_DIR) -> Catalog:
    companies = _load_companies(directory / "companies.json")
    employees, dependents = _load_people_files(companies, directory)
    policies = {
        company_id: _load_policies(company_id, directory) for company_id in companies
    }
    return Catalog(
        companies=companies,
        employees=employees,
        dependents=dependents,
        policies=policies,
    )
