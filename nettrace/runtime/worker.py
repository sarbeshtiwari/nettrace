"""The investigation worker.

Claims a job, runs the investigation graph against it, heartbeats while it works, and
releases the job when it finishes. If the process dies the lease lapses and another worker
picks the job up and resumes it from the last checkpoint.

**The heartbeat is a safety interlock, not a liveness ping.** It runs alongside the
investigation, and if a renewal is refused - meaning another worker already reclaimed this
job - the investigation is cancelled immediately. Continuing would put two workers inside one
investigation, each applying patches the other cannot see. The lease exists to prevent
exactly that, so losing it has to stop the work rather than merely be logged.

**Checkpointing is LangGraph's, and its schema is LangGraph's too.** The checkpoint tables
are created by the saver's own ``setup()`` rather than by an Alembic migration. That is a
deliberate boundary: the layout belongs to the library, and freezing a copy of it into this
project's migrations would mean reconciling the two on every upgrade.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import socket
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

import pandas as pd
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command

from nettrace.config import get_settings
from nettrace.context.versions import ContextService
from nettrace.db.models.agent_step import AgentStep
from nettrace.db.models.job import JobStatus
from nettrace.db.session import dispose_engine, session_scope
from nettrace.graph.fake_investigator import investigate
from nettrace.graph.orchestrator import OrchestratorDeps, build_graph
from nettrace.graph.state import InvestigationState, StepRecord, initial_state
from nettrace.llm.anthropic import build_provider
from nettrace.llm.base import LLMProvider
from nettrace.llm.fake import FakeLLM
from nettrace.runtime.leases import HEARTBEAT_INTERVAL
from nettrace.runtime.queue import (
    ClaimedJob,
    claim_next,
    finish,
    heartbeat,
    take_approval,
)
from nettrace.simulator.topology import build_topology
from nettrace.simulator.writers import read_truth
from nettrace.tools.source import FileIncidentSource

logger = logging.getLogger("nettrace.worker")

#: How long to wait before looking for work again when the queue is empty.
IDLE_POLL_SECONDS: Final = 2.0


class LeaseLostError(RuntimeError):
    """Raised when another worker reclaimed the job this worker is running."""


def worker_identity() -> str:
    """A stable-enough identifier for this worker process.

    Host and process id, so a lease in the database can be traced back to a specific process
    when two workers disagree about who owns a job.
    """
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


def build_llm_provider() -> LLMProvider:
    """Construct the configured provider.

    Selecting the fake is explicit, never a fallback. An investigation that silently ran on
    the fake because a key was missing would produce results indistinguishable from real
    ones, which is precisely the confusion the evaluation must not have.
    """
    settings = get_settings()
    if settings.llm_provider == "fake":
        logger.info("using the deterministic fake provider")
        return FakeLLM(router=investigate)
    logger.info("using the Anthropic provider")
    return build_provider(api_key=settings.anthropic_api_key)


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    """How this worker behaves."""

    worker_id: str
    #: Stop after this many jobs. ``None`` runs forever; tests set it to one.
    max_jobs: int | None = None
    idle_poll_seconds: float = IDLE_POLL_SECONDS


async def _record_steps(
    investigation_id: str,
    steps: list[StepRecord],
    *,
    starting_sequence: int,
) -> None:
    """Persist step records so the event stream and the metrics can see them.

    Written after the graph finishes rather than per step. A step's record is not needed to
    make progress - the context version is the durable artefact - so batching keeps the hot
    path out of a second table.
    """
    if not steps:
        return
    async with session_scope() as session:
        for offset, step in enumerate(steps):
            session.add(
                AgentStep(
                    investigation_id=investigation_id,
                    sequence=starting_sequence + offset,
                    agent=step["agent"],
                    status=step["status"],
                    context_version_in=step["context_version_in"],
                    context_version_out=step["context_version_out"],
                    input_tokens=step["input_tokens"],
                    output_tokens=step["output_tokens"],
                    duration_ms=step["duration_ms"],
                    detail=step["detail"],
                    diagnostics={
                        "phantom_references": step["phantom_references"],
                        "repaired": step["repaired"],
                    },
                )
            )


async def _next_step_sequence(investigation_id: str) -> int:
    """The sequence number the next recorded step should take."""
    from sqlalchemy import func, select

    async with session_scope() as session:
        result = await session.execute(
            select(func.coalesce(func.max(AgentStep.sequence), -1)).where(
                AgentStep.investigation_id == investigation_id
            )
        )
        return int(result.scalar_one()) + 1


async def _heartbeat_loop(job: ClaimedJob, config: WorkerConfig, lost: asyncio.Event) -> None:
    """Renew the lease until told to stop, or until it is refused.

    Setting *lost* rather than raising, because this runs as a sibling task: an exception
    here would be swallowed until the task is awaited, and by then the investigation would
    have carried on for however long that took.
    """
    while not lost.is_set():
        await asyncio.sleep(HEARTBEAT_INTERVAL.total_seconds())
        if lost.is_set():
            return
        async with session_scope() as session:
            renewed = await heartbeat(session, job.id, worker_id=config.worker_id)
        if not renewed:
            logger.warning(
                "worker %s lost the lease on job %s; another worker has it",
                config.worker_id,
                job.id,
            )
            lost.set()
            return


def _incident_start(incident_path: str) -> datetime:
    """Read the incident start from ground truth.

    Ground truth is harness input here, not a hint to the agents: the orchestrator needs to
    know when the fault began to score temporal correlation, and no agent ever reads this
    file. A production deployment would take the alarm's own timestamp instead.
    """
    truth = read_truth(Path(incident_path) / "truth.json")
    return pd.Timestamp(truth["incident_start"]).to_pydatetime()


async def run_job(
    job: ClaimedJob,
    config: WorkerConfig,
    provider: LLMProvider,
    checkpointer: Any,
) -> JobStatus:
    """Run one investigation to completion, a pause, or a failure.

    Returns the status the job should finish in.
    """
    async with session_scope() as session:
        investigation = await ContextService(session).get_head(job.investigation_id)
    incident_path = await _incident_path(job.investigation_id)

    deps = OrchestratorDeps(
        session_factory=session_scope,
        source=FileIncidentSource(Path(incident_path)),
        provider=provider,
        graph=build_topology(),
        incident_start=_incident_start(incident_path),
    )
    graph = build_graph(deps, checkpointer=checkpointer)

    lost = asyncio.Event()
    beating = asyncio.create_task(_heartbeat_loop(job, config, lost))
    sequence = await _next_step_sequence(job.investigation_id)

    # The thread id scopes the checkpoint to this investigation. Resuming means handing the
    # same id back, which is how a new worker picks up where a dead one stopped.
    run_config = {"configurable": {"thread_id": job.investigation_id}, "recursion_limit": 60}

    try:
        # A pending approval means this run is resuming a graph suspended on the interrupt,
        # so the decision is handed back through Command rather than starting over. Starting
        # over would re-run every agent and produce a second investigation of the same
        # incident.
        async with session_scope() as session:
            decision = await take_approval(session, job.investigation_id)

        resume_from: Command[Any] | InvestigationState
        if decision is not None:
            logger.info(
                "resuming investigation %s with approval=%s",
                job.investigation_id,
                decision.get("approved"),
            )
            resume_from = Command(resume=decision)
        else:
            resume_from = initial_state(
                investigation_id=job.investigation_id,
                incident_path=incident_path,
                trigger_alarm_id=investigation.trigger_alarm_id,
                context_version=investigation.version,
            )

        investigating = asyncio.create_task(graph.ainvoke(resume_from, config=run_config))
        watching = asyncio.create_task(lost.wait())
        done, _pending = await asyncio.wait(
            {investigating, watching}, return_when=asyncio.FIRST_COMPLETED
        )

        if watching in done and investigating not in done:
            # The lease went to another worker. Stop immediately: two workers inside one
            # investigation would each apply patches the other cannot see.
            investigating.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await investigating
            raise LeaseLostError(f"job {job.id} was reclaimed by another worker")

        final = await investigating
        await _record_steps(
            job.investigation_id, final.get("steps", []), starting_sequence=sequence
        )

        # An interrupt leaves the graph suspended rather than finished. The job pauses so a
        # human can decide, and nothing proceeds until the API resumes it.
        snapshot = await graph.aget_state(run_config)
        if snapshot.next:
            logger.info("investigation %s is awaiting approval", job.investigation_id)
            return JobStatus.AWAITING_APPROVAL

        return JobStatus.COMPLETED
    finally:
        lost.set()
        beating.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await beating


async def _incident_path(investigation_id: str) -> str:
    """Where this investigation's evidence lives."""
    from sqlalchemy import select

    from nettrace.db.models import Investigation

    async with session_scope() as session:
        result = await session.execute(
            select(Investigation.incident_path).where(Investigation.id == investigation_id)
        )
        return str(result.scalar_one())


