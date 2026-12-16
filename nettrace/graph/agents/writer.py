"""The root-cause writer: turn a scored ranking into a report a human can act on.

This is the one agent whose output is prose, and the one place a language model is
unambiguously the right tool. The conclusion itself was already decided - deterministically,
by the scorer - so the writer is not choosing an answer. It is explaining one.

The report is built around what the ranking actually supports. The writer is given the
leading hypothesis, its score breakdown, the evidence for and against it, the alternatives,
and the open questions, and is required to produce a limitations section. Required, not
optional: a report with no limitations is overclaiming, and these investigations run over
data that always has a gap in it somewhere.

When the ranking concluded ``no_actionable_root_cause`` the writer says so. That is a
genuine finding - most alarms are not incidents - and a report that manufactures a cause to
avoid an empty-looking conclusion is worse than useless.
"""

from __future__ import annotations

from typing import Final

from nettrace.context.patches import ContextPatch
from nettrace.context.schemas import (
    Evidence,
    EvidenceSource,
    InvestigationContext,
    InvestigationStatus,
    evidence_id,
)
from nettrace.graph.agents.base import (
    AgentDeps,
    AgentResult,
    AgentStatus,
    ask_model,
    empty_patch,
    make_handoff,
    render_view,
)
from nettrace.graph.agents.schemas import ReportOutput
from nettrace.graph.scoring import NO_ACTIONABLE_ROOT_CAUSE, Ranking

NAME: Final = "root_cause_writer"

SYSTEM: Final = """You are the root-cause writer in a network incident investigation.

The conclusion has already been determined by a deterministic scorer. You are not choosing
an answer - you are explaining the one the evidence produced, for an engineer who has to act
on it.

Rules:
- Explain the conclusion you are given. Do not substitute your own.
- Reference specific evidence identifiers when they carry the argument.
- The limitations section is mandatory and must be honest. Name the data that was missing,
  the questions still open, and the evidence that argues against the conclusion.
- If the conclusion is "no actionable root cause", say so plainly and explain why the
  evidence does not support one. Do not manufacture a cause to fill the space. Most alarms
  are not incidents.
- Remediation steps are proposals for a human to approve, never instructions. Mark anything
  that would change network state as destructive.
- Reply with JSON only."""


def _render_ranking(ranking: Ranking, context: InvestigationContext) -> str:
    """Render the scored ranking into prompt text, factors and all."""
    lines = [f"DETERMINISTIC RANKING (conclusion: {ranking.root_cause_type})"]
    lines.append(f"  rationale: {ranking.rationale}")
    lines.append("")

    for position, breakdown in enumerate(ranking.breakdowns, start=1):
        hypothesis = context.hypotheses.get(breakdown.hypothesis_id)
        statement = hypothesis.statement if hypothesis else "(hypothesis missing)"
        lines.append(
            f"  {position}. {breakdown.hypothesis_id} | system score "
            f"{breakdown.system_score:.3f} | {statement}"
        )
        factors = ", ".join(
            f"{name}={value:.2f}" for name, value in sorted(breakdown.factors.items())
        )
        lines.append(f"     factors: {factors}")
        if hypothesis:
            supporting = ", ".join(hypothesis.supporting_evidence) or "(none)"
            contradicting = ", ".join(hypothesis.contradicting_evidence) or "(none)"
            lines.append(f"     supporting: {supporting}")
            lines.append(f"     contradicting: {contradicting}")
        if breakdown.notes:
            lines.append(f"     notes: {' '.join(breakdown.notes)}")
    return "\n".join(lines)


def _report_evidence(
    context: InvestigationContext,
    deps: AgentDeps,
    ranking: Ranking,
    output: ReportOutput,
) -> Evidence:
    """Record the report itself as derived evidence.

    The report is a conclusion drawn from evidence, so it belongs in the context as
    evidence - which keeps the final answer inside the same replayable, auditable structure
    as everything it was drawn from, rather than living in a separate field nothing else
    can trace.
    """
    summary = output.root_cause_statement
    if len(summary) > 400:
        summary = summary[:399].rstrip() + "…"

    return Evidence(
        id=evidence_id(
            EvidenceSource.DERIVED,
            f"{context.investigation_id}:report",
            deps.incident_start,
        ),
        source=EvidenceSource.DERIVED,
        entity=ranking.root_entity or "core:CORE-01",
        observed_at=deps.incident_start,
        summary=summary,
        payload_ref=f"report:{context.investigation_id}",
        confidence=ranking.confidence,
        produced_by=NAME,
    )


async def run(
    context: InvestigationContext,
    deps: AgentDeps,
    ranking: Ranking,
) -> tuple[AgentResult, ReportOutput | None]:
    """Write the investigation report.

    Returns the agent result and the report, so the API can serve the report without
    re-deriving it from the context.
    """
    view = make_handoff(
        context,
        deps,
        agent=NAME,
        task="write the investigation report",
        focus_entities=frozenset(
            {ranking.root_entity} if ranking.root_entity else context.scope_entities
        ),
    )

    unanswered = "\n".join(f"  - {q.text}" for q in context.open_questions.values()) or "  (none)"
    prompt = (
        f"{render_view(view)}\n\n"
        f"{_render_ranking(ranking, context)}\n\n"
        f"OPEN QUESTIONS THAT WERE NEVER ANSWERED:\n{unanswered}\n\n"
        f"The incident started at {deps.incident_start.isoformat()}.\n"
        f"The investigation ran {context.round_number} round(s).\n\n"
        "Write the report."
    )

    outcome = await ask_model(deps, agent=NAME, system=SYSTEM, prompt=prompt, schema=ReportOutput)
    output, usage = outcome.value, outcome.usage

    if output is None:
        # Without a report the investigation still has a conclusion - the scorer produced
        # one - so the status reflects that the explanation is missing, not the answer.
        return (
            AgentResult(
                patch=empty_patch(context, author=NAME, usage=usage),
                status=outcome.status,
                usage=usage,
                detail=outcome.detail,
                repaired=outcome.repaired,
                retries=outcome.retries,
                timed_out=outcome.timed_out,
            ),
            None,
        )

    concluded = (
        InvestigationStatus.INSUFFICIENT_EVIDENCE
        if ranking.root_cause_type == NO_ACTIONABLE_ROOT_CAUSE
        else InvestigationStatus.AWAITING_APPROVAL
    )

    return (
        AgentResult(
            patch=ContextPatch(
                investigation_id=context.investigation_id,
                parent_version=context.version,
                author=NAME,
                add_evidence=(_report_evidence(context, deps, ranking, output),),
                set_status=concluded,
                tokens_spent=usage.total,
            ),
            status=AgentStatus.OK,
            usage=usage,
            repaired=outcome.repaired,
            retries=outcome.retries,
        ),
        output,
    )
