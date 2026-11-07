"""Normalization: canonical entities, UTC timestamps, stable identifiers, deduplication."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nettrace.context.normalizers.alarms import normalize_alarm, normalize_alarms
from nettrace.context.normalizers.common import (
    SOURCE_RELIABILITY,
    NormalizationError,
    alarm_confidence,
    canonical_entity,
    ensure_utc,
    log_confidence,
    truncate,
)
from nettrace.context.normalizers.config import normalize_config_change
from nettrace.context.normalizers.kpis import (
    normalize_before_after,
    normalize_gap,
    normalize_threshold_breach,
)
from nettrace.context.normalizers.logs import normalize_logs
from nettrace.context.normalizers.topology import (
    normalize_blast_radius,
    normalize_dependency_chain,
    normalize_entity_attributes,
    normalize_scope,
)
from nettrace.context.schemas import EvidenceSource
from nettrace.simulator.records import (
    Alarm,
    ConfigChange,
    LogLevel,
    LogRecord,
    Severity,
)
from nettrace.simulator.topology import build_topology
from nettrace.tools.kpis import BeforeAfter, SampleGap

MOMENT = datetime(2026, 12, 1, 4, 54, tzinfo=UTC)


# --- entity canonicalisation -------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("cell:BLR-0142", "cell:BLR-0142"),
        ("site:BLR-014", "site:BLR-014"),
        # Bare codes, which real fault-management feeds emit without a kind prefix.
        ("BLR-0142", "cell:BLR-0142"),
        ("BLR-014", "site:BLR-014"),
        ("CORE-01", "core:CORE-01"),
        ("LINK-001", "link:LINK-001"),
        ("  blr-0142  ", "cell:BLR-0142"),
    ],
)
def test_entities_resolve_to_canonical_identifiers(raw: str, expected: str) -> None:
    assert canonical_entity(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "nonsense", "zone:BLR-014", "cell:BLR-014", "BLR-14"])
def test_unresolvable_entities_are_rejected(raw: str) -> None:
    """Guessing would attach evidence to the wrong entity, which is worse than refusing it."""
    with pytest.raises(NormalizationError):
        canonical_entity(raw)


# --- timestamps ----------------------------------------------------------------------


def test_naive_timestamps_are_treated_as_utc() -> None:
    naive = datetime(2026, 12, 1, 4, 54)
    assert ensure_utc(naive) == MOMENT


def test_offset_timestamps_are_converted_to_utc() -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    assert ensure_utc(datetime(2026, 12, 1, 10, 24, tzinfo=ist)) == MOMENT


# --- confidence --------------------------------------------------------------------


def test_alarm_confidence_tracks_severity() -> None:
    assert alarm_confidence(Severity.CRITICAL) > alarm_confidence(Severity.MAJOR)
    assert alarm_confidence(Severity.MAJOR) > alarm_confidence(Severity.MINOR)
    assert alarm_confidence(Severity.MINOR) > alarm_confidence(Severity.WARNING)
    assert alarm_confidence(Severity.CRITICAL) <= 1.0


def test_log_confidence_tracks_level() -> None:
    assert log_confidence(LogLevel.ERROR) > log_confidence(LogLevel.WARN)
    assert log_confidence(LogLevel.WARN) > log_confidence(LogLevel.INFO)


def test_the_audit_trail_is_trusted_above_logs() -> None:
    """Source reliability has to be ordered, or weighing contradictory evidence is arbitrary."""
    assert SOURCE_RELIABILITY["topology"] > SOURCE_RELIABILITY["config_change"]
    assert SOURCE_RELIABILITY["config_change"] > SOURCE_RELIABILITY["alarm"]
    assert SOURCE_RELIABILITY["alarm"] > SOURCE_RELIABILITY["kpi"]
    assert SOURCE_RELIABILITY["kpi"] > SOURCE_RELIABILITY["log"]


def test_long_summaries_are_truncated_visibly() -> None:
    assert truncate("x" * 500).endswith("…")
    assert len(truncate("x" * 500)) == 400
    assert truncate("a   b\n c") == "a b c"


# --- alarms -------------------------------------------------------------------------


def _alarm(**overrides: object) -> Alarm:
    defaults = {
        "entity": "cell:BLR-0142",
        "alarm_type": "cell_out_of_service",
        "severity": Severity.CRITICAL,
        "raised_at": MOMENT,
        "text": "Cell is administratively locked",
    }
    return Alarm.create(**{**defaults, **overrides})  # type: ignore[arg-type]


def test_an_alarm_normalizes_into_referenced_evidence() -> None:
    alarm = _alarm()
    evidence = normalize_alarm(alarm, produced_by="alarm_analyst")

    assert evidence.source is EvidenceSource.ALARM
    assert evidence.entity == "cell:BLR-0142"
    assert evidence.observed_at == MOMENT
    assert evidence.payload_ref == f"alarms.jsonl#{alarm.id}"
    assert evidence.produced_by == "alarm_analyst"
    assert "cell_out_of_service" in evidence.summary
    # The raw payload is referenced, never copied.
    assert alarm.text in evidence.summary


def test_an_alarm_identifier_is_stable_once_it_clears() -> None:
    """The decisive dedup case for a flapping link.

    The same alarm is normalized while standing and again after it clears. If the clear
    time were part of the identity, that one alarm would become two pieces of evidence and
    inflate every count resting on them.
    """
    standing = _alarm()
    cleared = standing.model_copy(update={"cleared_at": MOMENT + timedelta(minutes=3)})

    first = normalize_alarm(standing, produced_by="triage")
    second = normalize_alarm(cleared, produced_by="alarm_analyst")

    assert first.id == second.id
    assert first.observed_until is None
    assert second.observed_until == MOMENT + timedelta(minutes=3)
    assert "standing" in first.summary
    assert "cleared" in second.summary


def test_normalizing_the_same_alarm_twice_produces_one_identifier() -> None:
    alarm = _alarm()
    assert normalize_alarm(alarm, produced_by="a").id == normalize_alarm(alarm, produced_by="b").id


def test_different_alarms_get_different_identifiers() -> None:
    first = normalize_alarm(_alarm(), produced_by="a")
    second = normalize_alarm(_alarm(alarm_type="cell_availability_degraded"), produced_by="a")
    third = normalize_alarm(_alarm(raised_at=MOMENT + timedelta(minutes=1)), produced_by="a")
    assert len({first.id, second.id, third.id}) == 3


def test_alarms_normalize_in_time_order() -> None:
    alarms = [
        _alarm(raised_at=MOMENT + timedelta(minutes=offset), alarm_type=f"type_{offset}")
        for offset in (5, 1, 3)
    ]
    normalized = normalize_alarms(alarms, produced_by="alarm_analyst")
    assert [item.observed_at for item in normalized] == sorted(
        item.observed_at for item in normalized
    )


def test_an_alarm_with_a_bare_entity_code_is_canonicalised() -> None:
    evidence = normalize_alarm(_alarm(entity="BLR-0142"), produced_by="a")
    assert evidence.entity == "cell:BLR-0142"


# --- logs ----------------------------------------------------------------------------


def _log(**overrides: object) -> LogRecord:
    defaults = {
        "entity": "cell:BLR-0142",
        "timestamp": MOMENT,
        "level": LogLevel.ERROR,
        "component": "ran.cell_manager",
        "message": "Cell stopped broadcasting",
    }
    return LogRecord.create(**{**defaults, **overrides})  # type: ignore[arg-type]


def test_log_attributes_are_rendered_into_the_summary() -> None:
    record = _log(attributes={"carrier": "carrier-2", "state": "locked"})
    evidence = normalize_logs([record], produced_by="log_analyst")[0]
    assert "carrier=carrier-2" in evidence.summary
    assert "state=locked" in evidence.summary


def test_logs_can_be_filtered_by_minimum_level() -> None:
    """Informational chatter spends context budget on nothing."""
    records = [
        _log(level=LogLevel.INFO, message="health check passed"),
        _log(
            level=LogLevel.WARN, message="counter retried", timestamp=MOMENT + timedelta(minutes=1)
        ),
        _log(
            level=LogLevel.ERROR,
            message="bearers released",
            timestamp=MOMENT + timedelta(minutes=2),
        ),
    ]

    assert len(normalize_logs(records, produced_by="a")) == 3
    assert len(normalize_logs(records, produced_by="a", min_level=LogLevel.WARN)) == 2
    assert len(normalize_logs(records, produced_by="a", min_level=LogLevel.ERROR)) == 1


# --- configuration changes ------------------------------------------------------------


def test_a_config_change_records_both_values() -> None:
    change = ConfigChange.create(
        entity="site:BLR-014",
        applied_at=MOMENT,
        change_type="carrier_config",
        parameter="carrier_2_admin_state",
        value_before="unlocked",
        value_after="locked",
        author="d.rao",
        change_ticket="CHG-46048",
    )
    evidence = normalize_config_change(change, produced_by="config_analyst")

    assert evidence.source is EvidenceSource.CONFIG_CHANGE
    assert "'unlocked' -> 'locked'" in evidence.summary
    assert "CHG-46048" in evidence.summary
    # Confidence reflects audit-trail reliability, not suspicion of causation.
    assert evidence.confidence == SOURCE_RELIABILITY["config_change"]


# --- KPI findings -----------------------------------------------------------------------


def test_a_before_and_after_comparison_normalizes_with_its_window() -> None:
    comparison = BeforeAfter(
        entity="cell:BLR-0142",
        metric="availability_pct",
        before_mean=99.75,
        after_mean=0.0,
        before_samples=36,
        after_samples=12,
    )
    evidence = normalize_before_after(
        comparison,
        window_start=MOMENT - timedelta(hours=3),
        window_end=MOMENT + timedelta(hours=1),
        boundary=MOMENT,
        produced_by="kpi_analyst",
    )

    assert evidence.source is EvidenceSource.KPI
    assert evidence.observed_until == MOMENT + timedelta(hours=1)
    assert "99.75" in evidence.summary
    assert "-100.0%" in evidence.summary
    # The reference names the exact slice, so a reader can re-derive the number.
    assert "cell:BLR-0142/availability_pct@" in evidence.payload_ref


def test_a_comparison_from_a_zero_baseline_reports_an_absolute_move() -> None:
    """A percentage change from nothing is undefined; inventing one would fabricate signal."""
    comparison = BeforeAfter(
        entity="site:BLR-014",
        metric="throughput_mbps",
        before_mean=0.0,
        after_mean=120.0,
        before_samples=12,
        after_samples=12,
    )
    evidence = normalize_before_after(
        comparison,
        window_start=MOMENT,
        window_end=MOMENT + timedelta(hours=1),
        boundary=MOMENT,
        produced_by="kpi_analyst",
    )
    assert "zero baseline" in evidence.summary


def test_the_same_kpi_window_normalizes_to_one_identifier() -> None:
    comparison = BeforeAfter(
        entity="cell:BLR-0142",
        metric="prb_utilization_pct",
        before_mean=30.0,
        after_mean=96.0,
        before_samples=36,
        after_samples=12,
    )
    kwargs = {
        "window_start": MOMENT - timedelta(hours=3),
        "window_end": MOMENT + timedelta(hours=1),
        "boundary": MOMENT,
    }
    first = normalize_before_after(comparison, produced_by="kpi_analyst", **kwargs)  # type: ignore[arg-type]
    second = normalize_before_after(comparison, produced_by="triage", **kwargs)  # type: ignore[arg-type]
    assert first.id == second.id


def test_a_different_kpi_window_normalizes_to_a_different_identifier() -> None:
    """Unlike an alarm, a KPI finding's window is part of what it asserts."""
    comparison = BeforeAfter(
        entity="cell:BLR-0142",
        metric="prb_utilization_pct",
        before_mean=30.0,
        after_mean=96.0,
        before_samples=36,
        after_samples=12,
    )
    narrow = normalize_before_after(
        comparison,
        window_start=MOMENT,
        window_end=MOMENT + timedelta(hours=1),
        boundary=MOMENT,
        produced_by="a",
    )
    wide = normalize_before_after(
        comparison,
        window_start=MOMENT - timedelta(hours=3),
        window_end=MOMENT + timedelta(hours=1),
        boundary=MOMENT,
        produced_by="a",
    )
    assert narrow.id != wide.id


