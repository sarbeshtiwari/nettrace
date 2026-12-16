"""The shape every agent shares.

An agent step is always the same five moves:

1. Build a handoff view of the context, ranked for this task and trimmed to this budget.
2. Collect evidence with deterministic tools and normalizers.
3. Ask the model to interpret what was collected - the only step a model is used for.
4. Validate the reply, repairing once if needed.
5. Return a context patch.

Steps 1, 2, 4 and 5 are identical across all seven agents, which is why they live here. What
differs per agent is which tools it runs and what it asks - and that difference is the
agent's whole definition.

**The model never produces evidence.** It receives evidence that Python collected and
replies with identifiers. Anything it cites that does not exist is dropped before a patch is
built, and the drop is recorded: a model inventing evidence identifiers is a quality signal
worth seeing rather than an error to swallow.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Final

import networkx as nx
from pydantic import BaseModel

from nettrace.context.handoff import HandoffRequest, HandoffView, build_handoff
from nettrace.context.patches import ContextPatch
from nettrace.context.schemas import (
    Evidence,
    EvidenceSource,
    InvestigationContext,
    Question,
    evidence_id,
)
from nettrace.graph.agents.schemas import ProposedQuestion
from nettrace.llm.base import Effort, LLMError, LLMProvider, LLMRequest, TokenUsage
from nettrace.llm.structured_output import (
    StructuredOutputError,
    StructuredResult,
    complete_structured,
)
from nettrace.runtime.retries import (
    RetriesExhaustedError,
    RetryPolicy,
    RetryRecord,
    with_retries,
)
from nettrace.runtime.semaphores import CapacityError, ConcurrencyLimits
from nettrace.runtime.timeouts import Timeouts, WallClock
from nettrace.simulator.topology import ancestors_of, descendants_of
from nettrace.telemetry import metrics
from nettrace.telemetry.tracing import llm_span
from nettrace.tools.source import IncidentSource

logger = logging.getLogger(__name__)

#: Default token budget for one agent's handoff view.
DEFAULT_HANDOFF_BUDGET: Final = 4000


class AgentStatus(StrEnum):
    """How an agent step ended.

    Recorded on every step so an investigation can report what did not happen. A report
    missing its log analyst's findings should say so rather than presenting a thinner
    conclusion as a complete one.
    """

    OK = "ok"
    #: The model's reply failed validation twice. The step contributes nothing and says so.
    INVALID_OUTPUT = "invalid_output"
    #: The provider failed in a way the retry policy could not recover from.
    PROVIDER_ERROR = "provider_error"
    #: A tool could not supply what the agent needed.
    MISSING_DATA = "missing_data"


@dataclass(frozen=True, slots=True)
class AgentDeps:
    """Everything an agent needs that is not the context itself."""

    source: IncidentSource
    provider: LLMProvider
    graph: nx.DiGraph
    incident_start: datetime
    #: Per-agent handoff budget, so a cheap agent cannot spend an expensive one's share.
    handoff_budget: int = DEFAULT_HANDOFF_BUDGET

    #: Per-operation timeouts. Defaults are module constants, so an agent constructed
    #: without them is still bounded rather than unbounded.
    timeouts: Timeouts = field(default_factory=Timeouts)
    #: Shared concurrency limits. Four analysts calling a provider at once is the case these
    #: exist for.
    limits: ConcurrencyLimits = field(default_factory=ConcurrencyLimits)
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)
    #: What remains of the investigation's wall-clock budget, when one is being enforced.
    clock: WallClock | None = None

    def bounded(self, requested: float) -> float:
        """Shrink *requested* to fit the investigation's remaining budget."""
        return self.clock.bounded(requested) if self.clock is not None else requested


@dataclass(frozen=True, slots=True)
class AgentResult:
    """What one agent step produced."""

    patch: ContextPatch
    status: AgentStatus
    usage: TokenUsage = field(default_factory=TokenUsage)
    #: Set when the step did not end in ``OK``, explaining why.
    detail: str | None = None
    #: Evidence identifiers the model cited that do not exist. Non-empty means the model
    #: invented references, which is worth surfacing rather than hiding.
    phantom_references: tuple[str, ...] = ()
    #: True when the reply needed a repair attempt. An agent repaired routinely has a
    #: prompt problem.
    repaired: bool = False
    #: Retry attempts the step needed. A step that routinely succeeds on its third try is
    #: working and wasteful, which is invisible unless it is counted.
    retries: int = 0
    #: True when an operation inside the step exceeded its timeout.
    timed_out: bool = False

    @property
    def succeeded(self) -> bool:
        return self.status is AgentStatus.OK


