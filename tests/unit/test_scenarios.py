"""Each scenario must actually contain the evidence it claims to.

These tests are the contract between the simulator and every later milestone: if a scenario
stops emitting its decisive evidence, an investigation cannot reach the right answer, and
the evaluation numbers in milestone 5 would silently measure a broken dataset rather than a
weak investigator.
"""

from __future__ import annotations

import pandas as pd
import pytest

from nettrace.simulator.ids import site_of_cell
from nettrace.simulator.scenarios import scenario_names
from nettrace.simulator.scenarios.noise_only import NO_ROOT_CAUSE
from nettrace.simulator.topology import build_topology, cells_of_site, neighbors_of_site
from nettrace.simulator.writers import read_jsonl, read_kpis, read_truth
from tests.conftest import IncidentFactory

#: Utilisation a KPI analyst treats as overload.
OVERLOAD_THRESHOLD_PCT = 90.0


def _series(frame: pd.DataFrame, entity: str, metric: str, since: pd.Timestamp) -> pd.Series:
    """Values of one metric for one entity at or after *since*."""
    selected = frame[(frame.entity == entity) & (frame.metric == metric)]
    return selected[selected.timestamp >= since].set_index("timestamp").value


# --- cross-cutting -----------------------------------------------------------------


@pytest.mark.parametrize("scenario", scenario_names())
def test_root_cause_type_matches_the_scenario_name(
    scenario: str, incident_factory: IncidentFactory
) -> None:
    """Every scenario reports its own name, except the one with no cause to report."""
    truth = read_truth(incident_factory(scenario).paths.truth)
    expected = NO_ROOT_CAUSE if scenario == "noise_only" else scenario
    assert truth["root_cause_type"] == expected


@pytest.mark.parametrize("scenario", [name for name in scenario_names() if name != "noise_only"])
def test_fault_scenarios_name_a_root_entity_within_their_blast_radius(
    scenario: str, incident_factory: IncidentFactory
) -> None:
    truth = read_truth(incident_factory(scenario).paths.truth)
    assert truth["root_entity"] is not None
    assert truth["root_entity"] in truth["relevant_entities"]


@pytest.mark.parametrize("scenario", [name for name in scenario_names() if name != "noise_only"])
def test_fault_scenarios_raise_an_alarm_inside_their_blast_radius(
    scenario: str, incident_factory: IncidentFactory
) -> None:
    summary = incident_factory(scenario)
    truth = read_truth(summary.paths.truth)
    relevant = set(truth["relevant_entities"])
    alarms = read_jsonl(summary.paths.alarms)
    assert any(alarm["entity"] in relevant for alarm in alarms)


# --- scenario 1: bad configuration push ---------------------------------------------


def test_bad_config_push_links_a_carrier_lock_to_a_dead_cell(
    incident_factory: IncidentFactory,
) -> None:
    summary = incident_factory("bad_config_push")
    truth = read_truth(summary.paths.truth)
    site = truth["root_entity"]
    t0 = pd.Timestamp(truth["incident_start"])

    changes = [c for c in read_jsonl(summary.paths.config_changes) if c["entity"] == site]
    assert len(changes) == 1, "the site should carry exactly one configuration change"
    assert changes[0]["change_type"] == "carrier_config"
    assert changes[0]["value_after"] == "locked"
    assert pd.Timestamp(changes[0]["applied_at"]) == t0

    frame = read_kpis(summary.paths.kpis)
    locked = [c for c in truth["relevant_entities"] if c.startswith("cell:") and c.endswith("2")]
    assert locked, "the carrier-2 cell should be in the blast radius"
    assert (_series(frame, locked[0], "availability_pct", t0) == 0.0).all()
    assert (_series(frame, locked[0], "throughput_mbps", t0) == 0.0).all()

    alarm_types = {a["alarm_type"] for a in read_jsonl(summary.paths.alarms)}
    assert "cell_out_of_service" in alarm_types


def test_bad_config_push_keeps_sibling_cells_below_overload(
    incident_factory: IncidentFactory,
) -> None:
    """Redistributed traffic must not masquerade as a capacity fault."""
    summary = incident_factory("bad_config_push")
    truth = read_truth(summary.paths.truth)
    t0 = pd.Timestamp(truth["incident_start"])
    frame = read_kpis(summary.paths.kpis)

    siblings = [
        c for c in truth["relevant_entities"] if c.startswith("cell:") and not c.endswith("2")
    ]
    for sibling in siblings:
        assert _series(frame, sibling, "prb_utilization_pct", t0).max() < OVERLOAD_THRESHOLD_PCT


# --- scenario 2: link flapping -------------------------------------------------------