def test_threshold_breach_confidence_scales_with_coverage() -> None:
    """One sample over a line is usually noise; a sustained breach is a condition."""
    common = {
        "entity": "cell:BLR-0142",
        "metric": "prb_utilization_pct",
        "threshold": 90.0,
        "above": True,
        "window_start": MOMENT,
        "window_end": MOMENT + timedelta(hours=1),
        "produced_by": "kpi_analyst",
    }
    brief = normalize_threshold_breach(breaching_samples=1, total_samples=12, **common)  # type: ignore[arg-type]
    sustained = normalize_threshold_breach(breaching_samples=12, total_samples=12, **common)  # type: ignore[arg-type]

    assert sustained.confidence > brief.confidence
    assert "8%" in brief.summary
    assert "100%" in sustained.summary


def test_an_impossible_breach_count_is_rejected() -> None:
    with pytest.raises(ValueError, match="exceeds total_samples"):
        normalize_threshold_breach(
            entity="cell:BLR-0142",
            metric="prb_utilization_pct",
            threshold=90.0,
            breaching_samples=20,
            total_samples=12,
            above=True,
            window_start=MOMENT,
            window_end=MOMENT + timedelta(hours=1),
            produced_by="kpi_analyst",
        )


def test_a_data_gap_normalizes_into_evidence() -> None:
    """Missing data must be visible, or confidence cannot be discounted for it."""
    gap = SampleGap(
        entity="cell:BLR-0142",
        metric="availability_pct",
        start=MOMENT,
        end=MOMENT + timedelta(minutes=30),
        missing_samples=5,
    )
    evidence = normalize_gap(gap, produced_by="kpi_analyst")

    assert evidence.source is EvidenceSource.KPI
    assert "no samples" in evidence.summary
    assert "5 expected sample(s) missing" in evidence.summary
    assert evidence.confidence < SOURCE_RELIABILITY["kpi"]


