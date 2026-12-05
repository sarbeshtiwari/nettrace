"""Context patches: the only way the investigation context changes.

An agent reads a context at version N, works, and returns a patch declaring
``parent_version = N``. It never returns a whole context. Two reasons:

* **One shared state.** If agents returned contexts, four analysts running in parallel
  would each return a full context built from what *they* saw, and the last writer would
  silently erase the other three. A patch describes only what that agent learned, so the
  contributions compose instead of competing.
* **Conflicts become visible.** A patch carries the version it was built against. If the
  head has moved on, the patch is rejected rather than applied to a context it was never
  reasoned about, and the caller rebases and retries.

:func:`apply_patch` is pure: context in, context out, no I/O. The persistence and locking
live in :mod:`nettrace.context.versions`, so the merge rules can be tested exhaustively
without a database.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from nettrace.context.schemas import (
    Confidence,
    Evidence,
    Hypothesis,
    InvestigationContext,
    InvestigationStatus,
    Question,
)


class PatchError(Exception):
    """Base class for patch failures."""


class StaleContextPatchError(PatchError):
    """Raised when a patch was built against a version that is no longer the head.

    Carries both versions so a caller can decide whether to rebase and retry or to abandon
    the work.
    """

    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(
            f"patch expects parent version {expected} but the head is {actual}; rebase and retry"
        )
        self.expected = expected
        self.actual = actual


class PatchValidationError(PatchError):
    """Raised when a patch is internally inconsistent or references things that do not exist."""


class HypothesisRescore(BaseModel):
    """An update to an existing hypothesis.

    Rescoring is a separate operation from adding, so that a ranker revising a score cannot
    accidentally replace an analyst's statement or drop its evidence links.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    hypothesis_id: str
    score: Confidence
    add_supporting: tuple[str, ...] = ()
    add_contradicting: tuple[str, ...] = ()
    score_factors: dict[str, float] = Field(default_factory=dict)


class QuestionAnswer(BaseModel):
    """Closing an open question."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    question_id: str
    answer: str = Field(min_length=1, max_length=400)
    answered_by: str


class ContextPatch(BaseModel):
    """A set of changes one agent proposes to the investigation context."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    investigation_id: str
    #: The version this patch was built against. The head must still equal this.
    parent_version: int = Field(ge=0)
    author: str

    add_evidence: tuple[Evidence, ...] = ()
    add_hypotheses: tuple[Hypothesis, ...] = ()
    rescore_hypotheses: tuple[HypothesisRescore, ...] = ()
    open_questions: tuple[Question, ...] = ()
    close_questions: tuple[QuestionAnswer, ...] = ()
    add_scope_entities: tuple[str, ...] = ()

    #: Tokens this agent consumed, deducted from the investigation budget.
    tokens_spent: int = Field(default=0, ge=0)
    set_status: InvestigationStatus | None = None
    advance_round: bool = False

    def is_empty(self) -> bool:
        """Whether the patch would change nothing.

        An agent that ran, found nothing and spent no tokens still produces a version, so
        that "this agent looked and found nothing" is recorded rather than invisible.
        """
        return not any(
            (
                self.add_evidence,
                self.add_hypotheses,
                self.rescore_hypotheses,
                self.open_questions,
                self.close_questions,
                self.add_scope_entities,
                self.tokens_spent,
                self.set_status is not None,
                self.advance_round,
            )
        )

    def summary(self) -> str:
        """One-line description, for logs and the version history."""
        parts = []
        if self.add_evidence:
            parts.append(f"+{len(self.add_evidence)} evidence")
        if self.add_hypotheses:
            parts.append(f"+{len(self.add_hypotheses)} hypotheses")
        if self.rescore_hypotheses:
            parts.append(f"~{len(self.rescore_hypotheses)} rescored")
        if self.open_questions:
            parts.append(f"+{len(self.open_questions)} questions")
        if self.close_questions:
            parts.append(f"-{len(self.close_questions)} questions")
        if self.add_scope_entities:
            parts.append(f"+{len(self.add_scope_entities)} scope")
        if self.set_status is not None:
            parts.append(f"status={self.set_status.value}")
        return ", ".join(parts) if parts else "no changes"


