import hashlib
import json
import shutil
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.policy.policy_catalog import CATALOG_DIR, load_catalog
from app.policy.policy_resolution import (
    CoveredPerson,
    ResolutionError,
    ResolutionErrorCode,
    build_claim_policy_context,
    get_patient_options,
)

CATALOG = load_catalog()
TREATMENT_DATE = date(2024, 11, 1)


def patient_ids(employee_id: str) -> list[str]:
    return [person.person_id for person in get_patient_options(CATALOG, employee_id).patients]


def resolve_error(
    employee_id: str,
    treatment_date: date = TREATMENT_DATE,
    patient_id: str | None = None,
) -> ResolutionErrorCode:
    with pytest.raises(ResolutionError) as exc_info:
        build_claim_policy_context(CATALOG, employee_id, treatment_date, patient_id)
    return exc_info.value.code


def test_covered_people_lists_employee_first():
    assert patient_ids("EMP001")[0] == "EMP001"


def test_covered_person_rejects_unknown_relationship():
    with pytest.raises(ValidationError):
        CoveredPerson(
            person_id="DEP999",
            name="Example Dependent",
            relationship="COUSIN",
            kind="DEPENDENT",
            date_of_birth=date(2000, 1, 1),
            gender="OTHER",
        )


def test_covered_people_includes_spouse_and_child():
    people = get_patient_options(CATALOG, "EMP001").patients

    assert [person.person_id for person in people] == ["EMP001", "DEP001", "DEP002"]
    assert [person.relationship for person in people] == ["SELF", "SPOUSE", "SON"]


def test_covered_people_includes_covered_parent():
    assert patient_ids("EMP003") == ["EMP003", "DEP003"]


def test_covered_people_excludes_uncovered_parent():
    assert "DEP104" not in patient_ids("EMP101")


def test_covered_people_excludes_inactive_dependent():
    assert "DEP105" not in patient_ids("EMP101")


def test_covered_people_orders_spouse_before_children():
    assert patient_ids("EMP101") == ["EMP101", "DEP101", "DEP102", "DEP103"]


def test_covered_people_returns_self_when_no_dependents():
    assert patient_ids("EMP102") == ["EMP102"]


def test_covered_people_rejects_unknown_employee():
    with pytest.raises(ResolutionError) as exc_info:
        get_patient_options(CATALOG, "EMP999")

    assert exc_info.value.code is ResolutionErrorCode.EMPLOYEE_NOT_FOUND


def test_resolve_defaults_patient_to_employee():
    resolved = build_claim_policy_context(CATALOG, "EMP001", TREATMENT_DATE)

    assert resolved.patient.person_id == "EMP001"
    assert resolved.patient.kind == "EMPLOYEE"
    assert resolved.patient.gender == "MALE"


def test_resolve_accepts_spouse():
    resolved = build_claim_policy_context(CATALOG, "EMP001", TREATMENT_DATE, "DEP001")

    assert resolved.patient.person_id == "DEP001"
    assert resolved.patient.relationship == "SPOUSE"


def test_resolve_accepts_child():
    resolved = build_claim_policy_context(CATALOG, "EMP001", TREATMENT_DATE, "DEP002")

    assert resolved.patient.person_id == "DEP002"
    assert resolved.patient.relationship == "SON"


def test_resolve_rejects_other_employees_dependent():
    code = resolve_error("EMP001", patient_id="DEP101")

    assert code is ResolutionErrorCode.PATIENT_NOT_ELIGIBLE


def test_resolve_rejects_unknown_patient():
    code = resolve_error("EMP001", patient_id="DEP999")

    assert code is ResolutionErrorCode.PATIENT_NOT_ELIGIBLE


def test_resolve_rejects_inactive_dependent():
    code = resolve_error("EMP101", patient_id="DEP105")

    assert code is ResolutionErrorCode.PATIENT_NOT_ELIGIBLE


def test_resolve_rejects_uncovered_relationship():
    code = resolve_error("EMP101", patient_id="DEP104")

    assert code is ResolutionErrorCode.PATIENT_NOT_ELIGIBLE


def test_resolve_rejects_dependent_before_coverage_start():
    code = resolve_error("EMP010", treatment_date=date(2024, 10, 31), patient_id="DEP006")

    assert code is ResolutionErrorCode.PATIENT_NOT_ELIGIBLE


def test_resolve_accepts_dependent_on_coverage_start():
    resolved = build_claim_policy_context(CATALOG, "EMP010", date(2024, 11, 1), "DEP006")

    assert resolved.patient.person_id == "DEP006"


def test_resolve_rejects_unknown_employee():
    assert resolve_error("EMP999") is ResolutionErrorCode.EMPLOYEE_NOT_FOUND


def test_resolve_rejects_date_before_enrollment():
    code = resolve_error("EMP102", treatment_date=date(2024, 5, 31))

    assert code is ResolutionErrorCode.EMPLOYEE_NOT_ENROLLED


def test_resolve_accepts_enrollment_start_date():
    resolved = build_claim_policy_context(CATALOG, "EMP102", date(2024, 6, 1))

    assert resolved.policy_id == "PLUM_GHI_PREMIUM_2024"


def test_resolve_rejects_date_before_policy_start():
    code = resolve_error("EMP001", treatment_date=date(2024, 3, 31))

    assert code is ResolutionErrorCode.EMPLOYEE_NOT_ENROLLED


def test_resolve_rejects_date_after_policy():
    code = resolve_error("EMP001", treatment_date=date(2026, 4, 1))

    assert code is ResolutionErrorCode.TREATMENT_DATE_OUTSIDE_COVERAGE


@pytest.mark.parametrize(
    ("treatment_date", "version"),
    [
        (date(2025, 3, 31), "2024-04_2025-03_e0"),
        (date(2025, 4, 1), "2025-04_2026-03_e0"),
    ],
)
def test_resolve_pins_version_at_boundary(treatment_date: date, version: str):
    assert build_claim_policy_context(CATALOG, "EMP001", treatment_date).version == version


def test_resolve_selects_policy_from_employee_company():
    resolved = build_claim_policy_context(CATALOG, "EMP101", TREATMENT_DATE)

    assert resolved.policy_id == "PLUM_GHI_PREMIUM_2024"


def test_resolve_includes_company_id():
    resolved = build_claim_policy_context(CATALOG, "EMP001", TREATMENT_DATE)

    assert resolved.company_id == "TECHCORP"


def test_resolve_hash_matches_policy_file_bytes():
    resolved = build_claim_policy_context(CATALOG, "EMP001", TREATMENT_DATE)
    path = (
        CATALOG_DIR
        / "companies"
        / "TECHCORP"
        / "policies"
        / "2024-04_2025-03_e0.json"
    )

    assert resolved.content_hash == hashlib.sha256(path.read_bytes()).hexdigest()


def test_inactive_company_is_kept_for_history_but_rejects_new_lookups(tmp_path: Path):
    directory = tmp_path / "catalog"
    shutil.copytree(CATALOG_DIR, directory)
    path = directory / "companies.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["companies"][1]["active"] = False
    path.write_text(json.dumps(data), encoding="utf-8")
    catalog = load_catalog(directory)

    assert catalog.get_version("INITECH", "2024-04_2025-03_e0") is not None

    with pytest.raises(ResolutionError) as options_error:
        get_patient_options(catalog, "EMP101")
    assert options_error.value.code is ResolutionErrorCode.COMPANY_INACTIVE

    with pytest.raises(ResolutionError) as context_error:
        build_claim_policy_context(catalog, "EMP101", TREATMENT_DATE)
    assert context_error.value.code is ResolutionErrorCode.COMPANY_INACTIVE
