"""The triage agent: read the alarm, set the scope, say what is missing.

Triage runs first and decides what the rest of the investigation looks at. Getting the scope
wrong is expensive in both directions - too narrow and the cause is never examined, too wide
and four analysts spend their budgets on unrelated entities.

Most of the work is deterministic. The triggering alarm names an entity; the topology says
what that entity depends on and what depends on it; that dependency chain *is* the candidate
scope, and no model is needed to compute it. What the model adds is judgement: whether the
blast radius is worth investigating in full, and what the alarm does not tell us.

The upstream chain matters more than the downstream set. A cell alarm's cause is rarely the
cell - it is the site, the link, or the core above it - so the scope always includes the
ancestors even when nothing upstream has alarmed.

The scope also includes the subject's *peers* - the other children of its parent - because
that is the only comparison that separates a parent-wide fault from a single-child one. An
investigation that never looks at the sibling cells can reach the right answer about a site
without ever holding the evidence that rules out the cell.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Final

from nettrace.context.normalizers.alarms import normalize_alarm, normalize_alarms
from nettrace.context.normalizers.common import NormalizationError, canonical_entity
from nettrace.context.normalizers.topology import normalize_scope
from nettrace.context.patches import ContextPatch
from nettrace.context.schemas import (
    Evidence,
    EvidenceSource,
    InvestigationContext,
    InvestigationStatus,
)
from nettrace.graph.agents.base import (
    AgentDeps,
    AgentResult,
    AgentStatus,
    ask_model,
    build_questions,
    empty_patch,
    make_handoff,
    render_view,
    resolve_evidence_ids,
)
from nettrace.graph.agents.schemas import TriageOutput
from nettrace.llm.base import TokenUsage
from nettrace.simulator.topology import ancestors_of, descendants_of, siblings_of
from nettrace.tools import alarms as alarm_tools

NAME: Final = "triage"

#: How far either side of the trigger to look for related alarms. Wide enough to catch a
#: cause that alarmed before the symptom, narrow enough to exclude the previous shift.
_ALARM_WINDOW: Final = timedelta(minutes=45)

#: Cap on downstream entities pulled into scope. A core node reaches almost the whole
#: network, and putting 90 entities in scope would make every later handoff useless.
_MAX_DOWNSTREAM: Final = 12

#: Cap on peer entities. A cell has two peers and a site has one, so this only binds for a
#: link, whose peers are the other links on its core and are rarely decisive.
_MAX_SIBLINGS: Final = 4

SYSTEM: Final = """You are the triage agent in a network incident investigation.

Your job is to read the triggering alarm and decide what the investigation should examine.
You do not diagnose the incident - four specialist analysts do that next.

Rules:
- Work only from the evidence shown. Never invent evidence identifiers.
- The entity that alarmed is usually a symptom. Causes sit upstream of it.
- Include an entity in scope only if evidence about it could change the conclusion.
- Open a question for anything material you cannot determine from the data shown. An
  investigation that reports high confidence over unexamined data is overconfident.