def resolve_evidence_ids(
    cited: Sequence[str],
    context: InvestigationContext,
    extra: Sequence[Evidence] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split cited identifiers into those that exist and those that do not.

    Checked against the context *plus* evidence the same patch is about to add, since an
    analyst normally cites evidence it collected in this very step.

    Returns:
        ``(resolved, phantom)``, both ordered and de-duplicated.
    """
    known = set(context.all_evidence()) | {item.id for item in extra}
    resolved: list[str] = []
    phantom: list[str] = []
    for item_id in dict.fromkeys(cited):
        (resolved if item_id in known else phantom).append(item_id)
    return tuple(resolved), tuple(phantom)


def stable_digest(text: str, length: int = 8) -> str:
    """A reproducible short digest of *text*.

    Python's ``hash`` is salted per process, so identifiers derived from it change between
    runs. These identifiers are persisted and compared after a resume - a question or
    hypothesis would otherwise be duplicated by the same agent reaching the same conclusion
    in a different process.
    """
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:length]


def build_questions(
    proposed: Sequence[ProposedQuestion],
    *,
    author: str,
    existing: InvestigationContext,
) -> tuple[Question, ...]:
    """Turn proposed questions into context questions, skipping duplicates.

    Identifiers are derived from the author and the question text, so the same agent asking
    the same thing twice across rounds does not open two questions. Patch validation rejects
    reopening an already-open question, so de-duplicating here avoids a pointless rejection.
    """
    questions: list[Question] = []
    seen = set(existing.open_questions) | set(existing.closed_questions)
    for item in proposed:
        identifier = f"q-{author}-{stable_digest(item.text)}"
        if identifier in seen:
            continue
        seen.add(identifier)
        questions.append(
            Question(
                id=identifier,
                text=item.text,
                asked_by=author,
                entities=tuple(item.entities),
            )
        )
    return tuple(questions)


def make_handoff(
    context: InvestigationContext,
    deps: AgentDeps,
    *,
    agent: str,
    task: str,
    focus_entities: frozenset[str],
    preferred_sources: frozenset[EvidenceSource] = frozenset(),
) -> HandoffView:
    """Build this agent's view of the context.

    Related entities are derived from the topology here rather than inside the handoff
    module, which stays free of data-source dependencies. Without them an analyst focused on
    a cell would rank the configuration change on its parent site as barely relevant - which
    is exactly the decisive evidence in one of the scenarios.
    """
    related: set[str] = set()
    for entity in focus_entities:
        if entity not in deps.graph:
            continue
        # The relation-aware accessors rather than raw graph edges: the upstream chain is
        # where a cause lives, and the downstream set is what it would explain. Raw
        # predecessors would also pull in sibling-adjacency edges, which are neither.
        related.update(ancestors_of(deps.graph, entity))
        related.update(descendants_of(deps.graph, entity))

    return build_handoff(
        context,
        HandoffRequest(
            agent=agent,
            task=task,
            focus_entities=focus_entities,
            related_entities=frozenset(related) - focus_entities,
            preferred_sources=preferred_sources,
            token_budget=deps.handoff_budget,
        ),
    )


def render_view(view: HandoffView, *, collected: Sequence[Evidence] = ()) -> str:
    """Render a handoff view and freshly collected evidence into prompt text.

    The exclusion note is included verbatim. An agent that believes it has everything will
    state conclusions more confidently than the evidence warrants.
    """
    lines = [
        f"Investigation {view.investigation_id}, context version {view.context_version}.",
        f"Triggering alarm: {view.trigger_alarm_id}",
        f"Entities in scope: {', '.join(view.scope_entities) or '(none yet)'}",
        "",
    ]

    if collected:
        lines.append("EVIDENCE YOU COLLECTED THIS STEP:")
        for item in collected:
            lines.append(
                f"  {item.id} | {item.source.value} | {item.entity} | "
                f"{item.observed_at.isoformat()} | {item.summary}"
            )
        lines.append("")

    if view.evidence:
        lines.append("EVIDENCE ALREADY IN THE INVESTIGATION:")
        for ranked in view.evidence:
            item = ranked.evidence
            lines.append(
                f"  {item.id} | {item.source.value} | {item.entity} | "
                f"{item.observed_at.isoformat()} | {item.summary}"
            )
        lines.append("")

    if view.hypotheses:
        lines.append("HYPOTHESES ON THE RECORD:")
        for hypothesis in view.hypotheses:
            lines.append(
                f"  {hypothesis.id} | {hypothesis.root_cause_type} at "
                f"{hypothesis.root_entity} | {hypothesis.statement}"
            )
        lines.append("")

    if view.open_questions:
        lines.append("OPEN QUESTIONS:")
        for question in view.open_questions:
            lines.append(f"  {question.id} | [{question.asked_by}] {question.text}")
        lines.append("")

    lines.append(view.exclusion_note())
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class ModelOutcome[T: BaseModel]:
    """What one model call produced, and what it cost to get it."""

    value: T | None
    usage: TokenUsage
    status: AgentStatus
    detail: str | None = None
    repaired: bool = False
    retries: int = 0
    timed_out: bool = False


async def ask_model[T: BaseModel](
    deps: AgentDeps,
    *,
    agent: str,
    system: str,
    prompt: str,
    schema: type[T],
    effort: Effort = Effort.HIGH,
) -> ModelOutcome[T]:
    """Ask the model for a validated reply - bounded, limited, retried.

    Four protections wrap the call, each for a distinct failure:

    * a **concurrency slot**, so four analysts do not hit the provider at once;
    * a **timeout**, so a hung call cannot consume the investigation's budget;
    * **retries with jittered backoff**, for rate limits and transport failures;
    * **one repair attempt**, for output that is nearly the right shape.

    Invalid output is deliberately *not* retried by the outer policy. The repair attempt
    already happened inside, and a model that misunderstood the task returns the same wrong
    shape however many times it is asked.

    A step that still fails must not abort the investigation: a missing log analyst makes a
    report thinner and says so, while a crashed investigation produces nothing at all.
    """
    request = LLMRequest(
        system=system,
        prompt=prompt,
        response_schema=schema.model_json_schema(),
        agent=agent,
        effort=effort,
    )
    tally = RetryRecord()

    async def call() -> StructuredResult[T]:
        async with deps.limits.llm.hold(), asyncio.timeout(deps.bounded(deps.timeouts.llm)):
            with llm_span(agent, model=deps.provider.model, effort=effort.value):
                return await complete_structured(deps.provider, request, schema)

    try:
        result = await with_retries(
            call,
            policy=deps.retry_policy,
            record=tally,
            description=f"{agent} model call",
        )
    except StructuredOutputError as exc:
        logger.warning("%s produced invalid output twice: %s", agent, exc)
        return ModelOutcome(
            value=None,
            usage=exc.usage,
            status=AgentStatus.INVALID_OUTPUT,
            detail=str(exc),
            repaired=True,
            retries=tally.retries,
        )
    except CapacityError as exc:
        logger.warning("%s could not get a provider slot: %s", agent, exc)
        metrics.capacity_rejections_total.labels(resource=exc.resource).inc()
        return ModelOutcome(
            value=None,
            usage=TokenUsage(),
            status=AgentStatus.PROVIDER_ERROR,
            detail=str(exc),
            retries=tally.retries,
        )
    except TimeoutError as exc:
        logger.warning("%s model call timed out", agent)
        metrics.timeouts_total.labels(kind="llm_call").inc()
        return ModelOutcome(
            value=None,
            usage=TokenUsage(),
            status=AgentStatus.PROVIDER_ERROR,
            detail=f"model call timed out: {exc}",
            retries=tally.retries,
            timed_out=True,
        )
    except (RetriesExhaustedError, LLMError) as exc:
        logger.warning("%s could not reach the provider: %s", agent, exc)
        return ModelOutcome(
            value=None,
            usage=TokenUsage(),
            status=AgentStatus.PROVIDER_ERROR,
            detail=str(exc),
            retries=tally.retries,
        )

    return ModelOutcome(
        value=result.value,
        usage=result.usage,
        status=AgentStatus.OK,
        repaired=result.repaired,
        retries=tally.retries,
    )


def missing_evidence(
    *,
    source: str,
    entity: str,
    observed_at: datetime,
    reason: str,
    produced_by: str,
) -> Evidence:
    """Evidence that a source could not be read.

    A timed-out tool records this rather than nothing. An investigation that silently saw no
    alarms because the alarm query hung would reach a confident conclusion from an absence it
    never noticed - the same overconfidence the KPI gap detection exists to prevent, arriving
    by a different route. Confidence is low because the only thing this establishes is its
    own failure.
    """
    return Evidence(
        id=evidence_id(EvidenceSource.DERIVED, f"{entity}:{source}:unavailable", observed_at),
        source=EvidenceSource.DERIVED,
        entity=entity,
        observed_at=observed_at,
        summary=f"{source} could not be read: {reason}",
        payload_ref=f"unavailable:{source}",
        confidence=0.5,
        produced_by=produced_by,
    )


def empty_patch(
    context: InvestigationContext,
    *,
    author: str,
    usage: TokenUsage,
) -> ContextPatch:
    """A patch that records only that an agent ran and what it spent.

    Produced when a step fails. The version it creates is the record that the agent was
    attempted, which is what keeps "ran and found nothing" distinguishable from "never ran".
    """
    return ContextPatch(
        investigation_id=context.investigation_id,
        parent_version=context.version,
        author=author,
        tokens_spent=usage.total,
    )