def test_link_flapping_raises_repeated_clearing_alarms(
    incident_factory: IncidentFactory,
) -> None:
    summary = incident_factory("link_flapping")
    truth = read_truth(summary.paths.truth)
    link = truth["root_entity"]

    link_alarms = [a for a in read_jsonl(summary.paths.alarms) if a["entity"] == link]
    downs = [a for a in link_alarms if a["alarm_type"] == "link_down"]
    assert len(downs) >= 3, "flapping means several outages, not one"
    assert all(a["cleared_at"] is not None for a in downs), "a flap recovers between outages"
    assert any(a["alarm_type"] == "link_instability" for a in link_alarms)


def test_link_flapping_shows_intermittent_not_sustained_degradation(
    incident_factory: IncidentFactory,
) -> None:
    """The fault must oscillate: some post-incident samples are bad, others are clean.

    A flapping link that degraded every sample would be indistinguishable from an outage,
    which is the thing this scenario exists to contrast with.
    """
    summary = incident_factory("link_flapping")
    truth = read_truth(summary.paths.truth)
    link = truth["root_entity"]
    t0 = pd.Timestamp(truth["incident_start"])
    frame = read_kpis(summary.paths.kpis)

    loss = _series(frame, link, "packet_loss_pct", t0)
    assert loss.max() > 5.0, "outages should produce real packet loss"
    assert loss.min() < 1.0, "the link should also be healthy part of the time"


# --- scenario 3: site power failure ---------------------------------------------------


def test_site_power_failure_takes_every_cell_down(incident_factory: IncidentFactory) -> None:
    summary = incident_factory("site_power_failure")
    truth = read_truth(summary.paths.truth)
    site = truth["root_entity"]
    t0 = pd.Timestamp(truth["incident_start"])
    frame = read_kpis(summary.paths.kpis)
    graph = build_topology()

    assert (_series(frame, site, "availability_pct", t0) == 0.0).all()
    for cell in cells_of_site(graph, site):
        assert (_series(frame, cell, "availability_pct", t0) == 0.0).all()

    alarm_types = {a["alarm_type"] for a in read_jsonl(summary.paths.alarms) if a["entity"] == site}
    assert "mains_power_failure" in alarm_types
    assert "battery_backup_unavailable" in alarm_types


def test_site_power_failure_congests_neighbours_without_overloading_them(
    incident_factory: IncidentFactory,
) -> None:
    summary = incident_factory("site_power_failure")
    truth = read_truth(summary.paths.truth)
    site = truth["root_entity"]
    t0 = pd.Timestamp(truth["incident_start"])
    frame = read_kpis(summary.paths.kpis)
    graph = build_topology()

    neighbours = neighbors_of_site(graph, site)
    assert neighbours
    for neighbour in neighbours:
        for cell in cells_of_site(graph, neighbour):
            utilisation = _series(frame, cell, "prb_utilization_pct", t0)
            assert utilisation.max() < OVERLOAD_THRESHOLD_PCT


def test_site_power_failure_chooses_a_site_without_battery_backup(
    incident_factory: IncidentFactory,
) -> None:
    """The topology must corroborate the fault, not merely host it."""
    truth = read_truth(incident_factory("site_power_failure").paths.truth)
    graph = build_topology()
    assert graph.nodes[truth["root_entity"]]["power_backup"] is False


# --- scenario 4: capacity overload ----------------------------------------------------


def test_capacity_overload_breaches_the_threshold_while_staying_available(
    incident_factory: IncidentFactory,
) -> None:
    summary = incident_factory("capacity_overload")
    truth = read_truth(summary.paths.truth)
    cell = truth["root_entity"]
    t0 = pd.Timestamp(truth["incident_start"])
    frame = read_kpis(summary.paths.kpis)

    assert _series(frame, cell, "prb_utilization_pct", t0).max() > OVERLOAD_THRESHOLD_PCT
    # A full cell is still a working cell. This is what separates overload from failure.
    assert _series(frame, cell, "availability_pct", t0).min() > 99.0
    assert (
        _series(frame, cell, "latency_ms", t0).max() > _series(frame, cell, "latency_ms", t0).min()
    )


def test_capacity_overload_shows_demand_outrunning_throughput(
    incident_factory: IncidentFactory,
) -> None:
    """Users keep arriving while throughput flattens: the signature of saturation."""
    summary = incident_factory("capacity_overload")
    truth = read_truth(summary.paths.truth)
    cell = truth["root_entity"]
    t0 = pd.Timestamp(truth["incident_start"])
    frame = read_kpis(summary.paths.kpis)

    users = _series(frame, cell, "active_users", t0)
    throughput = _series(frame, cell, "throughput_mbps", t0)
    user_growth = users.iloc[-1] / users.iloc[0]
    throughput_growth = throughput.iloc[-1] / throughput.iloc[0]
    assert user_growth > throughput_growth, "throughput should not keep pace with demand"


