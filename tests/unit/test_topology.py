"""Topology structural invariants and serialization round-trip."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nettrace.simulator.ids import CELLS_PER_SITE, EntityKind, is_entity_id, site_of_cell
from nettrace.simulator.topology import (
    CELL_COUNT,
    CORE_COUNT,
    LINK_COUNT,
    SITE_COUNT,
    SITES_PER_LINK,
    ancestors_of,
    build_topology,
    cells_of_site,
    descendants_of,
    links_of_core,
    neighbors_of_site,
    nodes_of_kind,
    parent_of,
    read_topology,
    sites_of_link,
    topology_to_dict,
    write_topology,
)


def test_entity_counts_match_the_specification() -> None:
    graph = build_topology()
    assert len(nodes_of_kind(graph, EntityKind.CORE)) == CORE_COUNT == 3
    assert len(nodes_of_kind(graph, EntityKind.LINK)) == LINK_COUNT == 10
    assert len(nodes_of_kind(graph, EntityKind.SITE)) == SITE_COUNT == 20
    assert len(nodes_of_kind(graph, EntityKind.CELL)) == CELL_COUNT == 60


def test_every_node_identifier_is_well_formed() -> None:
    graph = build_topology()
    assert all(is_entity_id(node) for node in graph.nodes)


def test_the_hierarchy_has_exactly_one_parent_at_every_level() -> None:
    """Each cell, site and link must have exactly one upstream owner.

    Blast-radius reasoning in later milestones assumes a tree. A node with two parents
    would make `ancestors_of` non-deterministic and would let a single fault be attributed
    to two different root entities.
    """
    graph = build_topology()

    for cell in nodes_of_kind(graph, EntityKind.CELL):
        parent = parent_of(graph, cell)
        assert parent == site_of_cell(cell)

    for site in nodes_of_kind(graph, EntityKind.SITE):
        assert parent_of(graph, site) in nodes_of_kind(graph, EntityKind.LINK)

    for link in nodes_of_kind(graph, EntityKind.LINK):
        assert parent_of(graph, link) in nodes_of_kind(graph, EntityKind.CORE)

    for core in nodes_of_kind(graph, EntityKind.CORE):
        assert parent_of(graph, core) is None


def test_children_are_evenly_distributed() -> None:
    graph = build_topology()

    for site in nodes_of_kind(graph, EntityKind.SITE):
        assert len(cells_of_site(graph, site)) == CELLS_PER_SITE

    for link in nodes_of_kind(graph, EntityKind.LINK):
        assert len(sites_of_link(graph, link)) == SITES_PER_LINK == 2

    # 10 links over 3 cores: one core carries four, the others three each.
    carried = sorted(
        len(links_of_core(graph, core)) for core in nodes_of_kind(graph, EntityKind.CORE)
    )
    assert carried == [3, 3, 4]
    assert sum(carried) == LINK_COUNT


def test_every_site_has_two_neighbours_and_adjacency_is_symmetric() -> None:
    graph = build_topology()
    for site in nodes_of_kind(graph, EntityKind.SITE):
        neighbours = neighbors_of_site(graph, site)
        assert len(neighbours) == 2
        assert site not in neighbours
        for neighbour in neighbours:
            assert site in neighbors_of_site(graph, neighbour)


def test_site_adjacency_crosses_transport_links() -> None:
    """At least one neighbour of each site sits behind a different link.

    Scenario 3 relies on this: congestion appearing at a neighbour that does not share the
    failed site's transport path is evidence of traffic redistribution rather than a shared
    upstream fault.
    """
    graph = build_topology()
    for site in nodes_of_kind(graph, EntityKind.SITE):
        own_link = parent_of(graph, site)
        neighbour_links = {parent_of(graph, n) for n in neighbors_of_site(graph, site)}
        assert neighbour_links - {own_link}


def test_descendants_give_the_blast_radius() -> None:
    graph = build_topology()

    site = "site:BLR-014"
    assert descendants_of(graph, site) == cells_of_site(graph, site)
    assert descendants_of(graph, site) == ["cell:BLR-0141", "cell:BLR-0142", "cell:BLR-0143"]

    link = "link:LINK-001"
    downstream = descendants_of(graph, link)
    assert sites_of_link(graph, link) == ["site:BLR-001", "site:BLR-002"]
    # Two sites plus three cells each.
    assert len(downstream) == SITES_PER_LINK * (1 + CELLS_PER_SITE)

    # Every cell in the network hangs off some core.
    core_reach = sum(
        len(descendants_of(graph, core)) for core in nodes_of_kind(graph, EntityKind.CORE)
    )
    assert core_reach == LINK_COUNT + SITE_COUNT + CELL_COUNT


def test_descendants_exclude_sibling_adjacency() -> None:
    """Neighbour edges must not leak into blast radius.

    If they did, a single site outage would appear to affect the entire site ring.
    """
    graph = build_topology()
    downstream = descendants_of(graph, "site:BLR-014")
    assert "site:BLR-013" not in downstream
    assert "site:BLR-015" not in downstream


def test_ancestors_walk_up_to_the_core() -> None:
    graph = build_topology()
    chain = ancestors_of(graph, "cell:BLR-0142")
    assert chain == ["site:BLR-014", "link:LINK-007", "core:CORE-01"]
    assert ancestors_of(graph, "core:CORE-01") == []


def test_parent_of_rejects_an_unknown_entity() -> None:
    graph = build_topology()
    with pytest.raises(KeyError):
        parent_of(graph, "site:BLR-999")


def test_topology_is_a_pure_function() -> None:
    """Two builds must be identical, since the network does not rewire between incidents."""
    assert topology_to_dict(build_topology()) == topology_to_dict(build_topology())


def test_topology_json_round_trips(tmp_path: Path) -> None:
    graph = build_topology()
    path = tmp_path / "topology.json"
    write_topology(graph, path)

    restored = read_topology(path)
    assert topology_to_dict(restored) == topology_to_dict(graph)
    assert set(restored.nodes) == set(graph.nodes)
    assert set(restored.edges) == set(graph.edges)


def test_topology_json_is_byte_stable(tmp_path: Path) -> None:
    """Identical content must produce identical bytes, not merely equal objects.

    The incident generator's determinism guarantee is checked by comparing files, so any
    ordering instability here would surface as a flaky determinism test later.
    """
    first = tmp_path / "a.json"
    second = tmp_path / "b.json"
    write_topology(build_topology(), first)
    write_topology(build_topology(), second)
    assert first.read_bytes() == second.read_bytes()


def test_topology_json_declares_its_counts(tmp_path: Path) -> None:
    path = tmp_path / "topology.json"
    write_topology(build_topology(), path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["counts"] == {"core": 3, "link": 10, "site": 20, "cell": 60}
    assert len(payload["nodes"]) == CORE_COUNT + LINK_COUNT + SITE_COUNT + CELL_COUNT


def test_cell_attributes_expose_prb_capacity() -> None:
    """Scenario 4 needs a capacity figure to push utilisation past 90% of."""
    graph = build_topology()
    for cell in nodes_of_kind(graph, EntityKind.CELL):
        assert graph.nodes[cell]["max_prb"] > 0
        assert graph.nodes[cell]["band"] in {"n78", "n28", "b3"}


def test_some_sites_lack_power_backup_and_some_links_are_microwave() -> None:
    """Scenarios select fault targets by property, so both properties must occur."""
    graph = build_topology()
    sites = nodes_of_kind(graph, EntityKind.SITE)
    assert any(not graph.nodes[s]["power_backup"] for s in sites)
    assert any(graph.nodes[s]["power_backup"] for s in sites)

    links = nodes_of_kind(graph, EntityKind.LINK)
    assert any(graph.nodes[link]["medium"] == "microwave" for link in links)
    assert any(graph.nodes[link]["medium"] == "fiber" for link in links)
