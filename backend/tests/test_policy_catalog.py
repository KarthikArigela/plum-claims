import hashlib
import json
import shutil
from datetime import date
from pathlib import Path

import pytest

from app.policy.policy_catalog import CATALOG_DIR, CatalogError, load_catalog

TECHCORP = "TECHCORP"
INITECH = "INITECH"
TECHCORP_V1 = "2024-04_2025-03_e0"
TECHCORP_V2 = "2025-04_2026-03_e0"
INITECH_V1 = "2024-04_2025-03_e0"


def catalog_copy(tmp_path: Path) -> Path:
    target = tmp_path / "catalog"
    shutil.copytree(CATALOG_DIR, target)
    return target


def update_json(path: Path, mutate) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def people_path(directory: Path, company_id: str) -> Path:
    return directory / "companies" / company_id / "people.json"


def policy_index_path(directory: Path, company_id: str) -> Path:
    return directory / "companies" / company_id / "policies" / "index.json"


def policy_terms_path(directory: Path, company_id: str, version: str) -> Path:
    return directory / "companies" / company_id / "policies" / f"{version}.json"


def test_loads_supplied_catalog():
    catalog = load_catalog()

    assert "EMP001" in catalog.employees
    assert catalog.employees["EMP001"].gender == "MALE"
    assert catalog.companies["TECHCORP"].active is True
    assert catalog.policies["TECHCORP"][0].policy_id == "PLUM_GHI_2024"
    assert catalog.policies["TECHCORP"][0].content_hash


def test_parses_iso_dates():
    catalog = load_catalog()

    assert catalog.employees["EMP001"].date_of_birth == date(1985, 3, 15)


