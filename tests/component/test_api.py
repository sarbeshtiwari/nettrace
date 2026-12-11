"""API surface tests.

The health check is tested both ways round. A health endpoint is only useful if it can
actually report failure, and one that returns ``ok`` unconditionally is worse than none at
all: it tells an orchestrator to keep routing traffic to a process that cannot serve it.

The database is faked here through dependency override rather than required to be live.
Tests that need real PostgreSQL are marked ``requires_db`` and kept separate, so the suite
still runs usefully without a container.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from nettrace.api.app import create_app
from nettrace.db.session import get_session


class _StubSession:
    """Minimal stand-in for an AsyncSession that records or refuses execution."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.statements: list[str] = []

    async def execute(self, statement: object) -> None:
        if self.fail:
            raise OperationalError("SELECT 1", None, Exception("connection refused"))
        self.statements.append(str(statement))


def _client(*, database_fails: bool = False) -> TestClient:
    app = create_app()

    async def override() -> AsyncIterator[_StubSession]:
        yield _StubSession(fail=database_fails)

    app.dependency_overrides[get_session] = override
    return TestClient(app)


def test_healthz_reports_ok_when_the_database_answers() -> None:
    with _client() as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "up", "detail": None}


def test_healthz_reports_degraded_when_the_database_is_unreachable() -> None:
    """The endpoint must be capable of failing, not merely of passing."""
    with _client(database_fails=True) as client:
        response = client.get("/healthz")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["database"] == "down"
    assert body["detail"] == "OperationalError"


def test_the_openapi_schema_is_generated() -> None:
    with _client() as client:
        schema = client.get("/openapi.json").json()
    assert schema["info"]["title"] == "NetTrace"
    assert "/healthz" in schema["paths"]


def test_creating_an_investigation_requires_an_idempotency_key() -> None:
    """The caller is usually an alarm pipeline that retries on any ambiguous response.

    Without a key, a retry would open a second investigation of the same incident. This
    replaces a milestone 1 test that asserted the route did not exist yet.
    """
    with _client() as client:
        missing_body = client.post("/investigations")
        assert missing_body.status_code == 422, "the body is required"

        no_key = client.post(
            "/investigations",
            json={"incident_path": "x", "trigger_alarm_id": "alm-1"},
        )
    assert no_key.status_code == 400
    assert "Idempotency-Key" in no_key.json()["detail"]


@pytest.mark.requires_db
def test_healthz_against_a_live_database(require_database: None) -> None:
    """End-to-end check against real PostgreSQL.

    Skipped unless a migrated database is reachable, so the default suite does not depend
    on infrastructure. Run the stack first: ``make up && make migrate``.

    Reachability comes from the shared ``require_database`` fixture rather than a private
    probe. The earlier private version created a sync engine and never disposed it, and the
    resulting ResourceWarning failed whichever unrelated test later triggered the garbage
    collector.
    """
    with TestClient(create_app()) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["database"] == "up"
