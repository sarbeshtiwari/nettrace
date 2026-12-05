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
)
from nettrace.graph.agents.schemas import ProposedQuestion
from nettrace.llm.base import Effort, LLMError, LLMProvider, LLMRequest, TokenUsage
from nettrace.llm.structured_output import StructuredOutputError, complete_structured
from nettrace.simulator.topology import ancestors_of, descendants_of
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


async def ask_model[T: BaseModel](
    deps: AgentDeps,
    *,
    agent: str,
    system: str,
    prompt: str,
    schema: type[T],
    effort: Effort = Effort.HIGH,
) -> tuple[T | None, TokenUsage, AgentStatus, str | None, bool]:
    """Ask the model for a validated reply, absorbing the two failures a step can survive.

    An agent step that fails must not abort the investigation. A missing log analyst makes a
    report thinner and says so; a crashed investigation produces nothing at all.

    Returns:
        ``(value, usage, status, detail, repaired)`` where *value* is ``None`` unless the
        status is ``OK``.
    """
    request = LLMRequest(
        system=system,
        prompt=prompt,
        response_schema=schema.model_json_schema(),
        agent=agent,
        effort=effort,
    )

    try:
        result = await complete_structured(deps.provider, request, schema)
    except StructuredOutputError as exc:
        logger.warning("%s produced invalid output twice: %s", agent, exc)
        return None, exc.usage, AgentStatus.INVALID_OUTPUT, str(exc), True
    except LLMError as exc:
        logger.warning("%s could not reach the provider: %s", agent, exc)
        return None, TokenUsage(), AgentStatus.PROVIDER_ERROR, str(exc), False

    return result.value, result.usage, AgentStatus.OK, None, result.repaired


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
