"""The investigation endpoints against real PostgreSQL.

Idempotency, approval gating and cancellation are database guarantees rather than
application logic, so they are tested through the API against a real server. A mocked
session would let a check-then-insert pass while the concurrent case it exists to handle
still failed.

These tests drive the app over an ASGI transport rather than through the synchronous
``TestClient``. ``TestClient`` runs the application on its own event loop in a worker thread,
which means the asyncpg connections a request opens belong to a different loop than the ones
the assertions read from - and SQLAlchemy fails with "attached to a different loop" from
somewhere unrelated to what is being tested. One loop for the request and the assertion is
the only arrangement that works.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from nettrace.api.app import create_app
from nettrace.db.models import Investigation, InvestigationJob, JobStatus
from nettrace.db.session import get_session
from nettrace.runtime import queue
from nettrace.runtime.leases import lease_deadline

pytestmark = pytest.mark.requires_db

INCIDENT = "nettrace/simulator/data/incidents/bad_config_push-42"
TRIGGER = "alm-820b12557cbb"


@pytest_asyncio.fixture
async def client(db_engine: AsyncEngine) -> AsyncIterator[httpx.AsyncClient]:
    """An API client whose requests commit against the test engine."""
    app = create_app()

    async def override() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_session] = override

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://nettrace.test"
    ) as test_client:
        yield test_client


@pytest_asyncio.fixture
async def created(
    client: httpx.AsyncClient, db_engine: AsyncEngine
) -> AsyncIterator[dict[str, str]]:
    """One investigation created through the API, removed afterwards."""
    key = f"api-{uuid.uuid4()}"
    response = await client.post(
        "/investigations",
        headers={"Idempotency-Key": key},
        json={"incident_path": INCIDENT, "trigger_alarm_id": TRIGGER},
    )
    assert response.status_code == 202, response.text
    investigation_id = response.json()["id"]

    try:
        yield {"id": investigation_id, "key": key}
    finally:
        async with AsyncSession(db_engine) as session:
            row = await session.get(Investigation, investigation_id)
            if row is not None:
                await session.delete(row)
            await session.commit()


async def _job_status(engine: AsyncEngine, investigation_id: str) -> JobStatus:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return (await queue.get_job(session, investigation_id)).status


async def _pause_for_approval(engine: AsyncEngine, investigation_id: str) -> None:
    """Put the job where a real interrupt would leave it."""
    async with AsyncSession(engine) as session:
        job = await queue.get_job(session, investigation_id)
        await queue.finish(session, job.id, status=JobStatus.AWAITING_APPROVAL)
        await session.commit()


# --- creation and idempotency ---------------------------------------------------------


async def test_creating_an_investigation_queues_it(
    created: dict[str, str], client: httpx.AsyncClient
) -> None:
    """202, not 201: the investigation is queued, not performed."""
    response = await client.get(f"/investigations/{created['id']}")

    body = response.json()
    assert body["status"] == "triaging", "the genesis context starts in triage"
    assert body["job_status"] == "queued"
    assert body["context_version"] == 0
    assert body["trigger_alarm_id"] == TRIGGER


async def test_the_same_idempotency_key_returns_the_same_investigation(
    client: httpx.AsyncClient, created: dict[str, str]
) -> None:
    """A retrying alarm pipeline must not open a second investigation."""
    again = await client.post(
        "/investigations",
        headers={"Idempotency-Key": created["key"]},
        json={"incident_path": INCIDENT, "trigger_alarm_id": TRIGGER},
    )

    assert again.status_code == 200, "a repeat is not a creation"
    assert again.json()["id"] == created["id"]


async def test_a_different_key_creates_a_different_investigation(
    client: httpx.AsyncClient, created: dict[str, str], db_engine: AsyncEngine
) -> None:
    second = await client.post(
        "/investigations",
        headers={"Idempotency-Key": f"api-{uuid.uuid4()}"},
        json={"incident_path": INCIDENT, "trigger_alarm_id": TRIGGER},
    )

    assert second.status_code == 202
    assert second.json()["id"] != created["id"]

    async with AsyncSession(db_engine) as session:
        row = await session.get(Investigation, second.json()["id"])
        if row is not None:
            await session.delete(row)
        await session.commit()


async def test_creation_without_a_key_is_refused(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/investigations", json={"incident_path": INCIDENT, "trigger_alarm_id": TRIGGER}
    )
    assert response.status_code == 400
    assert "Idempotency-Key" in response.json()["detail"]


# --- reading -------------------------------------------------------------------------


async def test_an_unknown_investigation_is_a_404(client: httpx.AsyncClient) -> None:
    assert (await client.get("/investigations/does-not-exist")).status_code == 404
    assert (await client.get("/investigations/does-not-exist/context")).status_code == 404


async def test_the_genesis_context_is_readable_immediately(
    client: httpx.AsyncClient, created: dict[str, str]
) -> None:
    response = await client.get(f"/investigations/{created['id']}/context")

    assert response.status_code == 200
    body = response.json()
    assert body["version"] == 0
    assert body["evidence_count"] == 0
    assert body["hypotheses"] == []
    assert body["remaining_token_budget"] > 0


async def test_asking_for_a_version_that_does_not_exist_is_a_404(
    client: httpx.AsyncClient, created: dict[str, str]
) -> None:
    response = await client.get(f"/investigations/{created['id']}/context?version=99")
    assert response.status_code == 404


async def test_the_diff_endpoint_answers_for_a_fresh_investigation(
    client: httpx.AsyncClient, created: dict[str, str]
) -> None:
    response = await client.get(f"/investigations/{created['id']}/context/diff?from=0&to=0")

    assert response.status_code == 200
    body = response.json()
    assert body["from_version"] == 0
    assert body["to_version"] == 0
    assert body["summary"] == "no changes"


# --- approval gating -------------------------------------------------------------------


async def test_approving_an_investigation_that_is_not_waiting_is_a_conflict(
    client: httpx.AsyncClient, created: dict[str, str]
) -> None:
    """Approval is only meaningful for an investigation paused on the interrupt.

    Accepting it at any other time would let a human "approve" remediation that had never
    been proposed.
    """
    response = await client.post(
        f"/investigations/{created['id']}/approve", json={"approved": True}
    )

    assert response.status_code == 409
    assert "not awaiting approval" in response.json()["detail"]


async def test_approving_a_paused_investigation_records_and_requeues_it(
    client: httpx.AsyncClient, created: dict[str, str], db_engine: AsyncEngine
) -> None:
    await _pause_for_approval(db_engine, created["id"])

    response = await client.post(
        f"/investigations/{created['id']}/approve",
        json={"approved": True, "note": "verified by on-call"},
    )

    assert response.status_code == 202
    assert response.json()["approved"] is True

    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        decision = (
            await session.execute(
                select(InvestigationJob.approval_decision).where(
                    InvestigationJob.investigation_id == created["id"]
                )
            )
        ).scalar_one()

    assert decision is not None
    assert decision["approved"] is True
    assert decision["note"] == "verified by on-call"
    assert await _job_status(db_engine, created["id"]) is JobStatus.QUEUED


async def test_a_rejection_is_recorded_as_a_decision_too(
    client: httpx.AsyncClient, created: dict[str, str], db_engine: AsyncEngine
) -> None:
    """Declining is a decision the graph has to see, not an absence of one."""
    await _pause_for_approval(db_engine, created["id"])

    response = await client.post(
        f"/investigations/{created['id']}/approve",
        json={"approved": False, "note": "not during the change freeze"},
    )
    assert response.status_code == 202
    assert response.json()["approved"] is False

    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        decision = (
            await session.execute(
                select(InvestigationJob.approval_decision).where(
                    InvestigationJob.investigation_id == created["id"]
                )
            )
        ).scalar_one()
    assert decision is not None
    assert decision["approved"] is False


# --- cancellation and resume ---------------------------------------------------------------


async def test_cancelling_a_queued_investigation(
    client: httpx.AsyncClient, created: dict[str, str], db_engine: AsyncEngine
) -> None:
    response = await client.post(f"/investigations/{created['id']}/cancel")

    assert response.status_code == 202
    assert response.json()["cancelled"] is True
    assert await _job_status(db_engine, created["id"]) is JobStatus.CANCELLED


async def test_cancelling_twice_reports_that_nothing_changed(
    client: httpx.AsyncClient, created: dict[str, str]
) -> None:
    await client.post(f"/investigations/{created['id']}/cancel")
    again = await client.post(f"/investigations/{created['id']}/cancel")

    assert again.status_code == 202
    assert again.json()["cancelled"] is False
    assert "already finished" in again.json()["detail"]


async def test_resuming_a_cancelled_investigation_requeues_it(
    client: httpx.AsyncClient, created: dict[str, str], db_engine: AsyncEngine
) -> None:
    await client.post(f"/investigations/{created['id']}/cancel")

    response = await client.post(f"/investigations/{created['id']}/resume")

    assert response.status_code == 202
    assert response.json()["resumed"] is True
    assert await _job_status(db_engine, created["id"]) is JobStatus.QUEUED


async def test_resuming_a_running_investigation_is_a_conflict(
    client: httpx.AsyncClient, created: dict[str, str], db_engine: AsyncEngine
) -> None:
    """Requeueing a running job would let a second worker claim it alongside the first."""
    # The job is set to running directly rather than through claim_next, which deliberately
    # takes *the next available* job - with any other queued work present that is somebody
    # else's, and the test would then assert against a job it never touched.
    async with AsyncSession(db_engine) as session:
        job = await queue.get_job(session, created["id"])
        await session.execute(
            update(InvestigationJob)
            .where(InvestigationJob.id == job.id)
            .values(
                status=JobStatus.RUNNING,
                leased_by="worker-api-test",
                lease_expires_at=lease_deadline(),
            )
        )
        await session.commit()

    response = await client.post(f"/investigations/{created['id']}/resume")

    assert response.status_code == 409
    assert "already running" in response.json()["detail"]


# --- the event stream ---------------------------------------------------------------------


async def test_the_event_stream_reports_a_finished_investigation(
    client: httpx.AsyncClient, created: dict[str, str]
) -> None:
    """The stream opens and closes on a terminal job rather than hanging.

    Read against a cancelled job so there is a terminal state to report at once; waiting for
    a real investigation would make this a worker test rather than a route test.
    """
    await client.post(f"/investigations/{created['id']}/cancel")

    payload = ""
    async with client.stream("GET", f"/investigations/{created['id']}/events") as stream:
        assert stream.status_code == 200
        assert stream.headers["content-type"].startswith("text/event-stream")
        async for chunk in stream.aiter_text():
            payload += chunk
            if "investigation_finished" in payload:
                break

    assert "investigation_finished" in payload
    assert "cancelled" in payload


async def test_the_event_stream_for_an_unknown_investigation_is_a_404(
    client: httpx.AsyncClient,
) -> None:
    assert (await client.get("/investigations/nope/events")).status_code == 404
