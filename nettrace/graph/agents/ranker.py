"""The hypothesis ranker: merge what the analysts proposed, then let Python score it.

The ranker is the agent most likely to be misunderstood, so the division of labour is worth
stating plainly. It does **not** decide which hypothesis wins. It attaches evidence to the
hypotheses on the record - including evidence that *contradicts* them, which the proposing
analyst had no reason to look for - and says what it thinks. The ranking itself is then
computed by :mod:`nettrace.graph.scoring` from that evidence.

That split is the point. If the ranker returned a score, the conclusion would be a number a
model chose, and a surprising ranking would be unanswerable. With the split, the model
contributes the judgement it is good at - *this KPI series argues against that hypothesis* -
and arithmetic does the part arithmetic is good at.

The ranker is also where contradictions get found at all. An analyst proposing a hypothesis
is arguing for it; nobody is arguing against it until this step.
"""

from __future__ import annotations

from typing import Final

from nettrace.context.patches import ContextPatch, HypothesisRescore
from nettrace.context.schemas import InvestigationContext, InvestigationStatus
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
from nettrace.graph.agents.schemas import ProposedQuestion, RankerOutput
from nettrace.graph.scoring import Ranking, ScoringThresholds, rank_hypotheses

NAME: Final = "hypothesis_ranker"

#: Investigation rounds allowed before the writer must conclude on what it has.
MAX_ROUNDS: Final = 3

SYSTEM: Final = """You are the hypothesis ranker in a network incident investigation.

Four analysts have each proposed explanations from their own source. Your job is to weigh
them against ALL the evidence, not just the evidence that proposed them.

You do not assign the final score. A deterministic scorer computes the ranking from the
evidence you attach, so what matters is which evidence you attach and why.

Rules:
- For each hypothesis, attach supporting AND contradicting evidence. Actively look for
  evidence that argues against it - the analyst that proposed it did not.
- Evidence contradicts a hypothesis when it is inconsistent with that explanation: a healthy
  availability reading contradicts an outage; a passing hardware health check contradicts a
  hardware fault; a change to a parameter that does not govern the failed entity contradicts
  that change being the cause.
- Prefer the explanation requiring the fewest independent faults.
- Several symptoms with one shared upstream entity is one fault, not several.
- Cite only evidence identifiers shown to you. Never invent one.
- Say what evidence is missing that would change your view.
- Reply with JSON only."""


async def run(
    context: InvestigationContext,
    deps: AgentDeps,
    *,
    thresholds: ScoringThresholds | None = None,
) -> tuple[AgentResult, Ranking]:
    """Run the ranker and compute the resulting ranking.

    Returns both the agent result and the ranking, because the orchestrator routes on the
    ranking and the report writer needs it.
    """
    if not context.hypotheses:
        # Nothing to rank. The scorer still runs, so the investigation concludes
        # "no actionable root cause" through the same path as a weak field rather than
        # through a special case.
        ranking = rank_hypotheses(
            context,
            deps.graph,
            incident_start=deps.incident_start,
            thresholds=thresholds,
        )
        return (
            AgentResult(
                patch=ContextPatch(
                    investigation_id=context.investigation_id,
                    parent_version=context.version,
                    author=NAME,
                    set_status=InvestigationStatus.RANKING,
                ),
                status=AgentStatus.OK,
                detail="no hypotheses were proposed",
            ),
            ranking,
        )

    view = make_handoff(
        context,
        deps,
        agent=NAME,
        task="weigh every hypothesis against all the evidence",
        focus_entities=frozenset(context.scope_entities),
    )
    prompt = (
        f"{render_view(view)}\n\n"
        f"The incident started at {deps.incident_start.isoformat()}.\n"
        f"This is round {context.round_number} of at most {MAX_ROUNDS}.\n\n"
        "Assess every hypothesis listed above. Attach the evidence that supports each one "
        "and the evidence that argues against it."
    )

    outcome = await ask_model(deps, agent=NAME, system=SYSTEM, prompt=prompt, schema=RankerOutput)
    output, usage = outcome.value, outcome.usage

    if output is None:
        # Score what the analysts already attached. The ranking is weaker without the
        # ranker's contradictions, but an investigation that scores nothing concludes
        # nothing, and the step status records that the merge did not happen.
        ranking = rank_hypotheses(
            context,
            deps.graph,
            incident_start=deps.incident_start,
            thresholds=thresholds,
        )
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
            ranking,
        )

    rescores: list[HypothesisRescore] = []
    phantom: list[str] = []

    for assessment in output.assessments:
        if assessment.hypothesis_id not in context.hypotheses:
            # The model named a hypothesis that does not exist. Dropped rather than
            # rejected: one invented identifier should not discard the other assessments.
            phantom.append(assessment.hypothesis_id)
            continue

        supporting, missing_support = resolve_evidence_ids(
            assessment.supporting_evidence_ids, context
        )
        contradicting, missing_contra = resolve_evidence_ids(
            assessment.contradicting_evidence_ids, context
        )
        phantom.extend((*missing_support, *missing_contra))

        existing = context.hypotheses[assessment.hypothesis_id]
        # A piece of evidence cannot both support and contradict. Anything already on the
        # record as supporting stays supporting; the context model rejects the overlap and
        # the whole patch would be refused otherwise.
        already_supporting = set(existing.supporting_evidence) | set(supporting)
        contradicting = tuple(ref for ref in contradicting if ref not in already_supporting)

        rescores.append(
            HypothesisRescore(
                hypothesis_id=assessment.hypothesis_id,
                # The claimed confidence is recorded on the hypothesis and never ranked on.
                # The deterministic score is computed below and written by the orchestrator.
                score=assessment.claimed_confidence,
                add_supporting=supporting,
                add_contradicting=contradicting,
            )
        )

    questions = build_questions(
        [ProposedQuestion(text=text) for text in output.missing_evidence],
        author=NAME,
        existing=context,
    )

    patch = ContextPatch(
        investigation_id=context.investigation_id,
        parent_version=context.version,
        author=NAME,
        rescore_hypotheses=tuple(rescores),
        open_questions=questions,
        set_status=InvestigationStatus.RANKING,
        tokens_spent=usage.total,
    )

    # Score against the context as it will be *after* this patch, so the ranking reflects
    # the contradictions the ranker just attached rather than the state before it ran.
    from nettrace.context.patches import apply_patch

    projected = apply_patch(context, patch)
    ranking = rank_hypotheses(
        projected,
        deps.graph,
        incident_start=deps.incident_start,
        thresholds=thresholds,
    )

    return (
        AgentResult(
            patch=patch,
            status=AgentStatus.OK,
            usage=usage,
            phantom_references=tuple(dict.fromkeys(phantom)),
            repaired=outcome.repaired,
            retries=outcome.retries,
        ),
        ranking,
    )
