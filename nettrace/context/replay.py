"""Replay and diff over the context version history.

Two questions this answers, both of which a human asks when auditing an investigation:
*what did the context look like when that agent ran*, and *what exactly did it change*.

Diffing is computed from two reconstructed contexts rather than read off the patch. The
patch says what an agent *asked* for; the diff says what actually happened. Those differ
whenever a merge rule intervenes - evidence that deduplicated onto an existing record, or a
re-added observation that lost to a more confident reading - and when debugging a surprising
head, the second question is the one worth answering.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from nettrace.context.patches import ContextPatch, apply_patch
from nettrace.context.schemas import (
    Evidence,
    Hypothesis,
    InvestigationContext,
    InvestigationStatus,
    Question,
)
from nettrace.context.versions import ContextService


@dataclass(frozen=True, slots=True)
class EvidenceChange:
    """One piece of evidence whose stored record changed between two versions."""

    before: Evidence
    after: Evidence


@dataclass(frozen=True, slots=True)
class HypothesisChange:
    """One hypothesis whose score or evidence links changed."""

    before: Hypothesis
    after: Hypothesis

    @property
    def score_delta(self) -> float:
        return round(self.after.score - self.before.score, 4)


@dataclass(frozen=True, slots=True)
class ContextDiff:
    """What changed between two versions of one context."""

    investigation_id: str
    from_version: int
    to_version: int

    evidence_added: tuple[Evidence, ...] = ()
    evidence_updated: tuple[EvidenceChange, ...] = ()
    evidence_removed: tuple[Evidence, ...] = ()

    hypotheses_added: tuple[Hypothesis, ...] = ()
    hypotheses_updated: tuple[HypothesisChange, ...] = ()

    questions_opened: tuple[Question, ...] = ()
    questions_closed: tuple[Question, ...] = ()

    scope_added: tuple[str, ...] = ()
    status_change: tuple[InvestigationStatus, InvestigationStatus] | None = None
    tokens_spent: int = 0
    rounds_advanced: int = 0

    authors: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        """Whether nothing changed between the two versions."""
        return not any(
            (
                self.evidence_added,
                self.evidence_updated,
                self.evidence_removed,
                self.hypotheses_added,
                self.hypotheses_updated,
                self.questions_opened,
                self.questions_closed,
                self.scope_added,
                self.status_change is not None,
                self.tokens_spent,
                self.rounds_advanced,
            )
        )

    def summary(self) -> str:
        """One-line description of the diff."""
        parts: list[str] = []
        if self.evidence_added:
            parts.append(f"+{len(self.evidence_added)} evidence")
        if self.evidence_updated:
            parts.append(f"~{len(self.evidence_updated)} evidence updated")
        if self.evidence_removed:
            parts.append(f"-{len(self.evidence_removed)} evidence")
        if self.hypotheses_added:
            parts.append(f"+{len(self.hypotheses_added)} hypotheses")
        if self.hypotheses_updated:
            parts.append(f"~{len(self.hypotheses_updated)} rescored")
        if self.questions_opened:
            parts.append(f"+{len(self.questions_opened)} questions")
        if self.questions_closed:
            parts.append(f"-{len(self.questions_closed)} questions")
        if self.scope_added:
            parts.append(f"+{len(self.scope_added)} scope")
        if self.status_change is not None:
            parts.append(f"status {self.status_change[0].value} -> {self.status_change[1].value}")
        if self.tokens_spent:
            parts.append(f"{self.tokens_spent} tokens")
        return ", ".join(parts) if parts else "no changes"


def diff_contexts(before: InvestigationContext, after: InvestigationContext) -> ContextDiff:
    """Compare two reconstructed contexts.

    Pure, and usable on any two contexts for the same investigation - not only on adjacent
    versions.

    Raises:
        ValueError: If the contexts belong to different investigations.
    """
    if before.investigation_id != after.investigation_id:
        raise ValueError(
            f"cannot diff contexts of different investigations: "
            f"{before.investigation_id} and {after.investigation_id}"
        )

    added = tuple(after.evidence[key] for key in sorted(set(after.evidence) - set(before.evidence)))
    removed = tuple(
        before.evidence[key] for key in sorted(set(before.evidence) - set(after.evidence))
    )
    updated = tuple(
        EvidenceChange(before=before.evidence[key], after=after.evidence[key])
        for key in sorted(set(before.evidence) & set(after.evidence))
        if before.evidence[key] != after.evidence[key]
    )

    hypotheses_added = tuple(
        after.hypotheses[key] for key in sorted(set(after.hypotheses) - set(before.hypotheses))
    )
    hypotheses_updated = tuple(
        HypothesisChange(before=before.hypotheses[key], after=after.hypotheses[key])
        for key in sorted(set(before.hypotheses) & set(after.hypotheses))
        if before.hypotheses[key] != after.hypotheses[key]
    )

    opened = tuple(
        after.open_questions[key]
        for key in sorted(set(after.open_questions) - set(before.open_questions))
    )
    closed = tuple(
        after.closed_questions[key]
        for key in sorted(set(after.closed_questions) - set(before.closed_questions))
    )

    scope_added = tuple(
        entity for entity in after.scope_entities if entity not in set(before.scope_entities)
    )

    status_change = (before.status, after.status) if before.status is not after.status else None

    return ContextDiff(
        investigation_id=after.investigation_id,
        from_version=before.version,
        to_version=after.version,
        evidence_added=added,
        evidence_updated=updated,
        evidence_removed=removed,
        hypotheses_added=hypotheses_added,
        hypotheses_updated=hypotheses_updated,
        questions_opened=opened,
        questions_closed=closed,
        scope_added=scope_added,
        status_change=status_change,
        # Budget only ever decreases, so the spend is the drop between the two versions.
        tokens_spent=max(0, before.remaining_token_budget - after.remaining_token_budget),
        rounds_advanced=after.round_number - before.round_number,
    )


async def diff_context_versions(
    service: ContextService,
    investigation_id: str,
    from_version: int,
    to_version: int,
) -> ContextDiff:
    """Diff two stored versions of an investigation's context.

    Raises:
        ContextNotFoundError: If the investigation has no stored context.
        VersionNotFoundError: If either version is outside the recorded history.
    """
    before = await service.get_context_at_version(investigation_id, from_version)
    after = await service.get_context_at_version(investigation_id, to_version)
    diff = diff_contexts(before, after)

    history = await service.list_versions(investigation_id)
    low, high = min(from_version, to_version), max(from_version, to_version)
    authors = tuple(
        dict.fromkeys(
            record.author_agent
            for record in history
            if low < record.version <= high and record.parent_version is not None
        )
    )
    return ContextDiff(
        investigation_id=diff.investigation_id,
        from_version=diff.from_version,
        to_version=diff.to_version,
        evidence_added=diff.evidence_added,
        evidence_updated=diff.evidence_updated,
        evidence_removed=diff.evidence_removed,
        hypotheses_added=diff.hypotheses_added,
        hypotheses_updated=diff.hypotheses_updated,
        questions_opened=diff.questions_opened,
        questions_closed=diff.questions_closed,
        scope_added=diff.scope_added,
        status_change=diff.status_change,
        tokens_spent=diff.tokens_spent,
        rounds_advanced=diff.rounds_advanced,
        authors=authors,
    )


def replay_patches(
    genesis: InvestigationContext,
    patches: Sequence[ContextPatch | Mapping[str, Any]],
) -> InvestigationContext:
    """Fold *patches* over *genesis*, returning the resulting context.

    Exists so replay can be verified without a database: the consistency test builds a
    history in memory, folds it, and compares against the context produced by applying the
    same patches one at a time.
    """
    context = genesis
    for patch in patches:
        validated = patch if isinstance(patch, ContextPatch) else ContextPatch.model_validate(patch)
        context = apply_patch(context, validated)
    return context
