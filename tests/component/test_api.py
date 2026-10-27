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


def test_investigation_routes_are_not_yet_claimed() -> None:
    """Milestone 1 ships no investigation endpoints, so none should answer.

    Guards against a stub route being added that returns a plausible response without
    doing anything - the kind of thing that makes a milestone look complete when it is not.
    """
    with _client() as client:
        assert client.post("/investigations").status_code == 404


@pytest.mark.requires_db
def test_healthz_against_a_live_database() -> None:
    """End-to-end check against real PostgreSQL.

    Skipped unless a database is reachable, so the default suite does not depend on
    infrastructure. Run the stack first: ``make up && make migrate``.
    """
    import sqlalchemy

    from nettrace.config import get_settings

    settings = get_settings()
    sync_url = str(settings.alembic_database_url)
    try:
        engine = sqlalchemy.create_engine(sync_url, pool_pre_ping=True)
        with engine.connect() as connection:
            connection.execute(sqlalchemy.text("SELECT 1"))
    # Broad on purpose: any failure to connect - driver, DNS, auth, refused socket -
    # means the same thing here, that there is no database to test against.
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no database reachable at {sync_url}: {exc.__class__.__name__}")

    with TestClient(create_app()) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["database"] == "up"