def test_capacity_overload_has_no_fault_evidence_on_the_affected_cell(
    incident_factory: IncidentFactory,
) -> None:
    """There is no infrastructure fault, so none may be implied by the data.

    If a configuration change or a hardware alarm sat on this cell, the correct answer
    would stop being 'capacity' and the scenario would be testing something else.
    """
    summary = incident_factory("capacity_overload")
    truth = read_truth(summary.paths.truth)
    cell = truth["root_entity"]
    site = site_of_cell(cell)

    changes = read_jsonl(summary.paths.config_changes)
    assert not [c for c in changes if c["entity"] in {cell, site}]

    fault_alarms = {
        "mains_power_failure",
        "link_down",
        "cell_out_of_service",
        "certificate_expired",
    }
    for alarm in read_jsonl(summary.paths.alarms):
        if alarm["entity"] in {cell, site}:
            assert alarm["alarm_type"] not in fault_alarms


# --- scenario 5: expired certificate ---------------------------------------------------


def test_expired_certificate_records_the_expiry_in_the_audit_trail(
    incident_factory: IncidentFactory,
) -> None:
    """The decisive evidence is a configuration record, not an alarm."""
    summary = incident_factory("expired_certificate")
    truth = read_truth(summary.paths.truth)
    core = truth["root_entity"]
    t0 = pd.Timestamp(truth["incident_start"])

    changes = [c for c in read_jsonl(summary.paths.config_changes) if c["entity"] == core]
    assert len(changes) == 1
    assert changes[0]["change_type"] == "tls_certificate"
    # The certificate was issued long before the incident and expires exactly at it.
    assert pd.Timestamp(changes[0]["value_after"]) == t0
    assert pd.Timestamp(changes[0]["applied_at"]) < t0


def test_expired_certificate_spikes_handshake_failures_and_attach_errors(
    incident_factory: IncidentFactory,
) -> None:
    summary = incident_factory("expired_certificate")
    truth = read_truth(summary.paths.truth)
    core = truth["root_entity"]
    t0 = pd.Timestamp(truth["incident_start"])
    frame = read_kpis(summary.paths.kpis)

    failures = frame[(frame.entity == core) & (frame.metric == "tls_handshake_failures")]
    before = failures[failures.timestamp < t0].value.max()
    after = failures[failures.timestamp >= t0].value.max()
    assert before < 10, "a healthy core should see almost no handshake failures"
    assert after > 100, "an expired certificate should fail handshakes in bulk"

    messages = [log["message"] for log in read_jsonl(summary.paths.logs) if log["entity"] == core]
    assert any("expired" in message for message in messages)


def test_expired_certificate_degrades_sites_without_taking_cells_off_air(
    incident_factory: IncidentFactory,
) -> None:
    """Authentication fails while the radio keeps working - the inverse of an outage."""
    summary = incident_factory("expired_certificate")
    truth = read_truth(summary.paths.truth)
    t0 = pd.Timestamp(truth["incident_start"])
    frame = read_kpis(summary.paths.kpis)

    sites = [entity for entity in truth["relevant_entities"] if entity.startswith("site:")]
    assert sites
    for site in sites:
        availability = _series(frame, site, "availability_pct", t0)
        assert 50.0 < availability.min() < 99.0, "degraded, but not down"


# --- scenario 6: noise only --------------------------------------------------------------


def test_noise_only_has_no_root_cause(incident_factory: IncidentFactory) -> None:
    truth = read_truth(incident_factory("noise_only").paths.truth)
    assert truth["root_cause_type"] == NO_ROOT_CAUSE
    assert truth["root_entity"] is None
    assert truth["relevant_entities"] == []


def test_noise_only_keeps_every_kpi_healthy(incident_factory: IncidentFactory) -> None:
    """No metric may breach the thresholds an analyst watches.

    A breach here would make 'no actionable root cause' the wrong answer, and the scenario
    would be penalising an investigator for being right.
    """
    summary = incident_factory("noise_only")
    frame = read_kpis(summary.paths.kpis)

    utilisation = frame[frame.metric == "prb_utilization_pct"].value
    availability = frame[frame.metric == "availability_pct"].value
    loss = frame[frame.metric == "packet_loss_pct"].value

    assert utilisation.max() < OVERLOAD_THRESHOLD_PCT
    assert availability.min() > 95.0
    assert loss.max() < 1.0


def test_noise_only_still_ships_a_triggering_alarm(incident_factory: IncidentFactory) -> None:
    """An investigation has to start somewhere, even when the answer is 'nothing'."""
    summary = incident_factory("noise_only")
    alarms = {alarm["id"]: alarm for alarm in read_jsonl(summary.paths.alarms)}
    trigger = alarms[summary.trigger_alarm_id]
    assert trigger["alarm_type"] == "rf_interference_transient"
    assert trigger["cleared_at"] is not None, "the transient resolves on its own"
