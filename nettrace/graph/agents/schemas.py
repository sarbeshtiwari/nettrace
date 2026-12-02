"""What each agent is allowed to return.

Every field here exists because a model's answer has to be turned into a context patch, and
a patch is validated. A model cannot write prose into a score, cannot cite evidence that
does not exist, and cannot name a root cause outside the known set - the schema refuses it
before the patch validator ever sees it.

Two deliberate restrictions:

* **Agents return evidence *identifiers*, never evidence.** The evidence itself is produced
  by the deterministic collectors; the model's job is to say which of it matters and what it
  means. A model that could mint evidence could also invent it.
* **Root-cause types are an enumeration.** Free-text causes cannot be scored against ground
  truth, and the evaluation in milestone 5 compares labels, not sentences.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

#: Confidence as a model reports it. Recorded on the hypothesis and never used to rank -
#: :mod:`nettrace.graph.scoring` computes the ranking from the evidence instead.
Claimed = Annotated[float, Field(ge=0.0, le=1.0)]


class RootCauseType(StrEnum):
    """The causes an investigation may conclude.

    Mirrors the simulator's scenario labels plus the no-cause answer, so a conclusion is
    directly comparable with ``truth.json``. A model asked for free text would produce
    "configuration issue on the site" where ground truth says ``bad_config_push``, and the
    evaluation could only guess whether those agree.
    """

    BAD_CONFIG_PUSH = "bad_config_push"
    LINK_FLAPPING = "link_flapping"
    SITE_POWER_FAILURE = "site_power_failure"
    CAPACITY_OVERLOAD = "capacity_overload"
    EXPIRED_CERTIFICATE = "expired_certificate"
    NO_ACTIONABLE_ROOT_CAUSE = "no_actionable_root_cause"


class _AgentOutput(BaseModel):
    """Shared configuration for agent replies.

    ``extra="forbid"`` on purpose: a model that invents a field has misunderstood the task,
    and silently dropping the extra would hide that.
    """

    model_config = ConfigDict(extra="forbid")


class ProposedQuestion(_AgentOutput):
    """Something the agent could not determine and thinks matters."""

    text: str = Field(min_length=1, max_length=400)
    entities: list[str] = Field(default_factory=list, max_length=10)


class ProposedHypothesis(_AgentOutput):
    """A candidate explanation an analyst wants on the record."""

    statement: str = Field(min_length=1, max_length=600)
    root_cause_type: RootCauseType
    #: Canonical identifier of the entity being blamed. Validated against the topology by
    #: the agent before it reaches a patch.
    root_entity: str | None = None
    supporting_evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    contradicting_evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    claimed_confidence: Claimed = 0.5


class TriageOutput(_AgentOutput):
    """The triage agent's reading of the triggering alarm."""

    #: Entities worth investigating. Triage widens or narrows the topology-derived default.
    scope_entities: list[str] = Field(default_factory=list, max_length=40)
    #: What the alarm appears to be about, in one line.
    assessment: str = Field(min_length=1, max_length=600)
    open_questions: list[ProposedQuestion] = Field(default_factory=list, max_length=6)
    #: Evidence the analysts should look at first.
    priority_evidence_ids: list[str] = Field(default_factory=list, max_length=20)


class AnalystOutput(_AgentOutput):
    """What any of the four analysts returns.

    One shape for all four because they differ in which tools they run, not in what they
    produce. Four near-identical schemas would be four places to keep in sync.
    """

    #: What this analyst concluded from its evidence, in one line.
    assessment: str = Field(min_length=1, max_length=600)
    #: Evidence this analyst considers relevant, from what it was shown or collected.
    relevant_evidence_ids: list[str] = Field(default_factory=list, max_length=30)
    hypotheses: list[ProposedHypothesis] = Field(default_factory=list, max_length=4)
    open_questions: list[ProposedQuestion] = Field(default_factory=list, max_length=4)
    #: True when the analyst found nothing bearing on the incident. An explicit "nothing
    #: here" is a finding; silence is ambiguous.
    found_nothing: bool = False


class HypothesisAssessment(_AgentOutput):
    """The ranker's judgement on one existing hypothesis."""

    hypothesis_id: str
    supporting_evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    contradicting_evidence_ids: list[str] = Field(default_factory=list, max_length=20)
    reasoning: str = Field(min_length=1, max_length=600)
    claimed_confidence: Claimed = 0.5


class RankerOutput(_AgentOutput):
    """The hypothesis ranker's merge of what the analysts proposed.

    The ranker does not produce the final score. It attaches evidence to hypotheses and says
    what it thinks; :mod:`nettrace.graph.scoring` then computes the ranking from that
    evidence. Letting the ranker score directly would put the conclusion back in the model's
    hands.
    """

    assessments: list[HypothesisAssessment] = Field(default_factory=list, max_length=12)
    #: Evidence the ranker believes is missing and would change the answer.
    missing_evidence: list[str] = Field(default_factory=list, max_length=6)
    #: The ranker's view on whether another round would help. Advisory: the deterministic
    #: thresholds decide, and the round cap is enforced by the orchestrator.
    wants_another_round: bool = False
    reasoning: str = Field(min_length=1, max_length=600)


class RemediationStep(_AgentOutput):
    """One proposed remediation action.

    Never executed automatically. Every step waits on human approval, because a model
    recommending "revert the carrier lock" is a suggestion, not an instruction.
    """

    action: str = Field(min_length=1, max_length=300)
    entity: str | None = None
    #: Whether the step would change network state, which is what approval is really gating.
    is_destructive: bool = True


class ReportOutput(_AgentOutput):
    """The root-cause writer's investigation report."""

    incident_summary: str = Field(min_length=1, max_length=1200)
    root_cause_statement: str = Field(min_length=1, max_length=800)
    #: Why the evidence supports the conclusion, in the writer's own words.
    reasoning: str = Field(min_length=1, max_length=1500)
    #: Honest account of what the investigation could not establish. Required rather than
    #: optional: a report with no limitations section is overclaiming.
    limitations: str = Field(min_length=1, max_length=800)
    recommended_remediation: list[RemediationStep] = Field(default_factory=list, max_length=5)
    alternative_explanations: list[str] = Field(default_factory=list, max_length=4)
