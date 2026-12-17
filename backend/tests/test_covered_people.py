from http import HTTPStatus

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_covered_people_endpoint():
    response = client.get("/employees/EMP001/covered-people")

    assert response.status_code == HTTPStatus.OK
    body = response.json()
    assert body["employee"]["person_id"] == "EMP001"
    assert body["employee"]["date_of_birth"] == "1985-03-15"
    assert body["employee"]["gender"] == "MALE"
    assert [person["person_id"] for person in body["patients"]] == [
        "EMP001",
        "DEP001",
        "DEP002",
    ]
    assert [person["relationship"] for person in body["patients"]] == [
        "SELF",
        "SPOUSE",
        "SON",
    ]
    assert all("relationship_detail" not in person for person in body["patients"])


def test_covered_people_endpoint_rejects_unknown_employee():
    response = client.get("/employees/EMP999/covered-people")

    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.json()["detail"]["code"] == "EMPLOYEE_NOT_FOUND"
