"""Runs one golden case and grades what it produced.

The investigation runs through the **real graph** - the same orchestrator, the same agents,
the same context service against the same PostgreSQL - because an evaluation of a
reimplementation measures the reimplementation. What it skips is the queue, the worker and
the API: those are covered by their own tests, they add a claim-and-lease round trip per case,
and a worker container running against the same database would compete for the harness's jobs.

Each case gets its own investigation row and its own context, and deletes them afterwards. An
evaluation that left rows behind would slowly change the conditions of its own later runs.

**The harness reads ``truth.json``; the investigation never does.** The two pieces of ground
truth that cross the line are the trigger alarm id and the incident start - and both are
legitimately harness input rather than hints. A real operator's investigation also begins from
a specific alarm at a known time; what it does not get is the answer.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from nettrace.config import get_settings
from nettrace.context.schemas import InvestigationContext
from nettrace.context.versions import ContextService, new_context
from nettrace.db.models import AgentStep, Investigation
from nettrace.db.session import session_scope
from nettrace.eval.dataset import GoldenCase
from nettrace.eval.metrics import (
    ConclusionGrade,
    ContextGrade,
    CostGrade,
    grade_conclusion,
    grade_context,
)
from nettrace.graph.fake_investigator import investigate
from nettrace.graph.orchestrator import OrchestratorDeps, build_graph
from nettrace.graph.scoring import Ranking, ScoringThresholds, rank_hypotheses
from nettrace.graph.state import StepRecord, initial_state
from nettrace.llm.anthropic import build_provider
from nettrace.llm.base import LLMProvider
from nettrace.llm.fake import FakeLLM
from nettrace.simulator.topology import build_topology
from nettrace.tools.source import FileIncidentSource

logger = logging.getLogger(__name__)

#: Token allowance per investigation in the harness. Generous, because a case that fails by
#: running out of budget would be measuring the budget rather than the investigation.
EVAL_TOKEN_BUDGET = 200_000


@dataclass(frozen=True, slots=True)
class CaseResult:
    """Everything measured about one investigated case."""

    case: GoldenCase
    conclusion: ConclusionGrade
    context: ContextGrade
    cost: CostGrade
    #: Set when the investigation could not be completed at all. Reported rather than
    #: dropped: a dataset that silently loses its failures reports accuracy over the subset
    #: that happened to work.
    error: str | None = None

    @property
    def name(self) -> str:
        return self.case.name


def build_llm_provider(provider_name: str) -> LLMProvider:
    """Construct the provider the evaluation runs against.

    Selecting the fake is explicit and reported in the results, never a fallback. A run that
    silently used the fake because a key was missing would produce numbers indistinguishable
    from real ones - which is the single most important thing this report must not do.
    """
    settings = get_settings()
    if provider_name == "fake":
        return FakeLLM(router=investigate)
    return build_provider(api_key=settings.anthropic_api_key)


async def _create_investigation(case: GoldenCase) -> str:
    """Insert the investigation row and its genesis context."""
    investigation_id = str(uuid.uuid4())
    async with session_scope() as session:
        session.add(
            Investigation(
                id=investigation_id,
                idempotency_key=f"eval-{investigation_id}",
                incident_path=str(case.directory),
                trigger_alarm_id=case.truth.trigger_alarm_id,
            )
        )
        await session.flush()
        await ContextService(session).create_context(
            new_context(
                investigation_id=investigation_id,
                trigger_alarm_id=case.truth.trigger_alarm_id,
                token_budget=EVAL_TOKEN_BUDGET,
            )
        )
    return investigation_id


async def _delete_investigation(investigation_id: str) -> None:
    """Remove the row. Cascades take the context versions and steps with it."""
    async with session_scope() as session:
        row = await session.get(Investigation, investigation_id)
        if row is not None:
            await session.delete(row)


async def _recorded_steps(investigation_id: str) -> list[AgentStep]:
    async with session_scope() as session:
        rows = await session.execute(
            select(AgentStep)
            .where(AgentStep.investigation_id == investigation_id)
            .order_by(AgentStep.sequence)
        )
        return list(rows.scalars().all())


async def _version_count(investigation_id: str) -> int:
    from nettrace.db.models.context_version import ContextVersion

    async with session_scope() as session:
        result = await session.execute(
            select(func.count()).where(ContextVersion.investigation_id == investigation_id)
        )
        return int(result.scalar_one())


async def _persist_steps(investigation_id: str, steps: list[StepRecord]) -> None:
    """Write the graph's step records so cost can be measured from the same rows the worker
    would have written.

    The harness runs the graph directly, so nothing else persists these. Reading cost from
    the step table rather than from the in-memory state keeps one definition of "tokens this
    investigation spent" - the one milestone 4's metrics and the API's event stream also use.
    """
    if not steps:
        return
    async with session_scope() as session:
        for sequence, step in enumerate(steps):
            session.add(
                AgentStep(
                    investigation_id=investigation_id,
                    sequence=sequence,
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
                        "retries": step["retries"],
                        "timed_out": step["timed_out"],
                    },
                )
            )


def _diagnostic_int(step: AgentStep, key: str) -> int:
    """Read an integer out of a step's JSONB diagnostics.

    Defensive because the column is schemaless by design: a row written before a field
    existed simply does not have it, and an evaluation must not fail on a step recorded by an
    older version of the worker.
    """
    value = step.diagnostics.get(key)
    return value if isinstance(value, int) else 0


def _cost_from(
    steps: list[AgentStep],
    *,
    versions: int,
    rounds: int,
    wall_clock_seconds: float,
) -> CostGrade:
    return CostGrade(
        total_tokens=sum(step.total_tokens for step in steps),
        input_tokens=sum(step.input_tokens for step in steps),
        output_tokens=sum(step.output_tokens for step in steps),
        step_count=len(steps),
        context_versions=versions,
        rounds=rounds,
        retries=sum(_diagnostic_int(step, "retries") for step in steps),
        timeouts=sum(1 for step in steps if step.diagnostics.get("timed_out")),
        wall_clock_seconds=wall_clock_seconds,
        degraded_steps=sum(1 for step in steps if step.status != "ok"),
    )


def _phantoms(steps: list[AgentStep]) -> int:
    total = 0
    for step in steps:
        references = step.diagnostics.get("phantom_references") or []
        if isinstance(references, list):
            total += len(references)
    return total


async def run_case(
    case: GoldenCase,
    *,
    provider: LLMProvider,
    thresholds: ScoringThresholds | None = None,
    handoff_budget: int = 4000,
) -> CaseResult:
    """Investigate one case and grade the result.

    The graph runs without a checkpointer. The harness never resumes - a case either
    completes or is reported as failed - and a checkpoint per case would leave rows in
    LangGraph's tables that nothing cleans up.

    The approval interrupt is reached but never answered, which is the correct place to stop:
    everything being graded - the conclusion, the ranking, the context - exists by then, and
    approving would only add a status change.
    """
    investigation_id = await _create_investigation(case)
    started = time.perf_counter()

    try:
        deps = OrchestratorDeps(
            session_factory=session_scope,
            source=FileIncidentSource(case.directory),
            provider=provider,
            graph=build_topology(),
            incident_start=case.truth.incident_start,
            thresholds=thresholds,
            handoff_budget=handoff_budget,
        )
        graph = build_graph(deps, checkpointer=None)

        final = await graph.ainvoke(
            initial_state(
                investigation_id=investigation_id,
                incident_path=str(case.directory),
                trigger_alarm_id=case.truth.trigger_alarm_id,
            ),
            config={"recursion_limit": 60},
        )
        elapsed = time.perf_counter() - started

        await _persist_steps(investigation_id, final.get("steps", []))

        async with session_scope() as session:
            head: InvestigationContext = await ContextService(session).get_head(investigation_id)

        # Re-scored from the finished context rather than taken from the graph's state. The
        # scorer is deterministic, so this agrees with what the run concluded - and it means
        # the grade is computed from the durable artefact, which is what a reader of the
        # report can inspect for themselves.
        ranking: Ranking = rank_hypotheses(
            head,
            deps.graph,
            incident_start=case.truth.incident_start,
            thresholds=thresholds,
        )

        steps = await _recorded_steps(investigation_id)
        return CaseResult(
            case=case,
            conclusion=grade_conclusion(ranking, case.truth, head),
            context=grade_context(
                head, case.truth, deps.graph, phantom_references=_phantoms(steps)
            ),
            cost=_cost_from(
                steps,
                versions=await _version_count(investigation_id),
                rounds=head.round_number,
                wall_clock_seconds=elapsed,
            ),
        )
    # Broad by design: one case failing must not abandon the dataset, and the failure has to
    # appear in the report rather than reduce the denominator.
    except Exception as exc:
        logger.exception("case %s failed", case.name)
        return CaseResult(
            case=case,
            conclusion=grade_conclusion(
                Ranking(
                    breakdowns=(),
                    leading_hypothesis_id=None,
                    root_cause_type="no_actionable_root_cause",
                    root_entity=None,
                    confidence=0.0,
                    rationale="the investigation did not complete",
                    needs_another_round=False,
                ),
                case.truth,
                new_context(
                    investigation_id=investigation_id,
                    trigger_alarm_id=case.truth.trigger_alarm_id,
                    token_budget=0,
                ),
            ),
            context=grade_context(
                new_context(
                    investigation_id=investigation_id,
                    trigger_alarm_id=case.truth.trigger_alarm_id,
                    token_budget=0,
                ),
                case.truth,
                build_topology(),
            ),
            cost=_cost_from(
                [], versions=0, rounds=0, wall_clock_seconds=time.perf_counter() - started
            ),
            error=f"{exc.__class__.__name__}: {exc}",
        )
    finally:
        await _delete_investigation(investigation_id)


async def database_is_ready() -> str:
    """Return why the database cannot be used, or an empty string if it can.

    Checked once before a run rather than discovered per case: an evaluation that reports
    twelve failures because nothing applied the migrations is a confusing way to say
    "run make migrate".
    """
    settings = get_settings()
    engine = create_async_engine(str(settings.database_url))
    try:
        async with AsyncSession(engine) as session:
            await session.execute(select(func.count()).select_from(Investigation))
    except Exception as exc:  # noqa: BLE001 - any failure here means "not usable"
        return f"{exc.__class__.__name__}: {exc}"
    finally:
        await engine.dispose()
    return ""


def incident_exists(directory: Path) -> bool:
    """Whether an incident directory has been generated."""
    return (directory / "truth.json").exists()
