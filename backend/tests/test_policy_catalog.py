import json
import shutil
from datetime import date
from pathlib import Path

import pytest

from app.policy.catalog import CATALOG_DIR, CatalogError, load_catalog


def catalog_copy(tmp_path: Path) -> Path:
    target = tmp_path / "catalog"
    shutil.copytree(CATALOG_DIR, target)
    return target


def update_json(path: Path, mutate) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_loads_supplied_catalog():
    catalog = load_catalog()

    assert "EMP001" in catalog.employees
    assert catalog.companies["TECHCORP"].policy_id == "PLUM_GHI_2024"
    assert catalog.policies["PLUM_GHI_2024"][0].content_hash


def test_parses_dd_mm_yyyy_dates():
    catalog = load_catalog()

    assert catalog.employees["EMP001"].date_of_birth == date(1985, 3, 15)


def test_rejects_iso_dates(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["employees"][0]["date_of_birth"] = "1985-03-15"

    update_json(directory / "people.json", mutate)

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
                "date_of_birth": "01-01-2000",
                "relationship": "SON",
            }
        )

    update_json(directory / "people.json", mutate)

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

    update_json(directory / "people.json", mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_overlapping_policy_versions(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["versions"][1]["effective_from"] = "2025-03-01"

    update_json(directory / "policies" / "PLUM_GHI_2024" / "index.json", mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_unknown_company_policy(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["companies"][0]["policy_id"] = "MISSING_POLICY"

    update_json(directory / "companies.json", mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)


def test_rejects_policy_id_mismatch(tmp_path: Path):
    directory = catalog_copy(tmp_path)

    def mutate(data):
        data["policy_id"] = "SOMETHING_ELSE"

    update_json(directory / "policies" / "PLUM_GHI_2024" / "v1.json", mutate)

    with pytest.raises(CatalogError):
        load_catalog(directory)
