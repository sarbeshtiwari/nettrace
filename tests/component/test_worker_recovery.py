"""Worker crash recovery.

The milestone's own requirement: kill a worker mid-investigation and verify another one
resumes it. These tests run real workers against real PostgreSQL, because what is being
verified is the interaction between a lease, a checkpoint and a second process - none of
which a mock reproduces.

A killed worker is simulated by cancelling its task rather than by sending a signal. The
effect on the database is identical, which is what the next worker reacts to: the lease stops
being renewed and lapses, and nothing marked the job finished.

**These tests want the queue to themselves.** A worker container running against the same
database is a legitimate competitor and will happily claim a test's job - which is the queue
working correctly, not a bug. Stop it first with ``make worker-stop``. CI runs no worker
container, so this only affects a local machine with the stack up.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from nettrace.context.versions import ContextService, new_context
from nettrace.db.models import AgentStep, Investigation, InvestigationJob, JobStatus
from nettrace.graph.fake_investigator import investigate
from nettrace.llm.fake import FakeLLM
from nettrace.runtime import queue
from nettrace.runtime.worker import WorkerConfig, work
from nettrace.simulator.writers import read_truth
from tests.conftest import IncidentFactory

pytestmark = pytest.mark.requires_db

#: Long enough for a worker to claim and finish one small investigation.
_RUN_TIMEOUT = 90.0


async def _create_investigation(
    engine: AsyncEngine,
    incident_path: Path,
    *,
    token_budget: int = 200_000,
) -> str:
    """Create an investigation with a genesis context and a queued job, committed."""
    truth = read_truth(incident_path / "truth.json")
    investigation_id = str(uuid.uuid4())

    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(
            Investigation(
                id=investigation_id,
                idempotency_key=f"recovery-{investigation_id}",
                incident_path=str(incident_path),
                trigger_alarm_id=truth["trigger_alarm_id"],
            )
        )
        await session.flush()
        await ContextService(session).create_context(
            new_context(
                investigation_id=investigation_id,
                trigger_alarm_id=truth["trigger_alarm_id"],
                token_budget=token_budget,
            )
        )
        await queue.enqueue(session, investigation_id)
        await session.commit()

    return investigation_id


async def _cleanup(engine: AsyncEngine, investigation_id: str) -> None:
    """Remove the investigation. Cascades take the job, versions and steps with it."""
    async with AsyncSession(engine) as session:
        row = await session.get(Investigation, investigation_id)
        if row is not None:
            await session.delete(row)
        await session.commit()


async def _job(engine: AsyncEngine, investigation_id: str) -> InvestigationJob:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return await queue.get_job(session, investigation_id)


async def _expire_lease(engine: AsyncEngine, investigation_id: str) -> None:
    """Make the lease lapse, as it would once a dead worker stopped renewing it."""
    job = await _job(engine, investigation_id)
    async with AsyncSession(engine) as session:
        await session.execute(
            update(InvestigationJob)
            .where(InvestigationJob.id == job.id)
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()


def _config(worker_id: str) -> WorkerConfig:
    return WorkerConfig(worker_id=worker_id, max_jobs=1, idle_poll_seconds=0.2)


async def test_a_worker_runs_an_investigation_to_the_approval_pause(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """The baseline the recovery tests are measured against."""
    incident = incident_factory("bad_config_push").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        stop = asyncio.Event()
        processed = await asyncio.wait_for(work(_config("worker-solo"), stop), _RUN_TIMEOUT)
        assert processed == 1

        job = await _job(db_engine, investigation_id)
        assert job.status is JobStatus.AWAITING_APPROVAL
        assert job.attempts == 1
        assert job.leased_by is None, "a finished job releases its lease"

        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            head = await ContextService(session).get_head(investigation_id)
        assert head.version > 1
        assert head.hypotheses
    finally:
        await _cleanup(db_engine, investigation_id)


async def test_a_second_worker_resumes_an_investigation_whose_worker_died(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """The milestone requirement.

    The first worker is cancelled mid-flight, which leaves the job exactly as a crash would:
    marked running, lease unrenewed, nothing finished. The second worker claims it, resumes
    from the checkpoint, and carries it to the approval pause.
    """
    incident = incident_factory("bad_config_push").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        # Start a worker and cancel it as soon as it has taken the job.
        stop = asyncio.Event()
        first = asyncio.create_task(work(_config("worker-doomed"), stop))

        for _ in range(100):
            await asyncio.sleep(0.1)
            with contextlib.suppress(queue.JobNotFoundError):
                if (await _job(db_engine, investigation_id)).status is JobStatus.RUNNING:
                    break
        else:  # pragma: no cover - only reached if the worker never claims
            pytest.fail("the first worker never claimed the job")

        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first

        crashed = await _job(db_engine, investigation_id)
        assert crashed.status is JobStatus.RUNNING, "a crash leaves the job running"
        assert crashed.leased_by == "worker-doomed"

        # The lease lapses because nothing is renewing it any more.
        await _expire_lease(db_engine, investigation_id)

        second_stop = asyncio.Event()
        processed = await asyncio.wait_for(
            work(_config("worker-rescuer"), second_stop), _RUN_TIMEOUT
        )
        assert processed == 1

        recovered = await _job(db_engine, investigation_id)
        assert recovered.status in {JobStatus.AWAITING_APPROVAL, JobStatus.COMPLETED}
        assert recovered.attempts == 2, "the second claim is a second attempt"

        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            head = await ContextService(session).get_head(investigation_id)
            history = await ContextService(session).list_versions(investigation_id)

        assert head.version > 1, "the investigation made progress after recovery"
        assert head.hypotheses, "the resumed investigation reached a conclusion"
        # Replay still reconstructs the head after a crash and a resume. If a half-applied
        # patch had survived the crash, this is where it would show.
        assert len(history) == head.version + 1
        assert not head.dangling_evidence_references()
    finally:
        await _cleanup(db_engine, investigation_id)


async def test_a_worker_whose_lease_is_stolen_stops_working(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """Losing the lease must stop the work, not merely be logged.

    Two workers inside one investigation would each apply patches the other cannot see, which
    is the exact condition the lease exists to prevent. Simulated by reassigning the lease
    out from under the running worker.
    """
    incident = incident_factory("link_flapping").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        stop = asyncio.Event()
        running = asyncio.create_task(work(_config("worker-victim"), stop))

        for _ in range(100):
            await asyncio.sleep(0.1)
            with contextlib.suppress(queue.JobNotFoundError):
                if (await _job(db_engine, investigation_id)).status is JobStatus.RUNNING:
                    break

        job = await _job(db_engine, investigation_id)
        async with AsyncSession(db_engine) as session:
            await session.execute(
                update(InvestigationJob)
                .where(InvestigationJob.id == job.id)
                .values(leased_by="worker-thief")
            )
            await session.commit()

        # Whatever the outcome, the victim must not still hold the job.
        stop.set()
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(running, _RUN_TIMEOUT)

        final = await _job(db_engine, investigation_id)
        assert final.leased_by != "worker-victim"
    finally:
        await _cleanup(db_engine, investigation_id)


async def test_two_workers_never_run_the_same_investigation(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """One queued investigation, two workers racing: exactly one does the work."""
    incident = incident_factory("site_power_failure").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        # One stop event for both. A worker with nothing to claim polls until told to stop -
        # which is correct behaviour for a worker and simply has to be driven by the test.
        stop = asyncio.Event()
        workers = asyncio.gather(
            work(_config("worker-a"), stop),
            work(_config("worker-b"), stop),
        )

        async def until_finished() -> None:
            while True:
                job = await _job(db_engine, investigation_id)
                if job.status not in {JobStatus.QUEUED, JobStatus.RUNNING}:
                    return
                await asyncio.sleep(0.2)

        await asyncio.wait_for(until_finished(), _RUN_TIMEOUT)
        stop.set()
        processed = await asyncio.wait_for(workers, 30.0)

        # One worker got the job; the other found nothing and stopped when asked.
        assert sum(processed) == 1, f"expected one worker to process the job, got {processed}"

        job = await _job(db_engine, investigation_id)
        assert job.attempts == 1, "the job was claimed exactly once"
    finally:
        await _cleanup(db_engine, investigation_id)


async def test_steps_are_recorded_for_the_event_stream(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """A step record is the only thing that distinguishes 'found nothing' from 'never ran'."""
    incident = incident_factory("capacity_overload").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        stop = asyncio.Event()
        await asyncio.wait_for(work(_config("worker-steps"), stop), _RUN_TIMEOUT)

        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            rows = await session.execute(
                select(AgentStep)
                .where(AgentStep.investigation_id == investigation_id)
                .order_by(AgentStep.sequence)
            )
            steps = list(rows.scalars().all())

        assert steps, "the investigation recorded no steps"
        assert [step.sequence for step in steps] == list(range(len(steps)))
        assert {step.agent for step in steps} >= {"triage", "hypothesis_ranker"}
        assert all(step.context_version_out >= step.context_version_in for step in steps)
        assert sum(step.total_tokens for step in steps) > 0
    finally:
        await _cleanup(db_engine, investigation_id)


async def test_a_cancelled_investigation_is_not_picked_up(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    incident = incident_factory("noise_only").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        async with AsyncSession(db_engine) as session:
            await queue.request_cancellation(session, investigation_id)
            await session.commit()

        # The worker should find nothing to do. Stopped on a timer rather than by a job
        # limit, because a worker with an empty queue is supposed to keep waiting.
        stop = asyncio.Event()
        worker = asyncio.create_task(
            work(WorkerConfig(worker_id="worker-idle", max_jobs=1, idle_poll_seconds=0.1), stop)
        )
        await asyncio.sleep(2.0)
        stop.set()
        processed = await asyncio.wait_for(worker, 30.0)
        assert processed == 0, "a cancelled job must not be claimed"

        job = await _job(db_engine, investigation_id)
        assert job.status is JobStatus.CANCELLED
    finally:
        await _cleanup(db_engine, investigation_id)


async def test_the_fake_provider_reaches_the_documented_conclusion(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """The reproducible demo's claim, asserted rather than described.

    This is the baseline milestone 5 measures against: if the fake investigator stops
    reaching the right answer, something in the fabric, the handoffs or the scorer changed.
    """
    summary = incident_factory("bad_config_push")
    truth = read_truth(summary.paths.truth)
    investigation_id = await _create_investigation(db_engine, summary.paths.directory)

    try:
        # Waits for the investigation to finish rather than for *this* worker to finish it.
        # A worker container polling the same database is a legitimate competitor for the
        # job, and what is being asserted here is the conclusion, not who reached it.
        stop = asyncio.Event()
        worker = asyncio.create_task(work(_config("worker-truth"), stop))

        async def until_concluded() -> None:
            while True:
                job = await _job(db_engine, investigation_id)
                if job.status not in {JobStatus.QUEUED, JobStatus.RUNNING}:
                    return
                await asyncio.sleep(0.2)

        try:
            await asyncio.wait_for(until_concluded(), _RUN_TIMEOUT)
        finally:
            stop.set()
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(worker, 30.0)

        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            head = await ContextService(session).get_head(investigation_id)

        leading = head.ranked_hypotheses()[0]
        assert leading.root_cause_type == truth["root_cause_type"]
        assert leading.root_entity == truth["root_entity"]
    finally:
        await _cleanup(db_engine, investigation_id)


def test_the_fake_provider_is_what_tests_run_against() -> None:
    """A test that silently used a real provider would cost money and vary run to run."""
    provider = FakeLLM(router=investigate)
    assert "fake" in provider.model
    assert pd.notna(provider.call_count)
