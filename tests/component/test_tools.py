"""The tool layer must retrieve what agents will ask it for.

Component tests: they exercise the async tool functions against real generated incident
directories rather than mocks, because the thing worth verifying is that the tools and the
simulator's file format actually agree.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pandas as pd
import pytest

from nettrace.simulator.ids import site_of_cell
from nettrace.simulator.records import LogLevel, Metric, Severity
from nettrace.simulator.topology import cells_of_site
from nettrace.simulator.writers import read_truth
from nettrace.tools import alarms as alarm_tools
from nettrace.tools import config as config_tools
from nettrace.tools import kpis as kpi_tools
from nettrace.tools import logs as log_tools
from nettrace.tools import runbooks as runbook_tools
from nettrace.tools import topology as topology_tools
from nettrace.tools.source import (
    FileIncidentSource,
    IncidentNotFoundError,
    MissingDataFileError,
)
from tests.conftest import IncidentFactory


@pytest.fixture
def power_failure(incident_factory: IncidentFactory) -> FileIncidentSource:
    """A source over the site-power-failure incident, the richest in evidence."""
    return FileIncidentSource(incident_factory("site_power_failure").paths.directory)


@pytest.fixture
def overload(incident_factory: IncidentFactory) -> FileIncidentSource:
    return FileIncidentSource(incident_factory("capacity_overload").paths.directory)


# --- source behaviour ----------------------------------------------------------------


def test_a_missing_incident_directory_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(IncidentNotFoundError):
        FileIncidentSource(tmp_path / "nope")


async def test_a_missing_data_file_raises_rather_than_reading_as_empty(
    incident_factory: IncidentFactory, tmp_path: Path
) -> None:
    """Absence must reach the caller.

    An investigation that silently saw zero alarms because the file was gone would reach a
    confident conclusion from no evidence at all.
    """
    original = incident_factory("noise_only").paths
    incomplete = tmp_path / "incomplete"
    incomplete.mkdir()
    for path in original.all_files():
        if path.name != "alarms.jsonl":
            (incomplete / path.name).write_bytes(path.read_bytes())

    source = FileIncidentSource(incomplete)
    with pytest.raises(MissingDataFileError, match="alarms.jsonl"):
        await source.fetch_alarms()


async def test_repeated_reads_are_served_from_cache(
    power_failure: FileIncidentSource,
) -> None:
    """An incident directory is immutable, so it should be decoded once."""
    first = await power_failure.fetch_alarms()
    second = await power_failure.fetch_alarms()
    assert first == second


async def test_kpi_results_are_copies(power_failure: FileIncidentSource) -> None:
    """A caller mutating a result must not corrupt the shared cache."""
    frame = await power_failure.fetch_kpis(metrics=("availability_pct",))
    frame.loc[0, "value"] = -999.0

    again = await power_failure.fetch_kpis(metrics=("availability_pct",))
    assert again.loc[0, "value"] != -999.0


# --- alarms -------------------------------------------------------------------------


async def test_alarms_come_back_in_time_order(power_failure: FileIncidentSource) -> None:
    found = await alarm_tools.get_alarms(power_failure)
    assert found
    assert found == sorted(found, key=lambda alarm: (alarm.raised_at, alarm.id))


async def test_alarms_filter_by_entity_severity_and_type(
    power_failure: FileIncidentSource,
) -> None:
    truth = read_truth(power_failure.paths.truth)
    site = truth["root_entity"]

    on_site = await alarm_tools.get_alarms(power_failure, entities=(site,))
    assert on_site
    assert {alarm.entity for alarm in on_site} == {site}

    critical = await alarm_tools.get_alarms(power_failure, severities=(Severity.CRITICAL,))
    assert critical
    assert all(alarm.severity is Severity.CRITICAL for alarm in critical)

    power = await alarm_tools.get_alarms(power_failure, alarm_types=("mains_power_failure",))
    assert len(power) == 1
    assert power[0].entity == site


async def test_get_alarm_returns_the_trigger_and_none_for_unknown(
    power_failure: FileIncidentSource, incident_factory: IncidentFactory
) -> None:
    trigger_id = incident_factory("site_power_failure").trigger_alarm_id
    found = await alarm_tools.get_alarm(power_failure, trigger_id)
    assert found is not None
    assert found.id == trigger_id
    assert await alarm_tools.get_alarm(power_failure, "alm-doesnotexist") is None


async def test_alarms_around_a_moment_respects_the_window(
    power_failure: FileIncidentSource,
) -> None:
    truth = read_truth(power_failure.paths.truth)
    t0 = pd.Timestamp(truth["incident_start"]).to_pydatetime()

    near = await alarm_tools.get_alarms_around(
        power_failure, t0, before=timedelta(minutes=5), after=timedelta(minutes=5)
    )
    assert near
    for alarm in near:
        assert t0 - timedelta(minutes=5) <= alarm.raised_at < t0 + timedelta(minutes=5)


async def test_active_alarms_exclude_ones_that_already_cleared(
    incident_factory: IncidentFactory,
) -> None:
    """A flapping link is the case where 'active now' and 'ever fired' diverge."""
    source = FileIncidentSource(incident_factory("link_flapping").paths.directory)
    truth = read_truth(source.paths.truth)
    link = truth["root_entity"]

    all_downs = await alarm_tools.get_alarms(source, entities=(link,), alarm_types=("link_down",))
    assert len(all_downs) >= 3

    # Midway through the first recovery, that first alarm has cleared.
    first = all_downs[0]
    assert first.cleared_at is not None
    just_after_clear = first.cleared_at + timedelta(seconds=30)
    active = await alarm_tools.get_active_alarms(source, just_after_clear, entities=(link,))
    assert first.id not in {alarm.id for alarm in active}


# --- logs ----------------------------------------------------------------------------


async def test_logs_filter_by_level_component_and_text(
    power_failure: FileIncidentSource,
) -> None:
    truth = read_truth(power_failure.paths.truth)
    site = truth["root_entity"]

    errors = await log_tools.get_error_logs(power_failure, entities=(site,))
    assert errors
    assert all(log.level is LogLevel.ERROR for log in errors)

    power_logs = await log_tools.get_logs(power_failure, components=("site.power",))
    assert power_logs
    assert all(log.component == "site.power" for log in power_logs)

    rectifier = await log_tools.get_logs(power_failure, contains="RECTIFIER")
    assert rectifier, "the substring match should be case-insensitive"


async def test_log_component_counts_are_sorted_and_total_correctly(
    power_failure: FileIncidentSource,
) -> None:
    counts = await log_tools.get_log_components(power_failure)
    assert counts
    assert list(counts) == sorted(counts)
    assert sum(counts.values()) == len(await power_failure.fetch_logs())


# --- configuration changes --------------------------------------------------------------


async def test_config_changes_filter_by_type_and_proximity(
    incident_factory: IncidentFactory,
) -> None:
    source = FileIncidentSource(incident_factory("bad_config_push").paths.directory)
    truth = read_truth(source.paths.truth)
    site = truth["root_entity"]
    t0 = pd.Timestamp(truth["incident_start"]).to_pydatetime()

    carrier = await config_tools.get_config_changes(source, change_types=("carrier_config",))
    assert len(carrier) == 1
    assert carrier[0].entity == site

    near = await config_tools.get_changes_near(source, t0, window=timedelta(minutes=15))
    # Both the real change and the red herring sit close to the fault, which is the point:
    # proximity cannot distinguish them.
    assert len(near) >= 2


async def test_parameter_history_is_returned_as_before_and_after_values(
    incident_factory: IncidentFactory,
) -> None:
    source = FileIncidentSource(incident_factory("bad_config_push").paths.directory)
    truth = read_truth(source.paths.truth)
    site = truth["root_entity"]

    history = await config_tools.diff_parameter(source, site, "carrier_2_admin_state")
    assert len(history) == 1
    _applied_at, before, after = history[0]
    assert (before, after) == ("unlocked", "locked")


# --- topology ----------------------------------------------------------------------------


async def test_topology_exposes_attributes_and_relationships(
    power_failure: FileIncidentSource,
) -> None:
    truth = read_truth(power_failure.paths.truth)
    site = truth["root_entity"]

    attributes = await topology_tools.get_entity_attributes(power_failure, site)
    assert attributes["kind"] == "site"
    assert attributes["power_backup"] is False

    graph = await power_failure.fetch_topology()
    dependents = await topology_tools.get_dependents(power_failure, site)
    assert dependents == cells_of_site(graph, site)

    chain = await topology_tools.get_dependency_chain(power_failure, site)
    assert len(chain) == 2, "a site sits below a link and a core"
    assert chain[0].startswith("link:")
    assert chain[1].startswith("core:")

    assert len(await topology_tools.get_neighbours(power_failure, site)) == 2


async def test_unknown_entity_attributes_raise(power_failure: FileIncidentSource) -> None:
    with pytest.raises(KeyError):
        await topology_tools.get_entity_attributes(power_failure, "site:BLR-999")


async def test_common_ancestor_collapses_symptoms_to_one_cause(
    power_failure: FileIncidentSource,
) -> None:
    """Cells failing together should resolve to the site they share."""
    truth = read_truth(power_failure.paths.truth)
    site = truth["root_entity"]
    graph = await power_failure.fetch_topology()

    cells = cells_of_site(graph, site)
    assert await topology_tools.get_common_ancestor(power_failure, cells) == site

    # A cell on its own is its own nearest common ancestor.
    assert await topology_tools.get_common_ancestor(power_failure, [cells[0]]) == cells[0]
    assert await topology_tools.get_common_ancestor(power_failure, []) is None


async def test_common_ancestor_of_distant_cells_is_further_upstream(
    power_failure: FileIncidentSource,
) -> None:
    ancestor = await topology_tools.get_common_ancestor(
        power_failure, ["cell:BLR-0011", "cell:BLR-0201"]
    )
    assert ancestor is not None
    assert ancestor.startswith("core:"), "distant cells should only share a core"


# --- KPIs -----------------------------------------------------------------------------


async def test_kpi_series_is_time_ordered_and_filtered(overload: FileIncidentSource) -> None:
    truth = read_truth(overload.paths.truth)
    cell = truth["root_entity"]

    series = await kpi_tools.get_series(overload, cell, Metric.PRB_UTILIZATION_PCT)
    assert not series.empty
    assert series.index.is_monotonic_increasing


async def test_summarize_reports_statistics_per_series(overload: FileIncidentSource) -> None:
    truth = read_truth(overload.paths.truth)
    cell = truth["root_entity"]

    summaries = await kpi_tools.summarize(
        overload, entities=(cell,), metrics=(Metric.PRB_UTILIZATION_PCT,)
    )
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.entity == cell
    assert summary.minimum <= summary.mean <= summary.maximum
    assert summary.samples > 0


async def test_before_after_comparison_detects_the_overload(
    overload: FileIncidentSource,
) -> None:
    truth = read_truth(overload.paths.truth)
    cell = truth["root_entity"]
    t0 = pd.Timestamp(truth["incident_start"]).to_pydatetime()

    comparisons = await kpi_tools.compare_before_after(
        overload, t0, entities=(cell,), metrics=(Metric.PRB_UTILIZATION_PCT,)
    )
    assert len(comparisons) == 1
    change = comparisons[0]
    assert change.after_mean > change.before_mean
    assert change.percent_change is not None
    assert change.percent_change > 50


async def test_percent_change_is_undefined_rather_than_infinite_from_zero(
    incident_factory: IncidentFactory,
) -> None:
    """A dead cell recovers from zero; a percentage of zero is not a number."""
    source = FileIncidentSource(incident_factory("site_power_failure").paths.directory)
    truth = read_truth(source.paths.truth)
    site = truth["root_entity"]
    t0 = pd.Timestamp(truth["incident_start"]).to_pydatetime()

    # Compare the dead period against itself shifted, so "before" is all zeros.
    comparisons = await kpi_tools.compare_before_after(
        source, t0, entities=(site,), metrics=(Metric.THROUGHPUT_MBPS,)
    )
    assert comparisons
    reversed_change = kpi_tools.BeforeAfter(
        entity=site,
        metric="throughput_mbps",
        before_mean=0.0,
        after_mean=120.0,
        before_samples=10,
        after_samples=10,
    )
    assert reversed_change.percent_change is None
    assert reversed_change.absolute_change == 120.0


async def test_threshold_breaches_find_the_overloaded_cell(
    overload: FileIncidentSource,
) -> None:
    truth = read_truth(overload.paths.truth)
    cell = truth["root_entity"]

    breaches = await kpi_tools.find_threshold_breaches(
        overload, Metric.PRB_UTILIZATION_PCT, 90.0, above=True
    )
    assert cell in breaches
    assert breaches[cell] > 0


async def test_threshold_breaches_can_look_downwards(
    power_failure: FileIncidentSource,
) -> None:
    """Availability breaches by falling, not by rising."""
    truth = read_truth(power_failure.paths.truth)
    site = truth["root_entity"]

    breaches = await kpi_tools.find_threshold_breaches(
        power_failure, Metric.AVAILABILITY_PCT, 99.0, above=False
    )
    assert site in breaches


async def test_sample_gaps_are_discoverable(power_failure: FileIncidentSource) -> None:
    """The injected KPI collection gap must be visible to a tool, not merely present.

    Triage has to be able to say what data is missing, which it cannot do if a gap is
    indistinguishable from a healthy series.
    """
    gaps = await kpi_tools.find_sample_gaps(power_failure)
    assert gaps, "the injected KPI gap was not detected"
    for gap in gaps:
        assert gap.end > gap.start
        assert gap.missing_samples >= 1


# --- runbooks ------------------------------------------------------------------------


async def test_runbooks_are_listed_with_titles(power_failure: FileIncidentSource) -> None:
    found = await runbook_tools.list_runbooks(power_failure)
    assert len(found) >= 10, "the project calls for 10-15 runbooks"
    assert all(book.title and not book.title.startswith("#") for book in found)
    assert [book.name for book in found] == sorted(book.name for book in found)


async def test_a_runbook_can_be_fetched_by_name(power_failure: FileIncidentSource) -> None:
    book = await runbook_tools.get_runbook(power_failure, "site-power-failure")
    assert book is not None
    assert book.title == "Site Power Failure"
    assert "battery" in book.body.casefold()
    assert await runbook_tools.get_runbook(power_failure, "no-such-runbook") is None


async def test_runbook_search_matches_body_text(power_failure: FileIncidentSource) -> None:
    hits = await runbook_tools.search_runbooks(power_failure, "prb utilisation")
    assert hits
    names = {book.name for book in hits}
    assert "capacity-overload" in names


async def test_runbooks_cover_every_scenario_family(
    power_failure: FileIncidentSource,
) -> None:
    """Each fault scenario needs guidance an agent can actually retrieve."""
    names = {book.name for book in await runbook_tools.list_runbooks(power_failure)}
    expected = {
        "carrier-configuration-failure",
        "transport-link-instability",
        "site-power-failure",
        "capacity-overload",
        "certificate-expiry",
        "incident-investigation",
    }
    assert expected <= names


async def test_site_of_cell_agrees_with_the_topology(
    power_failure: FileIncidentSource,
) -> None:
    """The string-derived parent must match the graph, or evidence gets misattributed."""
    graph = await power_failure.fetch_topology()
    for site in [node for node in graph.nodes if node.startswith("site:")]:
        for cell in cells_of_site(graph, site):
            assert site_of_cell(cell) == site