def _merge_evidence(
    existing: dict[str, Evidence],
    incoming: tuple[Evidence, ...],
) -> dict[str, Evidence]:
    """Merge *incoming* evidence into *existing*, deduplicating by identifier.

    When the same observation arrives twice, the more confident reading wins and ties keep
    the record already present. Evidence identifiers are derived from the observation
    itself, so a collision means two agents saw the same thing - the question is only which
    reading of it to keep, and the better-supported one is what a human would act on.

    Deterministic because patches are applied in version order, so "which arrived first"
    is a fixed fact rather than a race.
    """
    merged = dict(existing)
    for item in incoming:
        current = merged.get(item.id)
        if current is None or item.confidence > current.confidence:
            merged[item.id] = item
    return merged


def _validate_references(
    patch: ContextPatch,
    evidence: dict[str, Evidence],
    hypotheses: dict[str, Hypothesis],
    open_questions: dict[str, Question],
) -> None:
    """Check that everything the patch points at actually exists.

    Evidence is validated against the post-merge set, so a patch may add a hypothesis and
    the evidence supporting it in one go - which is the normal case for an analyst.

    Raises:
        PatchValidationError: With every problem found, not just the first. An agent
            retrying after a rejection should not have to rediscover its mistakes one at a
            time.
    """
    problems: list[str] = []

    for hypothesis in patch.add_hypotheses:
        if hypothesis.id in hypotheses:
            problems.append(f"hypothesis {hypothesis.id} already exists; rescore it instead")
        missing = [
            reference
            for reference in (*hypothesis.supporting_evidence, *hypothesis.contradicting_evidence)
            if reference not in evidence
        ]
        if missing:
            problems.append(f"hypothesis {hypothesis.id} cites unknown evidence {sorted(missing)}")

    for rescore in patch.rescore_hypotheses:
        if rescore.hypothesis_id not in hypotheses:
            problems.append(f"cannot rescore unknown hypothesis {rescore.hypothesis_id}")
        missing = [
            reference
            for reference in (*rescore.add_supporting, *rescore.add_contradicting)
            if reference not in evidence
        ]
        if missing:
            problems.append(
                f"rescore of {rescore.hypothesis_id} cites unknown evidence {sorted(missing)}"
            )

    for question in patch.open_questions:
        if question.id in open_questions:
            problems.append(f"question {question.id} is already open")

    for closing in patch.close_questions:
        if closing.question_id not in open_questions:
            problems.append(
                f"cannot close unknown or already-closed question {closing.question_id}"
            )

    seen_evidence: set[str] = set()
    for item in patch.add_evidence:
        if item.id in seen_evidence:
            problems.append(f"patch adds evidence {item.id} twice")
        seen_evidence.add(item.id)

    if problems:
        raise PatchValidationError("; ".join(problems))


def _apply_rescores(
    hypotheses: dict[str, Hypothesis],
    rescores: tuple[HypothesisRescore, ...],
) -> dict[str, Hypothesis]:
    """Apply score and evidence-link updates to existing hypotheses."""
    updated = dict(hypotheses)
    for rescore in rescores:
        current = updated[rescore.hypothesis_id]
        supporting = tuple(dict.fromkeys((*current.supporting_evidence, *rescore.add_supporting)))
        contradicting = tuple(
            dict.fromkeys((*current.contradicting_evidence, *rescore.add_contradicting))
        )
        conflict = set(supporting) & set(contradicting)
        if conflict:
            raise PatchValidationError(
                f"rescore of {rescore.hypothesis_id} would make evidence both support and "
                f"contradict it: {sorted(conflict)}"
            )
        updated[rescore.hypothesis_id] = current.model_copy(
            update={
                "score": rescore.score,
                "supporting_evidence": supporting,
                "contradicting_evidence": contradicting,
                "score_factors": {**current.score_factors, **rescore.score_factors},
            }
        )
    return updated


