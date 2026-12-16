"""Failure injection against a real investigation.

The milestone's requirement is not "the reliability helpers work in isolation" - that is
``tests/unit/test_reliability.py`` - but "an investigation survives these failures and says
what it lost". So each test here injects one failure into a genuine run against PostgreSQL
and asserts on what the investigation *concluded and recorded*, not on what was called.

The failures injected are the ones that actually happen:

* a tool source that hangs
* a provider returning 503, then recovering
* a provider that never recovers
* a saturated concurrency limit
* a full queue
* a context patch that loses its race

Worker termination is covered in ``test_worker_recovery.py``, and duplicate submissions in
``test_investigation_api.py``; both are failure injection too, and repeating them here would
be two tests asserting the same thing.

**These tests want the queue to themselves.** Stop a local worker container with
``make worker-stop`` first; CI runs none.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Collection, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

import networkx as nx
import pandas as pd
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from nettrace.context.patches import ContextPatch
from nettrace.context.schemas import InvestigationStatus
from nettrace.context.versions import ContextService, new_context
from nettrace.db.models import Investigation
from nettrace.db.session import session_scope
from nettrace.graph.agents.base import AgentDeps, AgentStatus
from nettrace.graph.agents.schemas import AnalystOutput
from nettrace.graph.fake_investigator import investigate
from nettrace.graph.orchestrator import OrchestratorDeps, apply_with_rebase, build_graph
from nettrace.graph.state import initial_state
from nettrace.llm.fake import FakeBehaviour, FakeLLM, overloaded
from nettrace.runtime import queue
from nettrace.runtime.retries import RetryPolicy
from nettrace.runtime.semaphores import ConcurrencyLimits, Limiter
from nettrace.runtime.timeouts import Timeouts, WallClock
from nettrace.simulator.records import Alarm, ConfigChange, LogRecord
from nettrace.simulator.topology import build_topology
from nettrace.simulator.writers import read_truth
from nettrace.tools.source import FileIncidentSource, IncidentSource, Runbook
from tests.conftest import IncidentFactory

pytestmark = pytest.mark.requires_db

#: Generous: a chaos run retries, and a retry sleeps.
_RUN_TIMEOUT = 120.0

T = TypeVar("T")


class SlowSource:
    """An :class:`IncidentSource` whose KPI reads never return.

    Delegates everything else, so only the one source under test is affected and the
    investigation still has something to reason about - which is the situation being
    simulated: one provider is down, not the whole data platform.
    """

    def __init__(self, inner: IncidentSource, *, delay: float = 30.0) -> None:
        self._inner = inner
        self._delay = delay

    async def fetch_alarms(
        self,
        *,
        entities: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[Alarm]:
        return await self._inner.fetch_alarms(entities=entities, since=since, until=until)

    async def fetch_logs(
        self,
        *,
        entities: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[LogRecord]:
        return await self._inner.fetch_logs(entities=entities, since=since, until=until)

    async def fetch_config_changes(
        self,
        *,
        entities: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[ConfigChange]:
        return await self._inner.fetch_config_changes(entities=entities, since=since, until=until)

    async def fetch_kpis(
        self,
        *,
        entities: Collection[str] | None = None,
        metrics: Collection[Any] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> pd.DataFrame:
        await asyncio.sleep(self._delay)
        raise AssertionError("the KPI read should have timed out")  # pragma: no cover

    async def fetch_topology(self) -> nx.DiGraph:
        return await self._inner.fetch_topology()

    async def fetch_runbooks(self) -> Sequence[Runbook]:
        return await self._inner.fetch_runbooks()


async def _create_investigation(engine: AsyncEngine, incident_path: Path) -> str:
    """An investigation with a genesis context, committed and ready to run."""
    truth = read_truth(incident_path / "truth.json")
    investigation_id = str(uuid.uuid4())

    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(
            Investigation(
                id=investigation_id,
                idempotency_key=f"chaos-{investigation_id}",
                incident_path=str(incident_path),
                trigger_alarm_id=truth["trigger_alarm_id"],
            )
        )
        await session.flush()
        await ContextService(session).create_context(
            new_context(
                investigation_id=investigation_id,
                trigger_alarm_id=truth["trigger_alarm_id"],
                token_budget=200_000,
            )
        )
        await session.commit()

    return investigation_id


async def _cleanup(engine: AsyncEngine, investigation_id: str) -> None:
    async with AsyncSession(engine) as session:
        row = await session.get(Investigation, investigation_id)
        if row is not None:
            await session.delete(row)
        await session.commit()


def _deps(incident_path: Path, **overrides: Any) -> OrchestratorDeps:
    """Orchestrator dependencies for a chaos run.

    Defaults to the deterministic provider and the real file source; each test replaces the
    one piece it is breaking.
    """
    truth = read_truth(incident_path / "truth.json")
    settings: dict[str, Any] = {
        "session_factory": session_scope,
        "source": FileIncidentSource(incident_path),
        "provider": FakeLLM(router=investigate),
        "graph": build_topology(),
        "incident_start": pd.Timestamp(truth["incident_start"]).to_pydatetime(),
        # Retries must not actually sleep for seconds in a test, but they must still happen:
        # the attempt count is what is being asserted, not the wall time.
        "retry_policy": RetryPolicy(max_attempts=3, base_delay=0.01, max_delay=0.02),
    }
    settings.update(overrides)
    return OrchestratorDeps(**settings)


async def _run(deps: OrchestratorDeps, investigation_id: str, incident_path: Path) -> Any:
    """Run the graph to its first stop, with no checkpointer.

    No checkpointer because these tests never resume - they assert on the context and the
    steps, both of which are in PostgreSQL either way. Resume behaviour has its own tests.
    """
    graph = build_graph(deps, checkpointer=None)
    truth = read_truth(incident_path / "truth.json")
    return await asyncio.wait_for(
        graph.ainvoke(
            initial_state(
                investigation_id=investigation_id,
                incident_path=str(incident_path),
                trigger_alarm_id=truth["trigger_alarm_id"],
            ),
            config={"recursion_limit": 60},
        ),
        _RUN_TIMEOUT,
    )


def _step(final: Any, agent: str) -> dict[str, Any]:
    return next(step for step in final["steps"] if step["agent"] == agent)


# --- a tool that hangs -------------------------------------------------------------------


async def test_a_hanging_tool_leaves_a_recorded_gap_rather_than_a_hung_investigation(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """The failure this is really about is silent absence.

    An investigation whose KPI query hung and returned nothing would conclude from the
    alarms alone, at full confidence, having never noticed that a whole source was missing.
    The timeout converts that into evidence saying the source could not be read - which the
    analyst can see, the report can admit to, and an operator can act on.
    """
    incident = incident_factory("capacity_overload").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        deps = _deps(
            incident,
            source=SlowSource(FileIncidentSource(incident)),
            timeouts=Timeouts(tool=0.2),
        )
        final = await _run(deps, investigation_id, incident)

        kpi_step = _step(final, "kpi_analyst")
        assert kpi_step["status"] == AgentStatus.MISSING_DATA.value
        assert "timed out" in (kpi_step["detail"] or "")

        # The other analysts are untouched: one source failing must not fail the rest.
        assert _step(final, "alarm_analyst")["status"] == AgentStatus.OK.value

        # And the gap is in the context, not only in the step log, because that is where the
        # next agent reads from.
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            head = await ContextService(session).get_head(investigation_id)
        unavailable = [
            item for item in head.all_evidence().values() if "could not be read" in item.summary
        ]
        assert unavailable, "the unreadable source left no evidence behind"
        assert all(item.confidence <= 0.5 for item in unavailable)

        # The investigation still reaches a conclusion rather than dying.
        assert final["status"] in {
            InvestigationStatus.AWAITING_APPROVAL.value,
            InvestigationStatus.COMPLETED.value,
            InvestigationStatus.CANCELLED.value,
        }
    finally:
        await _cleanup(db_engine, investigation_id)


# --- a provider that fails ----------------------------------------------------------------


async def test_a_provider_returning_503_is_retried_and_the_step_records_the_retries(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """Two failures then success. The step must show it cost three attempts.

    A step that routinely succeeds on its third attempt is working and wasteful, and the
    only way that is ever visible is if the retry count survives into the record.
    """
    incident = incident_factory("link_flapping").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        behaviour = FakeBehaviour(error=overloaded(), fail_times=2)
        provider = FakeLLM(router=investigate, behaviours={"log_analyst": behaviour})
        final = await _run(_deps(incident, provider=provider), investigation_id, incident)

        log_step = _step(final, "log_analyst")
        assert log_step["status"] == AgentStatus.OK.value, "the retries should have recovered"
        assert log_step["retries"] == 2
        assert behaviour.invocations == 3
    finally:
        await _cleanup(db_engine, investigation_id)


async def test_a_provider_that_never_recovers_degrades_one_agent_and_not_the_run(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """A missing log analyst makes a report thinner; a crashed investigation produces none.

    The conclusion still has to be reached from the remaining three analysts, and the step
    record has to say which one was lost - otherwise the report silently overclaims its
    evidence base.
    """
    incident = incident_factory("site_power_failure").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        provider = FakeLLM(
            router=investigate,
            behaviours={"log_analyst": FakeBehaviour(error=overloaded())},
        )
        final = await _run(_deps(incident, provider=provider), investigation_id, incident)

        log_step = _step(final, "log_analyst")
        assert log_step["status"] == AgentStatus.PROVIDER_ERROR.value
        assert log_step["retries"] == 2, "every attempt should have been used"
        assert (
            log_step["context_version_out"] > log_step["context_version_in"]
        ), "a failed agent still records what it collected, so the gap is visible"

        # The investigation concluded anyway, from the analysts that did answer.
        assert final["root_cause_type"]
        assert _step(final, "hypothesis_ranker")["status"] == AgentStatus.OK.value
    finally:
        await _cleanup(db_engine, investigation_id)


async def test_malformed_output_is_repaired_rather_than_failing_the_step(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """Prose where JSON was asked for. One repair attempt, then the step proceeds."""
    incident = incident_factory("bad_config_push").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        provider = FakeLLM(
            router=investigate,
            behaviours={"config_analyst": FakeBehaviour(malformed_once=True)},
        )
        final = await _run(_deps(incident, provider=provider), investigation_id, incident)

        config_step = _step(final, "config_analyst")
        assert config_step["status"] == AgentStatus.OK.value
        assert config_step["repaired"] is True
        # A repair is not a retry: the retry policy must not have fired for malformed output,
        # because a model that misunderstood the task returns the same wrong shape again.
        assert config_step["retries"] == 0
    finally:
        await _cleanup(db_engine, investigation_id)


# --- saturation ---------------------------------------------------------------------------


async def test_a_saturated_provider_limit_is_reported_rather_than_waited_on(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """One slot, held by someone else, and an acquire deadline of 50ms.

    Without the deadline this is a hang: the investigation does not fail, it spends its
    wall-clock budget queueing. With it, the agents that cannot get a slot report a provider
    error and the investigation still concludes.
    """
    incident = incident_factory("expired_certificate").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    limits = ConcurrencyLimits(llm=Limiter("llm", limit=1, acquire_timeout=0.05))

    async def occupy() -> None:
        async with limits.llm.hold():
            await asyncio.sleep(3.0)

    holder = asyncio.create_task(occupy())
    await asyncio.sleep(0.05)

    try:
        final = await _run(_deps(incident, limits=limits), investigation_id, incident)

        statuses = {step["agent"]: step["status"] for step in final["steps"]}
        assert (
            AgentStatus.PROVIDER_ERROR.value in statuses.values()
        ), "no agent was refused a slot, so the limit was not actually saturated"
        assert limits.llm.rejections > 0
        # It still finished. A capacity problem degrades an investigation; it does not
        # abandon one.
        assert "hypothesis_ranker" in statuses
    finally:
        holder.cancel()
        with pytest.raises(asyncio.CancelledError):
            await holder
        await _cleanup(db_engine, investigation_id)


async def test_a_spent_wall_clock_budget_stops_the_investigation_between_steps(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """Per-operation timeouts cannot catch this.

    Seven agents each finishing just inside their own limit, three rounds deep, is a
    perfectly healthy-looking investigation that took twenty minutes. The budget is what
    makes "this is taking too long" a decision the system makes.
    """
    from nettrace.runtime.timeouts import InvestigationTimeoutError

    incident = incident_factory("noise_only").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        clock = WallClock(investigation_id, budget_seconds=0.0)
        with pytest.raises(InvestigationTimeoutError):
            await _run(_deps(incident, clock=clock), investigation_id, incident)

        # Stopped cleanly between steps: the context is still at a coherent version rather
        # than mid-patch.
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            head = await ContextService(session).get_head(investigation_id)
        assert head.version == 0
    finally:
        await _cleanup(db_engine, investigation_id)


# --- backpressure ---------------------------------------------------------------------------


async def test_a_full_queue_refuses_new_work_instead_of_accepting_it(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """Accepting unbounded work is how a backlog becomes an outage.

    The refusal carries how long to wait, so a client can retry sensibly rather than
    immediately - which would make the backlog worse.
    """
    incident = incident_factory("noise_only").paths.directory
    first = await _create_investigation(db_engine, incident)
    second = await _create_investigation(db_engine, incident)

    try:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            await queue.enqueue(session, first)
            await session.commit()

        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            with pytest.raises(queue.QueueFullError) as caught:
                await queue.enqueue(session, second, max_depth=1)
            await session.rollback()

        assert caught.value.retry_after_seconds > 0
        assert "1" in str(caught.value)
    finally:
        await _cleanup(db_engine, first)
        await _cleanup(db_engine, second)


# --- contention -------------------------------------------------------------------------


async def test_a_patch_that_loses_its_race_is_rebased_and_applied(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """Built against v1, applied after somebody else took v1.

    This is what happens to three of the four analysts on every single investigation, so it
    has to be ordinary rather than exceptional. The losing patch keeps its content and only
    its declared parent moves.
    """
    incident = incident_factory("bad_config_push").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        deps = _deps(incident)

        # The winner moves the head to v1.
        await apply_with_rebase(
            deps,
            ContextPatch(
                investigation_id=investigation_id,
                parent_version=0,
                author="winner",
                add_scope_entities=("site:BLR-014",),
            ),
        )

        # The loser was built against v0 and is applied afterwards.
        updated = await apply_with_rebase(
            deps,
            ContextPatch(
                investigation_id=investigation_id,
                parent_version=0,
                author="loser",
                add_scope_entities=("cell:BLR-0142",),
            ),
        )

        assert updated.version == 2
        assert set(updated.scope_entities) == {"site:BLR-014", "cell:BLR-0142"}
    finally:
        await _cleanup(db_engine, investigation_id)


async def test_concurrent_writers_all_land_and_none_is_lost(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """Eight writers, all built against v0, applied at once.

    This is the property the whole versioning scheme exists for. Every patch must end up in
    the history exactly once, and the versions must be a contiguous sequence - a gap would
    mean a patch was applied and lost, and a duplicate would mean two writers believed they
    owned the same version.

    Eight rather than four, so the contention genuinely exceeds the four analysts the
    production path produces.
    """
    incident = incident_factory("bad_config_push").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        deps = _deps(incident)
        writers = 8

        async def write(index: int) -> int:
            updated = await apply_with_rebase(
                deps,
                ContextPatch(
                    investigation_id=investigation_id,
                    parent_version=0,
                    author=f"writer-{index}",
                    add_scope_entities=(f"cell:BLR-{index:04d}",),
                ),
            )
            return updated.version

        versions = await asyncio.gather(*(write(index) for index in range(writers)))

        assert sorted(versions) == list(
            range(1, writers + 1)
        ), "versions must be contiguous and unique; a gap is a lost patch"

        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            stored = await ContextService(session).list_versions(investigation_id)
        authors = {version.author_agent for version in stored}
        assert {f"writer-{index}" for index in range(writers)} <= authors
    finally:
        await _cleanup(db_engine, investigation_id)


async def test_a_patch_declaring_a_parent_that_never_existed_is_rebased_not_rejected(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """Rebasing is content-preserving, so even a nonsense parent version recovers.

    Worth stating explicitly because it bounds what the parent version is *for*: it detects
    that the head moved, it is not an authorisation check. The protection against a genuinely
    conflicting write is the composite primary key, not this field.
    """
    incident = incident_factory("bad_config_push").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        updated = await apply_with_rebase(
            _deps(incident),
            ContextPatch(
                investigation_id=investigation_id,
                parent_version=99,
                author="confused",
                add_scope_entities=("site:BLR-014",),
            ),
        )
        assert updated.version == 1
        assert "site:BLR-014" in updated.scope_entities
    finally:
        await _cleanup(db_engine, investigation_id)


# --- the shape of a degraded result -------------------------------------------------------


async def test_an_analyst_with_no_evidence_produces_a_patch_rather_than_nothing(
    db_engine: AsyncEngine, incident_factory: IncidentFactory
) -> None:
    """Even a completely failed collection must advance the context.

    If a failed analyst produced no version at all, the step history and the context fabric
    would disagree about how many agents ran, and replay would reconstruct a run that never
    happened.
    """
    incident = incident_factory("capacity_overload").paths.directory
    investigation_id = await _create_investigation(db_engine, incident)

    try:
        deps = _deps(
            incident,
            source=SlowSource(FileIncidentSource(incident)),
            timeouts=Timeouts(tool=0.1),
        )
        final = await _run(deps, investigation_id, incident)

        kpi_step = _step(final, "kpi_analyst")
        assert kpi_step["context_version_out"] > kpi_step["context_version_in"]

        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            versions = await ContextService(session).list_versions(investigation_id)
        authors = [version.author_agent for version in versions]
        assert "kpi_analyst" in authors
    finally:
        await _cleanup(db_engine, investigation_id)


def test_the_analyst_output_schema_tolerates_an_empty_finding() -> None:
    """A degraded analyst has to be able to say "nothing" in the schema's own terms.

    If the schema forced a finding, a model with no evidence would invent one - which is the
    failure mode every other guard here exists to prevent, arriving through validation.
    """
    output = AnalystOutput(
        assessment="no evidence was available for this source",
        hypotheses=[],
        relevant_evidence_ids=[],
        open_questions=[],
        found_nothing=True,
    )
    assert output.hypotheses == []
    # An explicit "nothing here" rather than silence, because silence is ambiguous: it reads
    # the same as an analyst that never ran.
    assert output.found_nothing


def test_agent_deps_are_bounded_even_when_constructed_without_a_budget(
    incident_factory: IncidentFactory,
) -> None:
    """A default-constructed AgentDeps must still be bounded, not unbounded.

    Defaults matter here: an agent built in a test or a script without explicit timeouts
    should behave like production rather than like a system with no limits at all.
    """
    incident = incident_factory("noise_only").paths.directory
    truth = read_truth(incident / "truth.json")
    deps = AgentDeps(
        source=FileIncidentSource(incident),
        provider=FakeLLM(router=investigate),
        graph=build_topology(),
        incident_start=pd.Timestamp(truth["incident_start"]).to_pydatetime(),
    )

    assert deps.timeouts.tool > 0
    assert deps.limits.llm.limit > 0
    # With no clock, a requested timeout passes through unchanged rather than becoming zero.
    assert deps.bounded(30.0) == 30.0