# --- topology ---------------------------------------------------------------------------


def test_entity_attributes_normalize_into_corroborating_evidence() -> None:
    graph = build_topology()
    evidence = normalize_entity_attributes(
        graph, "link:LINK-002", observed_at=MOMENT, produced_by="triage"
    )
    assert evidence.source is EvidenceSource.TOPOLOGY
    assert "medium=" in evidence.summary
    assert evidence.payload_ref == "topology.json#link:LINK-002"


def test_the_dependency_chain_normalizes_to_the_upstream_path() -> None:
    graph = build_topology()
    evidence = normalize_dependency_chain(
        graph, "cell:BLR-0142", observed_at=MOMENT, produced_by="triage"
    )
    assert "site:BLR-014 -> link:LINK-007 -> core:CORE-01" in evidence.summary


def test_a_core_node_reports_no_upstream_dependency() -> None:
    graph = build_topology()
    evidence = normalize_dependency_chain(
        graph, "core:CORE-01", observed_at=MOMENT, produced_by="triage"
    )
    assert "none (this is a core node)" in evidence.summary


def test_blast_radius_normalizes_to_a_count_by_kind() -> None:
    graph = build_topology()
    evidence = normalize_blast_radius(graph, "site:BLR-014", observed_at=MOMENT, produced_by="a")
    assert "3 entities" in evidence.summary
    assert "3 cell" in evidence.summary


