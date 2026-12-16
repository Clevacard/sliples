"""The public (ingest) app must expose event collection and nothing else.

The public route forwards to a deployment running API_SURFACE=ingest. Session
listing, session contents, streaming and every other admin endpoint live only on
the full app, which is reachable over the VPN-only route. These tests fail if an
admin route leaks onto the ingest surface.
"""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

# Everything the public ingest app may serve. Health is included for pod
# probes; the public route only forwards /api/v1/recorder, so it stays internal.
# This set is asserted against the OpenAPI schema, which only ever describes
# routes; OPTIONS preflights for these paths are answered by
# PublicCORSMiddleware before routing, so they are asserted by request below.
INGEST_ALLOWED = {
    ("GET", "/api/v1/health"),
    ("GET", "/api/v1/recorder/snippet.js"),
    ("POST", "/api/v1/recorder/sessions"),
    ("POST", "/api/v1/recorder/sessions/{session_id}/events"),
    ("POST", "/api/v1/recorder/sessions/{session_id}/stop"),
}

SESSION_ID = "00000000-0000-0000-0000-000000000000"

# Paths the middleware must answer CORS preflight for, without auth.
INGEST_PREFLIGHT_PATHS = [
    "/api/v1/recorder/snippet.js",
    "/api/v1/recorder/sessions",
    f"/api/v1/recorder/sessions/{SESSION_ID}/events",
    f"/api/v1/recorder/sessions/{SESSION_ID}/stop",
]


def _routes(app):
    """(METHOD, path) for every HTTP endpoint, from the generated OpenAPI schema.

    The schema is built from all mounted routers whatever FastAPI's internal
    route representation (newer releases keep included routers lazily in
    app.routes), and it is generated even when openapi_url is disabled. Routes
    hidden from the schema (docs, websockets) are covered by the request tests.
    """
    return {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    }


@pytest.fixture(scope="module")
def ingest_client():
    return TestClient(create_app("ingest"))


def test_ingest_surface_is_exactly_event_collection():
    assert _routes(create_app("ingest")) == INGEST_ALLOWED


def test_full_surface_includes_event_collection():
    assert INGEST_ALLOWED <= _routes(create_app("full"))


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/api/v1/recorder/sessions"),
        ("GET", f"/api/v1/recorder/sessions/{SESSION_ID}"),
        ("GET", f"/api/v1/recorder/sessions/{SESSION_ID}/events"),
        ("PATCH", f"/api/v1/recorder/sessions/{SESSION_ID}"),
        ("DELETE", f"/api/v1/recorder/sessions/{SESSION_ID}"),
    ],
)
def test_ingest_rejects_session_reads_and_edits(ingest_client, method, path):
    # Same path as a collection endpoint (or under one), wrong method: 405, no handler runs.
    assert ingest_client.request(method, path).status_code in (404, 405)


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/api/v1/recorder/sessions/export"),
        ("GET", "/api/v1/stream/sessions"),
        ("GET", "/api/v1/stream/stats"),
        ("GET", "/api/v1/projects"),
        ("GET", "/api/v1/auth/me"),
        ("GET", "/api/v1/recorder/ignored-domains"),
        ("GET", "/api/v1/openapi.json"),
        ("GET", "/api/v1/docs"),
        ("GET", "/openapi.json"),
        ("GET", "/docs"),
        ("GET", "/"),
    ],
)
def test_ingest_has_no_admin_or_docs_routes(ingest_client, method, path):
    assert ingest_client.request(method, path).status_code in (404, 405)


@pytest.mark.parametrize("path", INGEST_PREFLIGHT_PATHS)
def test_ingest_answers_cors_preflight_without_auth(ingest_client, path):
    response = ingest_client.options(path)
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "*"
    assert "X-API-Key" in response.headers["access-control-allow-headers"]


def test_unknown_surface_is_rejected():
    with pytest.raises(ValueError):
        create_app("public")


@pytest.mark.parametrize(
    "path",
    [
        f"/api/v1/stream/sessions/{SESSION_ID}/ws",
        f"/api/v1/ws/playback/{SESSION_ID}",
    ],
)
def test_ingest_has_no_admin_websockets(ingest_client, path):
    with pytest.raises(Exception):
        with ingest_client.websocket_connect(path):
            pass