def test_rejects_dd_mm_yyyy_dates(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["employees"][0]["date_of_birth"] = "15-03-1985"

    update_json(people_path(directory, TECHCORP), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


@pytest.mark.parametrize("gender", ["M", "F", "male", "UNKNOWN"])
def test_rejects_invalid_gender(tmp_path: Path, gender: str):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["employees"][0]["gender"] = gender

    update_json(people_path(directory, TECHCORP), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_dangling_dependent(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["dependents"].append(
            {
                "person_id": "DEP999",
                "primary_employee_id": "EMP999",
                "name": "Ghost Person",
                "date_of_birth": "2000-01-01",
                "gender": "OTHER",
                "relationship": "SON",
            }
        )

    update_json(people_path(directory, TECHCORP), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


@pytest.mark.parametrize(
    "relationship",
    ["CHILD", "CHILDREN", "PARENT", "PARENTS", "SELF", "COUSIN"],
)
def test_rejects_non_specific_dependent_relationship(tmp_path: Path, relationship: str):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["dependents"][0]["relationship"] = relationship

    update_json(people_path(directory, TECHCORP), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_employee_from_another_company(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["employees"][0]["company_id"] = INITECH

    update_json(people_path(directory, TECHCORP), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_duplicate_employee_across_company_files(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["employees"].append(
            {
                "employee_id": "EMP001",
                "name": "Duplicate Employee",
                "date_of_birth": "1990-01-01",
                "gender": "OTHER",
                "company_id": INITECH,
                "enrolled_from": "2024-04-01",
                "enrolled_to": None,
            }
        )

    update_json(people_path(directory, INITECH), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_duplicate_person_across_company_files(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["dependents"].append(
            {
                "person_id": "DEP001",
                "primary_employee_id": "EMP101",
                "name": "Duplicate Person",
                "date_of_birth": "1990-01-01",
                "gender": "OTHER",
                "relationship": "SPOUSE",
            }
        )

    update_json(people_path(directory, INITECH), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_overlapping_policy_versions(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["versions"][1]["effective_from"] = "2025-03-01"

    update_json(policy_index_path(directory, TECHCORP), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_inverted_enrollment_window(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["employees"][0]["enrolled_to"] = "2024-03-31"

    update_json(people_path(directory, TECHCORP), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_inverted_coverage_window(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["dependents"][-1]["covered_to"] = "2024-10-31"

    update_json(people_path(directory, TECHCORP), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


@pytest.mark.parametrize(
    "relationships",
    [
        ["SELF", "SPOUSE", "COUSINS"],
        ["SELF", "SPOUSE", "SPOUSE"],
    ],
)
def test_rejects_invalid_covered_relationships(
    tmp_path: Path, relationships: list[str]
):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["coverage"]["family_floater"]["covered_relationships"] = relationships

    update_json(policy_terms_path(directory, TECHCORP, TECHCORP_V1), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_unknown_catalog_attribute(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["employees"][0]["enrolled_form"] = "2024-04-01"

    update_json(people_path(directory, TECHCORP), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_duplicate_version_label_within_company(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["versions"][1]["version"] = TECHCORP_V1
        data["versions"][1]["file"] = f"{TECHCORP_V1}.json"

    update_json(policy_index_path(directory, TECHCORP), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_version_file_name_mismatch(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["versions"][0]["file"] = f"{TECHCORP_V2}.json"

    update_json(policy_index_path(directory, TECHCORP), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_policy_index_company_mismatch(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["company_id"] = TECHCORP

    update_json(policy_index_path(directory, INITECH), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_policy_id_mismatch(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["policy_id"] = "SOMETHING_ELSE"

    update_json(policy_terms_path(directory, TECHCORP, TECHCORP_V1), mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_company_without_folder(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["companies"].append(
            {"company_id": "GHOST", "name": "Ghost Ltd", "active": True}
        )

    update_json(directory / "companies.json", mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_folder_without_company(tmp_path: Path):
    directory = catalog_copy(tmp_path)
    (directory / "companies" / "GHOST").mkdir()

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_get_version_returns_historical_version_and_hash():
    catalog = load_catalog()
    stored = catalog.get_version(TECHCORP, TECHCORP_V1)
    path = policy_terms_path(CATALOG_DIR, TECHCORP, TECHCORP_V1)

    assert stored is not None
    assert stored.policy_id == "PLUM_GHI_2024"
    assert stored.content_hash == hashlib.sha256(path.read_bytes()).hexdigest()
    assert catalog.get_version(TECHCORP, "2099-01_2099-12_e0") is None
    assert catalog.get_version(INITECH, TECHCORP_V2) is None


def test_get_version_hash_detects_modified_terms(tmp_path: Path):
    original = load_catalog().get_version(TECHCORP, TECHCORP_V1)
    assert original is not None
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["policy_name"] = "Modified Terms"

    update_json(policy_terms_path(directory, TECHCORP, TECHCORP_V1), mutate)
    reloaded = load_catalog(directory).get_version(TECHCORP, TECHCORP_V1)
    path = policy_terms_path(directory, TECHCORP, TECHCORP_V1)

    assert reloaded is not None
    assert reloaded.content_hash != original.content_hash
    assert reloaded.content_hash == hashlib.sha256(path.read_bytes()).hexdigest()


def test_same_policy_sku_resolves_per_company(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def rename_index(data):
        data["versions"][0]["policy_id"] = "PLUM_GHI_2024"

    def rename_terms(data):
        data["policy_id"] = "PLUM_GHI_2024"

    update_json(policy_index_path(directory, INITECH), rename_index)
    update_json(policy_terms_path(directory, INITECH, INITECH_V1), rename_terms)
    catalog = load_catalog(directory)

    tech = catalog.get_version(TECHCORP, TECHCORP_V1)
    initech = catalog.get_version(INITECH, INITECH_V1)

    assert tech is not None and initech is not None
    assert tech.policy_id == initech.policy_id == "PLUM_GHI_2024"
    assert tech.company_id == TECHCORP
    assert initech.company_id == INITECH
    assert tech.content_hash != initech.content_hash
    assert catalog.get_version(INITECH, TECHCORP_V2) is None
    assert catalog.version_on(INITECH, date(2025, 5, 1)) is None