def test_a_cell_has_no_downstream_dependents() -> None:
    graph = build_topology()
    evidence = normalize_blast_radius(graph, "cell:BLR-0142", observed_at=MOMENT, produced_by="a")
    assert "no downstream dependents" in evidence.summary


def test_normalizing_an_unknown_entity_raises() -> None:
    graph = build_topology()
    with pytest.raises(KeyError):
        normalize_entity_attributes(graph, "site:BLR-999", observed_at=MOMENT, produced_by="a")


def test_scope_normalization_produces_three_facts_per_entity() -> None:
    graph = build_topology()
    produced = normalize_scope(
        graph, ["site:BLR-014", "cell:BLR-0142"], observed_at=MOMENT, produced_by="triage"
    )
    assert len(produced) == 6
    assert len({item.id for item in produced}) == 6

    without_radius = normalize_scope(
        graph,
        ["site:BLR-014"],
        observed_at=MOMENT,
        produced_by="triage",
        include_blast_radius=False,
    )
    assert len(without_radius) == 2


def test_scope_normalization_is_stable_and_deduplicated() -> None:
    graph = build_topology()
    first = normalize_scope(
        graph,
        ["cell:BLR-0142", "site:BLR-014", "site:BLR-014"],
        observed_at=MOMENT,
        produced_by="a",
    )
    second = normalize_scope(
        graph, ["site:BLR-014", "cell:BLR-0142"], observed_at=MOMENT, produced_by="a"
    )
    assert [item.id for item in first] == [item.id for item in second]


# --- properties ---------------------------------------------------------------------------


@settings(max_examples=60, deadline=None)
@given(
    site_index=st.integers(min_value=1, max_value=20),
    cell_index=st.integers(min_value=1, max_value=3),
    offset=st.integers(min_value=0, max_value=240),
)
def test_alarm_evidence_identifiers_are_stable_across_repeated_normalization(
    site_index: int, cell_index: int, offset: int
) -> None:
    """Property: identical input always yields the identical identifier.

    This is the acceptance criterion "evidence IDs remain stable", checked across entities
    and timestamps rather than on one hand-picked example.
    """
    entity = f"cell:BLR-{site_index:03d}{cell_index}"
    alarm = _alarm(entity=entity, raised_at=MOMENT + timedelta(minutes=offset))

    identifiers = {normalize_alarm(alarm, produced_by=f"agent-{run}").id for run in range(3)}
    assert len(identifiers) == 1


@settings(max_examples=60, deadline=None)
@given(
    severity=st.sampled_from(list(Severity)),
    level=st.sampled_from(list(LogLevel)),
)
def test_confidence_always_lands_in_the_valid_range(severity: Severity, level: LogLevel) -> None:
    """Property: confidence is a probability, for every severity and level."""
    assert 0.0 < alarm_confidence(severity) <= 1.0
    assert 0.0 < log_confidence(level) <= 1.0