def rebase_patch(patch: ContextPatch, head: InvestigationContext) -> ContextPatch:
    """Rewrite *patch* so it applies cleanly to *head*.

    Bumping the parent version is only half a rebase. A patch built against an older version
    can also have stale *content*: two analysts running concurrently both read version N, so
    neither sees the hypothesis the other is about to add, and whichever loses the race would
    then be re-applied with a hypothesis that now exists.

    What is dropped, and why each is safe to drop:

    * **Hypotheses that now exist.** Another agent asserted the same thing first. Hypotheses
      are identified by what they assert, so this is agreement, not a conflict - and the
      ranker will attach this agent's evidence to the one already on the record.
    * **Questions already open or already closed.** The same question asked twice is one
      question.
    * **Closures of questions no longer open.** Somebody else answered it.
    * **Rescores of hypotheses that no longer exist.**

    Evidence is never dropped: adding an observation that already exists is a merge, which
    is exactly what should happen.

    Returns:
        A patch that targets ``head.version`` and references only things that exist.
    """
    return patch.model_copy(
        update={
            "parent_version": head.version,
            "add_evidence": patch.add_evidence,
            "add_hypotheses": tuple(
                item for item in patch.add_hypotheses if item.id not in head.hypotheses
            ),
            "rescore_hypotheses": tuple(
                item for item in patch.rescore_hypotheses if item.hypothesis_id in head.hypotheses
            ),
            "open_questions": tuple(
                item
                for item in patch.open_questions
                if item.id not in head.open_questions and item.id not in head.closed_questions
            ),
            "close_questions": tuple(
                item for item in patch.close_questions if item.question_id in head.open_questions
            ),
        }
    )


def apply_patch(context: InvestigationContext, patch: ContextPatch) -> InvestigationContext:
    """Return a new context with *patch* applied.

    Pure: no I/O, no mutation of *context*. The returned context has version
    ``context.version + 1``.

    Raises:
        StaleContextPatchError: If the patch was built against a different version.
        PatchValidationError: If the patch is inconsistent or references unknown objects.
    """
    if patch.investigation_id != context.investigation_id:
        raise PatchValidationError(
            f"patch targets investigation {patch.investigation_id} "
            f"but context is {context.investigation_id}"
        )
    if patch.parent_version != context.version:
        raise StaleContextPatchError(expected=patch.parent_version, actual=context.version)

    evidence = _merge_evidence(context.evidence, patch.add_evidence)
    _validate_references(patch, evidence, context.hypotheses, context.open_questions)

    hypotheses = _apply_rescores(context.hypotheses, patch.rescore_hypotheses)
    for hypothesis in patch.add_hypotheses:
        hypotheses[hypothesis.id] = hypothesis

    open_questions = dict(context.open_questions)
    closed_questions = dict(context.closed_questions)
    for question in patch.open_questions:
        open_questions[question.id] = question
    for closing in patch.close_questions:
        question = open_questions.pop(closing.question_id)
        closed_questions[closing.question_id] = question.model_copy(
            update={"answer": closing.answer, "answered_by": closing.answered_by}
        )

    scope = tuple(dict.fromkeys((*context.scope_entities, *patch.add_scope_entities)))

    return context.model_copy(
        update={
            "version": context.version + 1,
            "evidence": evidence,
            "hypotheses": hypotheses,
            "open_questions": open_questions,
            "closed_questions": closed_questions,
            "scope_entities": scope,
            # Clamped at zero: a budget cannot go negative, and an agent overspending is a
            # condition for the runtime to act on, not a number to carry around.
            "remaining_token_budget": max(0, context.remaining_token_budget - patch.tokens_spent),
            "status": patch.set_status if patch.set_status is not None else context.status,
            "round_number": context.round_number + (1 if patch.advance_round else 0),
        }
    )
