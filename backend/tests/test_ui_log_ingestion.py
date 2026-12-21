"""Global "accept UI logs" switch (system_settings.accept_ui_logs).

Runs without a database: the DB, auth and flag lookups are overridden.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_domain_or_api_key_auth
from app.api.routes import recorder
from app.core.security import get_current_active_user
from app.database import get_db
from app.main import create_app
from app.models import UserRole
from app.services import system_settings

SESSION_ID = "00000000-0000-0000-0000-000000000000"


class _NoDB:
    def __getattr__(self, name):
        raise AssertionError("database must not be used while ingestion is closed")


class _FakeDB:
    """Just enough of a Session for system_settings (get/add/commit/refresh)."""

    def __init__(self):
        self.rows = {}

    def get(self, model, key):
        return self.rows.get(key)

    def add(self, row):
        self.rows[row.key] = row

    def commit(self):
        pass

    def refresh(self, row):
        pass


@pytest.fixture(autouse=True)
def _fresh_cache():
    system_settings.clear_cache()
    yield
    system_settings.clear_cache()


@pytest.mark.parametrize("surface", ["ingest", "full"])
def test_closed_ingestion_discards_events_without_error(surface, monkeypatch):
    """Closed: 200 with accepted=false, never an error, nothing stored.

    The snippet re-queues batches on non-2xx responses, so an error here would
    make every recording browser retry for as long as ingestion stays closed.
    """
    monkeypatch.setattr(recorder, "ui_logs_accepted", lambda db: False)
    app = create_app(surface)
    app.dependency_overrides[get_domain_or_api_key_auth] = lambda: (SESSION_ID, "api_key")
    app.dependency_overrides[get_db] = lambda: _NoDB()
    client = TestClient(app)

    batch = {"events": [
        {"sequence": i, "timestamp": "2026-12-21T10:00:00Z", "event_type": "click"}
        for i in range(3)
    ]}
    response = client.post(f"/api/v1/recorder/sessions/{SESSION_ID}/events", json=batch)

    assert response.status_code == 200
    assert response.json() == {
        "recorded": 0,
        "accepted": False,
        "discarded": 3,
        "message": "UI log ingestion is currently disabled; events were discarded.",
    }
    assert response.headers.get("access-control-allow-origin") == "*"



@pytest.mark.parametrize("surface", ["ingest", "full"])
def test_closed_ingestion_creates_no_session(surface, monkeypatch):
    """Closed: start answers 200 with session_id=null, so no empty sessions."""
    monkeypatch.setattr(recorder, "ui_logs_accepted", lambda db: False)
    app = create_app(surface)
    app.dependency_overrides[get_domain_or_api_key_auth] = lambda: (SESSION_ID, "api_key")
    app.dependency_overrides[get_db] = lambda: _NoDB()
    client = TestClient(app)

    response = client.post("/api/v1/recorder/sessions", json={"name": "rec", "url": "https://example.com"})

    assert response.status_code == 200
    assert response.json() == {
        "session_id": None,
        "name": "rec",
        "status": "ingestion_closed",
        "accepted": False,
        "message": "UI log ingestion is currently disabled; no recording session was created.",
    }
    assert response.headers.get("access-control-allow-origin") == "*"

def test_flag_defaults_on_and_follows_stored_value():
    db = _FakeDB()
    assert system_settings.ui_logs_accepted(db) is True

    system_settings.set_setting(db, system_settings.ACCEPT_UI_LOGS, False, None)
    assert system_settings.ui_logs_accepted(db) is False


def test_flag_cache_expires(monkeypatch):
    db = _FakeDB()
    clock = [1000.0]
    monkeypatch.setattr(system_settings.time, "monotonic", lambda: clock[0])
    assert system_settings.ui_logs_accepted(db) is True

    # Another pod closes ingestion: this pod's cache still says open...
    db.rows[system_settings.ACCEPT_UI_LOGS] = SimpleNamespace(value=False)
    assert system_settings.ui_logs_accepted(db) is True
    # ...until the TTL passes.
    clock[0] += system_settings.CACHE_TTL_SECONDS + 0.1
    assert system_settings.ui_logs_accepted(db) is False


def _user(role):
    return SimpleNamespace(id=uuid4(), role=role, is_active=True, name="Tester", email="t@example.com")


def test_ingestion_toggle_is_admin_only():
    app = create_app("full")
    app.dependency_overrides[get_db] = lambda: _FakeDB()
    app.dependency_overrides[get_current_active_user] = lambda: _user(UserRole.user)
    client = TestClient(app)

    assert client.get("/api/v1/settings/ingestion").json()["accept_ui_logs"] is True
    assert client.put("/api/v1/settings/ingestion", json={"accept_ui_logs": False}).status_code == 403


def test_admin_can_close_and_reopen_ingestion():
    db = _FakeDB()
    admin = _user(UserRole.admin)
    app = create_app("full")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_active_user] = lambda: admin
    client = TestClient(app)

    closed = client.put("/api/v1/settings/ingestion", json={"accept_ui_logs": False})
    assert closed.status_code == 200
    assert closed.json()["accept_ui_logs"] is False
    assert system_settings.ui_logs_accepted(db) is False

    reopened = client.put("/api/v1/settings/ingestion", json={"accept_ui_logs": True})
    assert reopened.json()["accept_ui_logs"] is True
    assert system_settings.ui_logs_accepted(db) is True


def test_ingest_app_does_not_expose_the_toggle():
    client = TestClient(create_app("ingest"))
    assert client.put("/api/v1/settings/ingestion", json={"accept_ui_logs": True}).status_code == 404
