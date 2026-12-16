"""The orchestration state.

Deliberately thin. The investigation context lives in PostgreSQL behind
:class:`~nettrace.context.versions.ContextService`, and this state holds only what the graph
needs to *route* and to *resume*: which version it is on, what the ranking concluded, and
what each step did.

Keeping the context out of here is the whole point. Two copies of the investigation - one in
the checkpoint, one in ``context_versions`` - would need reconciling after every resume, and
the first divergence would be silent. With a pointer instead, resuming means reading the
head again, and there is nothing to reconcile.

What the state does own is the step history, which the checkpoint must carry because it is
not derivable from the context: a step that failed produces a version with no changes, and
only the step record says whether that was "looked and found nothing" or "could not run".
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


class StepRecord(TypedDict):
    """What one agent step did, for the event stream and the final report."""

    agent: str
    status: str
    #: Version the agent read.
    context_version_in: int
    #: Version its patch produced, equal to ``context_version_in`` when nothing was applied.
    context_version_out: int
    input_tokens: int
    output_tokens: int
    #: Set when the step did not end in ``ok``.
    detail: str | None
    #: Evidence identifiers the model cited that do not exist.
    phantom_references: list[str]
    repaired: bool
    #: Retry attempts the step needed. A step that routinely succeeds on its third attempt
    #: is working and wasteful, which is invisible unless it is counted.
    retries: int
    #: True when an operation inside the step exceeded its timeout.
    timed_out: bool
    duration_ms: int


class InvestigationState(TypedDict, total=False):
    """State carried through the investigation graph."""

    investigation_id: str
    incident_path: str
    trigger_alarm_id: str

    #: Pointer into the context fabric. The context itself is never copied here.
    context_version: int
    round_number: int
    status: str

    #: Conclusion from the deterministic scorer.
    root_cause_type: str | None
    root_entity: str | None
    confidence: float
    ranking_rationale: str
    needs_another_round: bool

    #: Accumulated across nodes. The reducer matters: four analysts run concurrently and
    #: each returns its own step, so without ``operator.add`` the last writer would win and
    #: three steps would vanish from the history.
    steps: Annotated[list[StepRecord], operator.add]

    #: The written report, once the writer has run.
    report: dict[str, Any] | None

    #: Set by the human-approval interrupt. ``None`` means not yet decided.
    approved: bool | None
    approval_note: str | None


def initial_state(
    *,
    investigation_id: str,
    incident_path: str,
    trigger_alarm_id: str,
    context_version: int = 0,
) -> InvestigationState:
    """Build the state an investigation starts from."""
    return InvestigationState(
        investigation_id=investigation_id,
        incident_path=incident_path,
        trigger_alarm_id=trigger_alarm_id,
        context_version=context_version,
        round_number=0,
        status="triaging",
        root_cause_type=None,
        root_entity=None,
        confidence=0.0,
        ranking_rationale="",
        needs_another_round=False,
        steps=[],
        report=None,
        approved=None,
        approval_note=None,
    )
