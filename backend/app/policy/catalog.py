from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ValidationError, field_validator

from app.dates import AppDate

CATALOG_DIR = Path(__file__).resolve().parents[2] / "data" / "catalog"

Relationship = Literal["SELF", "SPOUSE", "SON", "DAUGHTER", "FATHER", "MOTHER"]

RELATIONSHIP_COVERAGE_KEY: dict[Relationship, str] = {
    "SELF": "SELF",
    "SPOUSE": "SPOUSE",
    "SON": "CHILDREN",
    "DAUGHTER": "CHILDREN",
    "FATHER": "PARENTS",
    "MOTHER": "PARENTS",
}

RELATIONSHIP_ORDER: dict[str, int] = {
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
    policy_id: str


class EmployeeRecord(BaseModel):
    employee_id: str
    name: str
    date_of_birth: AppDate
    company_id: str
    enrolled_from: AppDate
    enrolled_to: AppDate | None = None
    # None in enrolled_to means still enrolled. A date is usually added if the
    # employee leaves the company or the employer unenrolls them from the policy.


class DependentRecord(BaseModel):
    person_id: str
    primary_employee_id: str
    name: str
    date_of_birth: AppDate
    relationship: Relationship
    active: bool = True
    covered_from: AppDate | None = None
    covered_to: AppDate | None = None

    @field_validator("relationship")
    @classmethod
    def reject_self_as_dependent(cls, value: Relationship) -> Relationship:
        if value == "SELF":
            raise ValueError
        return value


class PolicyVersionRecord(BaseModel):
    version: str
    effective_from: AppDate
    effective_to: AppDate
    file: str


class PolicyIndex(BaseModel):
    policy_id: str
    versions: list[PolicyVersionRecord]


class PolicyVersion(BaseModel):
    policy_id: str
    version: str
    effective_from: AppDate
    effective_to: AppDate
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

    def covered_relationships(self, policy_id: str) -> set[str]:
        covered: set[str] = set()
        for version in self.policies[policy_id]:
            covered.update(version.covered_relationships)
        return covered

    def version_on(self, policy_id: str, on: date) -> PolicyVersion | None:
        for version in self.policies[policy_id]:
            if version.effective_from <= on <= version.effective_to:
                return version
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


def _load_people(path: Path) -> tuple[dict[str, EmployeeRecord], dict[str, DependentRecord]]:
    raw = _read_object(path)
    employee_items = raw.get("employees")
    dependent_items = raw.get("dependents")
    if not isinstance(employee_items, list) or not isinstance(dependent_items, list):
        message = f"Catalog file must contain 'employees' and 'dependents' lists: {path}"
        raise CatalogError(message)

    employees: dict[str, EmployeeRecord] = {}
    for item in employee_items:
        record = _parse(EmployeeRecord, item, path)
        if record.employee_id in employees:
            message = f"Duplicate employee_id: {record.employee_id}"
            raise CatalogError(message)
        employees[record.employee_id] = record

    dependents: dict[str, DependentRecord] = {}
    for item in dependent_items:
        dependent_record = _parse(DependentRecord, item, path)
        if dependent_record.person_id in dependents:
            message = f"Duplicate person_id: {dependent_record.person_id}"
            raise CatalogError(message)
        dependents[dependent_record.person_id] = dependent_record

    return employees, dependents


def _load_policies(directory: Path) -> dict[str, list[PolicyVersion]]:
    policies_dir = directory / "policies"
    if not policies_dir.is_dir():
        message = f"Missing policies directory: {policies_dir}"
        raise CatalogError(message)

    policies: dict[str, list[PolicyVersion]] = {}
    for index_path in sorted(policies_dir.glob("*/index.json")):
        index = _parse(PolicyIndex, _read_json(index_path), index_path)
        if index.policy_id in policies:
            message = f"Duplicate policy_id: {index.policy_id}"
            raise CatalogError(message)
        policies[index.policy_id] = [
            _load_policy_version(index_path.parent, index.policy_id, record)
            for record in index.versions
        ]
    return policies


def _load_policy_version(
    directory: Path, policy_id: str, record: PolicyVersionRecord
) -> PolicyVersion:
    path = directory / record.file
    terms = _read_object(path)
    if terms.get("policy_id") != policy_id:
        message = f"Policy id in {path} does not match {policy_id}"
        raise CatalogError(message)

    return PolicyVersion(
        policy_id=policy_id,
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
    return tuple(str(value) for value in values)


def _validate(
    companies: dict[str, CompanyRecord],
    employees: dict[str, EmployeeRecord],
    dependents: dict[str, DependentRecord],
    policies: dict[str, list[PolicyVersion]],
) -> None:
    for employee in employees.values():
        if employee.company_id not in companies:
            message = f"Employee {employee.employee_id} references unknown company"
            raise CatalogError(message)

    for dependent in dependents.values():
        if dependent.primary_employee_id not in employees:
            message = f"Dependent {dependent.person_id} references unknown employee"
            raise CatalogError(message)

    for company in companies.values():
        if company.policy_id not in policies:
            message = f"Company {company.company_id} references unknown policy"
            raise CatalogError(message)

    for policy_id, versions in policies.items():
        _validate_versions(policy_id, versions)


def _validate_versions(policy_id: str, versions: list[PolicyVersion]) -> None:
    if not versions:
        message = f"Policy {policy_id} has no versions"
        raise CatalogError(message)

    previous: PolicyVersion | None = None
    for version in sorted(versions, key=lambda item: item.effective_from):
        if version.effective_from > version.effective_to:
            message = f"Policy {policy_id} version {version.version} ends before it starts"
            raise CatalogError(message)
        if previous is not None and version.effective_from <= previous.effective_to:
            message = (
                f"Policy {policy_id} versions {previous.version} and {version.version} overlap"
            )
            raise CatalogError(message)
        previous = version


def load_catalog(directory: Path = CATALOG_DIR) -> Catalog:
    companies = _load_companies(directory / "companies.json")
    employees, dependents = _load_people(directory / "people.json")
    policies = _load_policies(directory)
    _validate(companies, employees, dependents, policies)
    return Catalog(
        companies=companies,
        employees=employees,
        dependents=dependents,
        policies=policies,
    )
