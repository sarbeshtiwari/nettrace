"""The investigation workflow.

```text
triage -> [alarm | log | kpi | config] -> rank -> enough? -> write -> approve
                    (concurrent)                     |
                    ^------------- another round -----+
```

Three decisions in here are worth defending.

**The analysts genuinely run concurrently, and their patches genuinely race.** Each one does
its own tool queries and its own model call in parallel, then applies a patch under the
context service's row lock. A patch that loses the race is rejected as stale, rebased onto
the new head and retried. The alternative - serialising the whole step - would make four
agents take four times as long for no benefit, since the expensive part is I/O and the write
is the only part that must be ordered. Rebasing is cheap and safe because a patch's content
does not depend on the version it was built against; only its parent does.

**The loop is capped at three rounds.** The ranker can always ask for more evidence, and an
investigation that keeps asking never concludes. On the last round the writer concludes on
what it has and the report says what was still open.

**Approval is a LangGraph interrupt, not a flag.** The graph stops, the checkpoint persists,
and nothing proceeds until a human resumes it. A remediation that executed because a model
recommended it would be exactly the failure this project exists to avoid.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

import networkx as nx
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy.ext.asyncio import AsyncSession

from nettrace.context.patches import ContextPatch, StaleContextPatchError, rebase_patch
from nettrace.context.schemas import InvestigationContext, InvestigationStatus
from nettrace.context.versions import ContextService
from nettrace.graph.agents import analysts, ranker, triage, writer
from nettrace.graph.agents.base import AgentDeps, AgentResult
from nettrace.graph.scoring import (
    NO_ACTIONABLE_ROOT_CAUSE,
    ScoringThresholds,
    rank_hypotheses,
)
from nettrace.graph.state import InvestigationState, StepRecord
from nettrace.llm.base import LLMProvider
from nettrace.tools.source import IncidentSource

logger = logging.getLogger(__name__)

#: Investigation rounds allowed. The ranker can always want more evidence; this is what
#: stops it from wanting it forever.
MAX_ROUNDS: Final = 3

#: Attempts to apply a patch that keeps losing the race to concurrent writers.
_REBASE_ATTEMPTS: Final = 4

#: The four analysts, run concurrently.
ANALYST_NAMES: Final = ("alarm_analyst", "log_analyst", "kpi_analyst", "config_analyst")


@dataclass(frozen=True, slots=True)
class OrchestratorDeps:
    """Everything the graph needs to run one investigation.

    Holds a session *factory* rather than a session, because the four analysts run
    concurrently and a SQLAlchemy ``AsyncSession`` cannot be used from two tasks at once -
    the second ``flush`` raises "Session is already flushing".

    The deeper reason is that one shared session is one transaction, and one transaction
    cannot contend with itself. ``SELECT ... FOR UPDATE`` would serialise nothing and a
    stale patch could never be detected, because every agent would be writing inside the
    same transaction that read the head. Concurrent agents need concurrent transactions or
    the optimistic concurrency control has nothing to control.
    """

    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]]
    source: IncidentSource
    provider: LLMProvider
    graph: nx.DiGraph
    incident_start: datetime
    thresholds: ScoringThresholds | None = None
    handoff_budget: int = 4000

    def agent_deps(self) -> AgentDeps:
        return AgentDeps(
            source=self.source,
            provider=self.provider,
            graph=self.graph,
            incident_start=self.incident_start,
            handoff_budget=self.handoff_budget,
        )


async def read_head(deps: OrchestratorDeps, investigation_id: str) -> InvestigationContext:
    """Read the current head in its own transaction."""
    async with deps.session_factory() as session:
        return await ContextService(session).get_head(investigation_id)


async def apply_with_rebase(deps: OrchestratorDeps, patch: ContextPatch) -> InvestigationContext:
    """Apply *patch*, rebasing onto the new head if a concurrent writer got there first.

    Each attempt runs in its own transaction. That is not an optimisation - a rejected patch
    leaves its transaction unusable, so retrying inside the same one would fail for a
    different reason than the one being handled.

    Rebasing is sound because a patch describes *what an agent learned*, which does not
    depend on the version it happened to read. Only the declared parent needs updating. What
    it must not do is loop forever, so attempts are bounded and the final failure propagates.

    Raises:
        StaleContextPatchError: If the patch keeps losing after every attempt.
    """
    attempt = patch
    for _ in range(_REBASE_ATTEMPTS):
        try:
            async with deps.session_factory() as session:
                return await ContextService(session).apply_patch(attempt)
        except StaleContextPatchError as exc:
            logger.debug(
                "%s patch rebasing from v%s onto v%s",
                attempt.author,
                exc.expected,
                exc.actual,
            )
            # Re-read the head and rewrite the patch against it. Bumping the parent alone is
            # not enough: the winning writer may have added the very hypothesis this patch
            # also adds, and re-applying unchanged would then be rejected on content.
            head = await read_head(deps, attempt.investigation_id)
            attempt = rebase_patch(attempt, head)
    raise StaleContextPatchError(expected=attempt.parent_version, actual=-1)


def _step(
    result: AgentResult,
    *,
    agent: str,
    version_in: int,
    version_out: int,
    started: float,
) -> StepRecord:
    """Build the step record for one agent."""
    return StepRecord(
        agent=agent,
        status=result.status.value,
        context_version_in=version_in,
        context_version_out=version_out,
        input_tokens=result.usage.input_tokens,
        output_tokens=result.usage.output_tokens,
        detail=result.detail,
        phantom_references=list(result.phantom_references),
        repaired=result.repaired,
        duration_ms=int((time.perf_counter() - started) * 1000),
    )


async def _run_and_apply(
    deps: OrchestratorDeps,
    state: InvestigationState,
    *,
    agent: str,
    run: Callable[[InvestigationContext, AgentDeps], Awaitable[AgentResult]],
) -> tuple[StepRecord, InvestigationContext]:
    """Read the head, run one agent against it, apply its patch.

    The head is re-read rather than taken from the state, because concurrent analysts move
    it. The state's version is a resume pointer, not a lock.
    """
    started = time.perf_counter()
    head = await read_head(deps, state["investigation_id"])
    result = await run(head, deps.agent_deps())
    updated = await apply_with_rebase(deps, result.patch)
    return (
        _step(
            result,
            agent=agent,
            version_in=head.version,
            version_out=updated.version,
            started=started,
        ),
        updated,
    )


def build_graph(deps: OrchestratorDeps, checkpointer: Any = None) -> Any:
    """Compile the investigation graph.

    Args:
        deps: Services the nodes close over.
        checkpointer: A LangGraph checkpointer. Without one the graph runs but cannot be
            resumed, which is only acceptable in tests that never interrupt.
    """

    async def triage_node(state: InvestigationState) -> dict[str, Any]:
        step, updated = await _run_and_apply(deps, state, agent=triage.NAME, run=triage.run)
        return {
            "steps": [step],
            "context_version": updated.version,
            "round_number": updated.round_number,
            "status": updated.status.value,
        }

    async def _analyst(name: str, state: InvestigationState) -> dict[str, Any]:
        """Shared body for the four analyst nodes."""

        async def run(context: InvestigationContext, agent_deps: AgentDeps) -> AgentResult:
            return await analysts.run(name, context, agent_deps)

        step, _updated = await _run_and_apply(deps, state, agent=name, run=run)
        # Only the step is returned. ``steps`` has an add-reducer so four concurrent nodes
        # can each contribute one; ``context_version`` has none, and four nodes writing it
        # in the same step is rejected outright. The version each analyst produced is in its
        # step record, and the rank node re-reads the head - which is the only pointer that
        # is still accurate once the others have finished.
        return {"steps": [step]}

    # Four named nodes rather than a factory. LangGraph's node protocol does not accept a
    # declared Callable type, only a function definition, so a factory-produced closure
    # cannot be type-checked - and four three-line functions are easier to find anyway.
    async def alarm_node(state: InvestigationState) -> dict[str, Any]:
        return await _analyst("alarm_analyst", state)

    async def log_node(state: InvestigationState) -> dict[str, Any]:
        return await _analyst("log_analyst", state)

    async def kpi_node(state: InvestigationState) -> dict[str, Any]:
        return await _analyst("kpi_analyst", state)

    async def config_node(state: InvestigationState) -> dict[str, Any]:
        return await _analyst("config_analyst", state)

    async def rank_node(state: InvestigationState) -> dict[str, Any]:
        started = time.perf_counter()
        head = await read_head(deps, state["investigation_id"])
        result, ranking = await ranker.run(head, deps.agent_deps(), thresholds=deps.thresholds)
        updated = await apply_with_rebase(deps, result.patch)

        return {
            "steps": [
                _step(
                    result,
                    agent=ranker.NAME,
                    version_in=head.version,
                    version_out=updated.version,
                    started=started,
                )
            ],
            "context_version": updated.version,
            "root_cause_type": ranking.root_cause_type,
            "root_entity": ranking.root_entity,
            "confidence": ranking.confidence,
            "ranking_rationale": ranking.rationale,
            "needs_another_round": ranking.needs_another_round,
            "status": updated.status.value,
        }

    async def another_round_node(state: InvestigationState) -> dict[str, Any]:
        """Record that a further round is starting.

        A version of its own, so the history shows where one round ended and the next began
        rather than leaving the reader to infer it from agent names repeating.
        """
        head = await read_head(deps, state["investigation_id"])
        patch = ContextPatch(
            investigation_id=state["investigation_id"],
            parent_version=head.version,
            author="orchestrator",
            set_status=InvestigationStatus.INVESTIGATING,
            advance_round=True,
        )
        updated = await apply_with_rebase(deps, patch)
        return {
            "context_version": updated.version,
            "round_number": updated.round_number,
            "status": updated.status.value,
        }

    async def write_node(state: InvestigationState) -> dict[str, Any]:
        started = time.perf_counter()
        head = await read_head(deps, state["investigation_id"])

        # Recomputed from the head rather than carried through the state. The report must
        # describe the context as it finally stands, and recomputing keeps one source of
        # truth for the conclusion instead of two that could disagree. Nothing writes
        # between ranking and writing, so this agrees with what the graph routed on.
        ranking = rank_hypotheses(
            head,
            deps.graph,
            incident_start=deps.incident_start,
            thresholds=deps.thresholds,
        )
        result, report = await writer.run(head, deps.agent_deps(), ranking)
        updated = await apply_with_rebase(deps, result.patch)

        return {
            "steps": [
                _step(
                    result,
                    agent=writer.NAME,
                    version_in=head.version,
                    version_out=updated.version,
                    started=started,
                )
            ],
            "context_version": updated.version,
            "status": updated.status.value,
            "root_cause_type": ranking.root_cause_type,
            "root_entity": ranking.root_entity,
            "confidence": ranking.confidence,
            "ranking_rationale": ranking.rationale,
            "report": report.model_dump(mode="json") if report is not None else None,
        }

    async def approval_node(state: InvestigationState) -> dict[str, Any]:
        """Pause for a human decision on the proposed remediation.

        ``interrupt`` suspends the graph and persists the checkpoint. Nothing downstream
        runs until a human resumes with a decision - which is the point: a model recommending
        a remediation is a suggestion, and acting on it unreviewed is the failure mode this
        design exists to prevent.
        """
        report = state.get("report")
        remediation = (report or {}).get("recommended_remediation", [])

        decision = interrupt(
            {
                "investigation_id": state["investigation_id"],
                "root_cause_type": state.get("root_cause_type"),
                "root_entity": state.get("root_entity"),
                "confidence": state.get("confidence"),
                "recommended_remediation": remediation,
                "question": "Approve the proposed remediation?",
            }
        )

        approved = bool(decision.get("approved")) if isinstance(decision, dict) else bool(decision)
        note = decision.get("note") if isinstance(decision, dict) else None

        head = await read_head(deps, state["investigation_id"])
        patch = ContextPatch(
            investigation_id=state["investigation_id"],
            parent_version=head.version,
            author="human_approval",
            set_status=(
                InvestigationStatus.COMPLETED if approved else InvestigationStatus.CANCELLED
            ),
        )
        updated = await apply_with_rebase(deps, patch)

        return {
            "approved": approved,
            "approval_note": note,
            "context_version": updated.version,
            "status": updated.status.value,
        }

    def after_ranking(state: InvestigationState) -> str:
        """Decide whether to investigate further or write the report."""
        if not state.get("needs_another_round"):
            return "write"
        if state.get("round_number", 0) >= MAX_ROUNDS:
            # Out of rounds. The writer concludes on what there is, and the report's
            # limitations section carries what was still unresolved.
            logger.info(
                "investigation %s reached the %s-round cap; concluding on available evidence",
                state["investigation_id"],
                MAX_ROUNDS,
            )
            return "write"
        return "another_round"

    def after_writing(state: InvestigationState) -> str:
        """Only an actionable conclusion needs approving.

        "No actionable root cause" proposes no remediation, so there is nothing for a human
        to approve and stopping to ask would be noise.
        """
        if state.get("root_cause_type") in (None, NO_ACTIONABLE_ROOT_CAUSE):
            return END
        return "approval"

    builder: StateGraph[InvestigationState, Any, InvestigationState, InvestigationState] = (
        StateGraph(InvestigationState)
    )
    builder.add_node("triage", triage_node)
    builder.add_node("alarm_analyst", alarm_node)
    builder.add_node("log_analyst", log_node)
    builder.add_node("kpi_analyst", kpi_node)
    builder.add_node("config_analyst", config_node)
    builder.add_node("rank", rank_node)
    builder.add_node("another_round", another_round_node)
    builder.add_node("write", write_node)
    builder.add_node("approval", approval_node)

    builder.add_edge(START, "triage")
    # Fan out: four edges from one node is how LangGraph expresses concurrency.
    for name in ANALYST_NAMES:
        builder.add_edge("triage", name)
        builder.add_edge(name, "rank")
    builder.add_conditional_edges(
        "rank", after_ranking, {"write": "write", "another_round": "another_round"}
    )
    # A further round re-runs the analysts, not triage: the scope is already set.
    for name in ANALYST_NAMES:
        builder.add_edge("another_round", name)
    builder.add_conditional_edges("write", after_writing, {"approval": "approval", END: END})
    builder.add_edge("approval", END)

    return builder.compile(checkpointer=checkpointer)
