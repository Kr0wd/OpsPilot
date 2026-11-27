import uuid

from sqlalchemy import select

from app.db import get_session
from app.models import AuditLog

VALID = {"title": "Checkout 5xx spike", "service": "payments", "severity": "high"}


def test_health_liveness(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_ready_ok(client):
    r = client.get("/health/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "up"}


def test_ready_reports_503_when_db_down(client):
    class Broken:
        def execute(self, *a, **k):
            raise RuntimeError("db down")

    client.app.dependency_overrides[get_session] = lambda: Broken()
    r = client.get("/health/ready")
    assert r.status_code == 503
    assert r.json()["database"] == "down"


def test_create_and_get_incident(client):
    created = client.post("/incidents", json=VALID)
    assert created.status_code == 201
    body = created.json()
    assert body["status"] == "open"
    assert body["description"] == ""

    fetched = client.get(f"/incidents/{body['id']}")
    assert fetched.status_code == 200
    # created_at is excluded: SQLite (test DB) drops tzinfo on readback, PostgreSQL does not.
    assert {k: v for k, v in fetched.json().items() if k != "created_at"} == {
        k: v for k, v in body.items() if k != "created_at"
    }


def test_list_incidents_newest_first(client):
    first = client.post("/incidents", json={**VALID, "title": "first"}).json()
    second = client.post("/incidents", json={**VALID, "title": "second"}).json()
    ids = [i["id"] for i in client.get("/incidents").json()]
    assert ids == [second["id"], first["id"]]


def test_get_unknown_incident_404(client):
    assert client.get(f"/incidents/{uuid.uuid4()}").status_code == 404


def test_get_malformed_id_422(client):
    assert client.get("/incidents/not-a-uuid").status_code == 422


def test_create_rejects_invalid_input(client):
    assert client.post("/incidents", json={**VALID, "severity": "meh"}).status_code == 422
    assert client.post("/incidents", json={**VALID, "title": ""}).status_code == 422
    assert client.post("/incidents", json={"title": "x"}).status_code == 422


def test_create_writes_audit_entry(client, db):
    incident_id = client.post("/incidents", json=VALID).json()["id"]
    entries = db.scalars(select(AuditLog)).all()
    assert len(entries) == 1
    assert entries[0].event == "incident.created"
    assert str(entries[0].entity_id) == incident_id