async def work(config: WorkerConfig, stop: asyncio.Event) -> int:
    """Claim and run jobs until *stop* is set or the job limit is reached.

    Returns the number of jobs processed.
    """
    settings = get_settings()
    provider = build_llm_provider()
    processed = 0

    async with AsyncPostgresSaver.from_conn_string(
        str(settings.alembic_database_url).replace("postgresql+psycopg://", "postgresql://")
    ) as checkpointer:
        # Creates the checkpoint tables if they are absent. Idempotent, and owned by
        # LangGraph rather than by this project's migrations.
        await checkpointer.setup()
        logger.info("worker %s ready", config.worker_id)

        while not stop.is_set():
            if config.max_jobs is not None and processed >= config.max_jobs:
                return processed

            async with session_scope() as session:
                claimed = await claim_next(session, worker_id=config.worker_id)

            if claimed is None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=config.idle_poll_seconds)
                continue

            logger.info(
                "worker %s claimed job %s for investigation %s (attempt %s%s)",
                config.worker_id,
                claimed.id,
                claimed.investigation_id,
                claimed.attempts,
                ", recovered from a lapsed lease" if claimed.recovered else "",
            )

            try:
                status = await run_job(claimed, config, provider, checkpointer)
                error = None
            except LeaseLostError as exc:
                # Not a failure of the investigation. Another worker owns it now and will
                # finish it; this worker must not touch the job's status.
                logger.warning("%s", exc)
                processed += 1
                continue
            # Broad by design: whatever went wrong, the job must be marked failed with a
            # reason rather than left holding a lease that will only lapse. ruff accepts
            # the blind except because the handler logs it with logging.exception.
            except Exception as exc:
                logger.exception("investigation %s failed", claimed.investigation_id)
                status = JobStatus.FAILED
                error = f"{exc.__class__.__name__}: {exc}"

            async with session_scope() as session:
                await finish(session, claimed.id, status=status, error=error)

            logger.info(
                "worker %s finished job %s as %s", config.worker_id, claimed.id, status.value
            )
            processed += 1

    return processed


async def main() -> None:
    """Entry point: configure logging, install signal handlers, work."""
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_name in ("SIGINT", "SIGTERM"):
        received = getattr(signal, signal_name, None)
        if received is None:
            continue
        try:
            loop.add_signal_handler(received, stop.set)
        except NotImplementedError:
            # Windows does not support add_signal_handler for SIGTERM. Containers run Linux,
            # so this only affects local development on the host.
            signal.signal(received, lambda *_: stop.set())

    config = WorkerConfig(worker_id=worker_identity())
    try:
        processed = await work(config, stop)
        logger.info("worker %s stopping after %s job(s)", config.worker_id, processed)
    finally:
        await dispose_engine()


def run() -> None:
    """Start the worker on an event loop psycopg can actually use.

    LangGraph's PostgreSQL checkpointer talks through psycopg's async driver, which refuses
    to run on Windows' default ProactorEventLoop. Containers run Linux so this never bites in
    deployment, but a worker started on a Windows host would fail at the first checkpoint
    with an error that names the event loop and nothing about NetTrace.
    """
    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(main())
    else:
        asyncio.run(main())


if __name__ == "__main__":
    run()
