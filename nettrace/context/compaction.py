"""Compaction: shrinking what a handoff carries without losing what it means.

A long investigation accumulates more evidence than fits a prompt. Compaction groups
older, low-signal evidence and replaces each group in the *active* set with one summary.

The important choice here is that **nothing is deleted**. Compacted evidence moves to
``InvestigationContext.archived_evidence``, and the summary names every identifier it
replaced. The constraint "compaction must not silently remove important evidence" then holds
by construction rather than by the policy being careful: a conclusion citing compacted
evidence still resolves through :meth:`InvestigationContext.find_evidence`, and the final
report and the evaluation harness see the complete record.

That works because the resource under pressure is prompt space, not storage. Handoff views
rank only the active set, so archiving reclaims exactly the thing that was scarce.

Three categories are never compacted, regardless of age:

* evidence cited by any hypothesis, because it is carrying a conclusion;
* evidence from sources whose records are individually decisive - a configuration change is
  one row that can explain an entire incident, and summarising it as "3 config changes
  occurred" destroys the finding;
* existing summaries, so a summary of a summary can never bury the chain.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Final

from nettrace.context.schemas import (
    Evidence,
    EvidenceSource,
    InvestigationContext,
    evidence_id,
)

#: Author recorded on summaries produced by compaction.
COMPACTION_AUTHOR: Final = "compaction"

#: Sources whose individual records are decisive and must survive intact.
PROTECTED_SOURCES: Final[frozenset[EvidenceSource]] = frozenset(
    {EvidenceSource.CONFIG_CHANGE, EvidenceSource.TOPOLOGY}
)


@dataclass(frozen=True, slots=True)
class CompactionPolicy:
    """When and how aggressively to compact."""

    #: Compaction does nothing below this many active evidence items. Compacting a small
    #: context costs fidelity and saves nothing worth having.
    trigger_at: int = 60

    #: The newest items are always kept intact. Recent evidence is what the current round is
    #: reasoning about.
    keep_newest: int = 30

    #: Groups smaller than this are left alone: replacing two items with one summary plus
    #: two archived records is not a saving.
    min_group_size: int = 3

    protected_sources: frozenset[EvidenceSource] = PROTECTED_SOURCES


@dataclass(frozen=True, slots=True)
class CompactionReport:
    """What one compaction pass did."""

    active_before: int
    active_after: int
    archived: int
    summaries_created: int
    protected_from_compaction: int
    #: Identifiers that moved into the archive, for assertions and audit.
    archived_ids: frozenset[str] = frozenset()

    @property
    def did_compact(self) -> bool:
        return self.summaries_created > 0

    def summary(self) -> str:
        """One-line description of the pass."""
        if not self.did_compact:
            return f"no compaction: {self.active_before} active evidence items"
        return (
            f"compacted {self.archived} items into {self.summaries_created} summaries; "
            f"active evidence {self.active_before} -> {self.active_after}; "
            f"{self.protected_from_compaction} items protected"
        )


def _summarize_group(group: list[Evidence]) -> Evidence:
    """Collapse one ``(entity, source)`` group into a single summary.

    Confidence is the *minimum* of the group, not the mean. A summary is a weaker statement
    than its strongest member - it has lost the detail that made that member convincing - so
    taking the mean would let a summary inherit confidence it cannot justify.
    """
    ordered = sorted(group, key=lambda item: (item.observed_at, item.id))
    first = ordered[0]
    window_end = max(item.observed_until or item.observed_at for item in ordered)

    distinct = len({item.summary for item in ordered})
    detail = f"{distinct} distinct observation(s)" if distinct > 1 else f"repeated: {first.summary}"
    text = (
        f"{len(ordered)} {first.source.value} observations on {first.entity} between "
        f"{first.observed_at.isoformat()} and {window_end.isoformat()} ({detail}). "
        f"Earliest: {first.summary}"
    )
    if len(text) > 400:
        text = text[:399].rstrip() + "…"

    return Evidence(
        id=evidence_id(
            EvidenceSource.DERIVED,
            f"{first.entity}:{first.source.value}:compacted",
            first.observed_at,
            window_end,
        ),
        source=EvidenceSource.DERIVED,
        entity=first.entity,
        observed_at=first.observed_at,
        observed_until=window_end,
        summary=text,
        # Points at the archive rather than a raw file: the individual records remain
        # reachable by the identifiers in compacted_from.
        payload_ref=f"archived:{len(ordered)} records",
        confidence=min(item.confidence for item in ordered),
        produced_by=COMPACTION_AUTHOR,
        compacted_from=tuple(item.id for item in ordered),
    )


def compact_context(
    context: InvestigationContext,
    policy: CompactionPolicy | None = None,
) -> tuple[InvestigationContext, CompactionReport]:
    """Compact *context*, returning the new context and a report.

    Pure: the input context is not modified. The returned context has the same version -
    compaction is applied by the runtime when building a patch, not by mutating history.

    Returns:
        The compacted context and a description of what happened. When nothing qualifies,
        the original context is returned unchanged alongside a report saying so.
    """
    settings = policy or CompactionPolicy()
    active = context.evidence

    if len(active) < settings.trigger_at:
        return context, CompactionReport(
            active_before=len(active),
            active_after=len(active),
            archived=0,
            summaries_created=0,
            protected_from_compaction=len(active),
        )

    cited = context.referenced_evidence_ids()
    by_recency = sorted(active.values(), key=lambda item: (item.observed_at, item.id), reverse=True)
    newest_ids = {item.id for item in by_recency[: settings.keep_newest]}

    candidates: list[Evidence] = []
    protected = 0
    for item in active.values():
        if (
            item.id in cited
            or item.id in newest_ids
            or item.source in settings.protected_sources
            or item.is_summary
        ):
            protected += 1
            continue
        candidates.append(item)

    grouped: dict[tuple[str, EvidenceSource], list[Evidence]] = defaultdict(list)
    for item in candidates:
        grouped[(item.entity, item.source)].append(item)

    summaries: list[Evidence] = []
    archived_ids: set[str] = set()
    for group_key in sorted(grouped, key=lambda pair: (pair[0], pair[1].value)):
        group = grouped[group_key]
        if len(group) < settings.min_group_size:
            protected += len(group)
            continue
        summaries.append(_summarize_group(group))
        archived_ids.update(item.id for item in group)

    if not summaries:
        return context, CompactionReport(
            active_before=len(active),
            active_after=len(active),
            archived=0,
            summaries_created=0,
            protected_from_compaction=len(active),
        )

    remaining = {
        evidence_key: item
        for evidence_key, item in active.items()
        if evidence_key not in archived_ids
    }
    for summary in summaries:
        remaining[summary.id] = summary

    archived = dict(context.archived_evidence)
    for evidence_key in archived_ids:
        archived[evidence_key] = active[evidence_key]

    compacted = context.model_copy(update={"evidence": remaining, "archived_evidence": archived})
    return compacted, CompactionReport(
        active_before=len(active),
        active_after=len(remaining),
        archived=len(archived_ids),
        summaries_created=len(summaries),
        protected_from_compaction=protected,
        archived_ids=frozenset(archived_ids),
    )