- Reply with JSON only."""


async def _collect(context: InvestigationContext, deps: AgentDeps) -> tuple[list[Evidence], str]:
    """Gather the alarm and topology evidence triage reasons from.

    Returns the evidence and the canonical entity the trigger alarm names.
    """
    trigger = await alarm_tools.get_alarm(deps.source, context.trigger_alarm_id)
    if trigger is None:
        return [], ""

    try:
        subject = canonical_entity(trigger.entity)
    except NormalizationError:
        return [], ""

    collected: list[Evidence] = [normalize_alarm(trigger, produced_by=NAME)]

    # Alarms around the trigger, across the whole network rather than only the subject:
    # whether anything upstream also alarmed is the first question worth answering, and
    # filtering to the subject would hide the answer.
    nearby = await alarm_tools.get_alarms_around(
        deps.source,
        deps.incident_start,
        before=_ALARM_WINDOW,
        after=_ALARM_WINDOW,
    )
    collected.extend(normalize_alarms(nearby, produced_by=NAME))

    # Topology facts for the subject and its upstream chain. These are what let an analyst
    # corroborate a fault from the network model rather than from alarm text.
    chain = ancestors_of(deps.graph, subject) if subject in deps.graph else []
    collected.extend(
        normalize_scope(
            deps.graph,
            [subject, *chain],
            observed_at=deps.incident_start,
            produced_by=NAME,
        )
    )

    # De-duplicate by identifier: the trigger alarm also appears in the window query.
    unique = {item.id: item for item in collected}
    return list(unique.values()), subject


def _candidate_scope(subject: str, deps: AgentDeps) -> list[str]:
    """The topology-derived scope, before the model narrows or widens it.

    Three directions, and each answers a different question:

    * **Upstream** - where the cause usually is. A cell alarm is rarely the cell's fault.
    * **Downstream** - the blast radius, which is what makes an incident urgent.
    * **Sideways** - whether the peers sharing this entity's parent degraded too. This is
      the only direction that distinguishes a parent-wide fault from a single-child one:
      three cells failing together points at the site, one failing alone points at the cell.

    The sideways direction was missing until the evaluation harness measured it. A
    configuration push at a site concluded correctly while the site's other two cells were
    never examined - the right answer reached without the evidence that would have
    distinguished it from a cell-specific fault.
    """
    if subject not in deps.graph:
        return [subject]
    downstream = descendants_of(deps.graph, subject)[:_MAX_DOWNSTREAM]
    siblings = siblings_of(deps.graph, subject)[:_MAX_SIBLINGS]
    return [subject, *ancestors_of(deps.graph, subject), *siblings, *downstream]


async def run(context: InvestigationContext, deps: AgentDeps) -> AgentResult:
    """Run triage against *context*."""
    collected, subject = await _collect(context, deps)

    if not subject:
        # The trigger alarm is not in the shipped data. The investigation cannot be scoped,
        # and saying so is more useful than scoping it to nothing and carrying on.
        return AgentResult(
            patch=empty_patch(context, author=NAME, usage=TokenUsage()),
            status=AgentStatus.MISSING_DATA,
            detail=f"trigger alarm {context.trigger_alarm_id} is not present in the incident data",
        )

    candidate = _candidate_scope(subject, deps)
    view = make_handoff(
        context,
        deps,
        agent=NAME,
        task=f"scope the investigation of alarm {context.trigger_alarm_id}",
        focus_entities=frozenset({subject}),
        preferred_sources=frozenset({EvidenceSource.ALARM, EvidenceSource.TOPOLOGY}),
    )

    prompt = (
        f"{render_view(view, collected=collected)}\n\n"
        f"The triggering alarm concerns {subject}.\n"
        f"Its dependency chain and immediate blast radius are: {', '.join(candidate)}\n\n"
        "Decide which of these entities belong in scope, summarise what the alarm appears "
        "to be about, and open questions for anything material the data does not answer."
    )

    outcome = await ask_model(deps, agent=NAME, system=SYSTEM, prompt=prompt, schema=TriageOutput)
    output, usage = outcome.value, outcome.usage

    if output is None:
        # The scope still has to be set, or no analyst has anything to look at. Falling back
        # to the topology-derived scope keeps the investigation moving without the model's
        # judgement, and the step status records that the judgement is missing.
        return AgentResult(
            patch=ContextPatch(
                investigation_id=context.investigation_id,
                parent_version=context.version,
                author=NAME,
                add_evidence=tuple(collected),
                add_scope_entities=tuple(candidate),
                set_status=InvestigationStatus.INVESTIGATING,
                tokens_spent=usage.total,
            ),
            status=outcome.status,
            usage=usage,
            detail=outcome.detail,
            repaired=outcome.repaired,
            retries=outcome.retries,
            timed_out=outcome.timed_out,
        )

    # Keep only entities that exist. A model naming a plausible-looking but absent entity
    # would otherwise put it in scope and send analysts looking for nothing.
    scope = [
        entity
        for entity in dict.fromkeys([subject, *output.scope_entities])
        if entity in deps.graph
    ]
    if not scope:
        scope = candidate

    _resolved, phantom = resolve_evidence_ids(output.priority_evidence_ids, context, collected)

    return AgentResult(
        patch=ContextPatch(
            investigation_id=context.investigation_id,
            parent_version=context.version,
            author=NAME,
            add_evidence=tuple(collected),
            add_scope_entities=tuple(scope),
            open_questions=build_questions(output.open_questions, author=NAME, existing=context),
            set_status=InvestigationStatus.INVESTIGATING,
            advance_round=True,
            tokens_spent=usage.total,
        ),
        status=AgentStatus.OK,
        usage=usage,
        phantom_references=phantom,
        repaired=outcome.repaired,
        retries=outcome.retries,
    )
