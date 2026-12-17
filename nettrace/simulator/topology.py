"""The simulated telecom network topology.

The network is a four-layer dependency tree with sibling adjacency between sites::

    core:CORE-01 --carries--> link:LINK-001 --serves--> site:BLR-001 --hosts--> cell:BLR-0011
                                                        site:BLR-001 <-neighbors-> site:BLR-002

``build_topology`` takes no seed and is a pure function. A real network does not rewire
itself between incidents, so holding the structure constant means every generated incident
describes the same network and ground truth stays comparable across scenarios and seeds.
Randomness in NetTrace enters at the scenario layer — which entity faults, when, and with
what noise — never here.

Node attributes are likewise derived from the entity index rather than from a random
number generator. They exist to give agents something realistic to reason about (a
microwave link is plausibly flap-prone; a site without power backup is plausibly the one
that goes dark) and to let scenarios select a fault target by property instead of by
hardcoded identifier.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

import networkx as nx

from nettrace.simulator.ids import (
    CELLS_PER_SITE,
    EntityKind,
    cell_id,
    core_id,
    entity_kind,
    link_id,
    site_id,
)

CORE_COUNT: Final = 3
LINK_COUNT: Final = 10
SITE_COUNT: Final = 20
CELL_COUNT: Final = SITE_COUNT * CELLS_PER_SITE

#: Sites served per transport link. 20 sites over 10 links.
SITES_PER_LINK: Final = SITE_COUNT // LINK_COUNT


class Relation(StrEnum):
    """Edge relations in the topology graph."""

    CARRIES = "carries"
    SERVES = "serves"
    HOSTS = "hosts"
    NEIGHBORS = "neighbors"


_CORE_FUNCTIONS: Final = ("amf", "smf", "upf")
_LINK_MEDIA: Final = ("fiber", "microwave")
_LINK_CAPACITIES_GBPS: Final = (10, 40, 100)
_SITE_VENDORS: Final = ("vendor_a", "vendor_b", "vendor_c")
_CELL_BANDS: Final = ("n78", "n28", "b3")

#: PRB (physical resource block) capacity per band. Scenario 4 drives utilisation of a
#: cell past 90% of this figure.
_BAND_MAX_PRB: Final = {"n78": 273, "n28": 106, "b3": 100}


def build_topology() -> nx.DiGraph:
    """Build the full network graph.

    Returns:
        A directed graph whose nodes carry a ``kind`` attribute plus per-kind attributes,
        and whose edges carry a ``relation`` attribute.
    """
    graph: nx.DiGraph = nx.DiGraph()

    for index in range(1, CORE_COUNT + 1):
        graph.add_node(
            core_id(index),
            kind=EntityKind.CORE.value,
            function=_CORE_FUNCTIONS[(index - 1) % len(_CORE_FUNCTIONS)],
            region="south",
        )

    for index in range(1, LINK_COUNT + 1):
        medium = _LINK_MEDIA[(index - 1) % len(_LINK_MEDIA)]
        graph.add_node(
            link_id(index),
            kind=EntityKind.LINK.value,
            medium=medium,
            capacity_gbps=_LINK_CAPACITIES_GBPS[(index - 1) % len(_LINK_CAPACITIES_GBPS)],
        )
        # Links are spread round-robin across cores, so core 1 carries four links and
        # cores 2 and 3 carry three each.
        parent_core = core_id(((index - 1) % CORE_COUNT) + 1)
        graph.add_edge(parent_core, link_id(index), relation=Relation.CARRIES.value)

    for index in range(1, SITE_COUNT + 1):
        site = site_id(index)
        graph.add_node(
            site,
            kind=EntityKind.SITE.value,
            vendor=_SITE_VENDORS[(index - 1) % len(_SITE_VENDORS)],
            site_type="macro" if index % 4 else "micro",
            # Every fourth site has no battery backup; scenario 3 picks its victim here.
            power_backup=bool(index % 4),
        )
        parent_link = link_id(((index - 1) // SITES_PER_LINK) + 1)
        graph.add_edge(parent_link, site, relation=Relation.SERVES.value)

        for cell_index in range(1, CELLS_PER_SITE + 1):
            band = _CELL_BANDS[(cell_index - 1) % len(_CELL_BANDS)]
            cell = cell_id(site, cell_index)
            graph.add_node(
                cell,
                kind=EntityKind.CELL.value,
                band=band,
                carrier=f"carrier-{cell_index}",
                max_prb=_BAND_MAX_PRB[band],
            )
            graph.add_edge(site, cell, relation=Relation.HOSTS.value)

    _add_site_adjacency(graph)
    return graph


def _add_site_adjacency(graph: nx.DiGraph) -> None:
    """Connect sites in a ring so each has two geographic neighbours.

    A ring is the simplest structure that gives every site the same neighbour count while
    ensuring one neighbour sits on a different transport link — which is what makes
    "traffic shifted to the neighbouring site" a meaningful signal rather than an artefact
    of the two sites sharing a parent.
    """
    for index in range(1, SITE_COUNT + 1):
        current = site_id(index)
        next_index = index % SITE_COUNT + 1
        following = site_id(next_index)
        graph.add_edge(current, following, relation=Relation.NEIGHBORS.value)
        graph.add_edge(following, current, relation=Relation.NEIGHBORS.value)


# --- accessors ---------------------------------------------------------------------
# Scenarios and, from milestone 3, the agent tools navigate the graph through these
# helpers rather than touching edge attributes directly.


def nodes_of_kind(graph: nx.DiGraph, kind: EntityKind) -> list[str]:
    """All entity identifiers of *kind*, in sorted order."""
    return sorted(node for node, data in graph.nodes(data=True) if data["kind"] == kind.value)


def _related(graph: nx.DiGraph, node: str, relation: Relation, *, incoming: bool) -> Iterator[str]:
    edges = graph.in_edges(node, data=True) if incoming else graph.out_edges(node, data=True)
    for source, target, data in edges:
        if data["relation"] == relation.value:
            yield source if incoming else target


def cells_of_site(graph: nx.DiGraph, site: str) -> list[str]:
    """Cells hosted by *site*, sorted."""
    return sorted(_related(graph, site, Relation.HOSTS, incoming=False))


def sites_of_link(graph: nx.DiGraph, link: str) -> list[str]:
    """Sites served by *link*, sorted."""
    return sorted(_related(graph, link, Relation.SERVES, incoming=False))


def links_of_core(graph: nx.DiGraph, core: str) -> list[str]:
    """Links carried by *core*, sorted."""
    return sorted(_related(graph, core, Relation.CARRIES, incoming=False))


def neighbors_of_site(graph: nx.DiGraph, site: str) -> list[str]:
    """Geographic neighbours of *site*, sorted."""
    return sorted(_related(graph, site, Relation.NEIGHBORS, incoming=False))


def parent_of(graph: nx.DiGraph, entity: str) -> str | None:
    """Return the entity directly upstream of *entity*, or ``None`` for a core node.

    Raises:
        KeyError: If *entity* is not in the graph.
    """
    if entity not in graph:
        raise KeyError(entity)
    kind = entity_kind(entity)
    upstream = {
        EntityKind.CELL: Relation.HOSTS,
        EntityKind.SITE: Relation.SERVES,
        EntityKind.LINK: Relation.CARRIES,
    }.get(kind)
    if upstream is None:
        return None
    return next(_related(graph, entity, upstream, incoming=True))


def siblings_of(graph: nx.DiGraph, entity: str) -> list[str]:
    """Entities sharing a parent with *entity*, excluding it, sorted.

    The question an engineer asks first about a cell alarm: did the other cells on this site
    degrade too? Two cells failing together points at the site; one failing alone points at
    the cell. Nothing upstream or downstream of the alarmed entity answers that - only its
    peers do.

    Returns an empty list for a core node, which has no parent and therefore no peers.

    Raises:
        KeyError: If *entity* is not in the graph.
    """
    parent = parent_of(graph, entity)
    if parent is None:
        return []
    hierarchy = (Relation.CARRIES, Relation.SERVES, Relation.HOSTS)
    found: set[str] = set()
    for relation in hierarchy:
        found.update(_related(graph, parent, relation, incoming=False))
    found.discard(entity)
    return sorted(found)


def ancestors_of(graph: nx.DiGraph, entity: str) -> list[str]:
    """Upstream chain from *entity* to its core, nearest first."""
    chain: list[str] = []
    current = parent_of(graph, entity)
    while current is not None:
        chain.append(current)
        current = parent_of(graph, current)
    return chain


def descendants_of(graph: nx.DiGraph, entity: str) -> list[str]:
    """Every entity downstream of *entity*, sorted.

    Used to compute blast radius: the cells affected by a site outage, or the sites
    affected by a link fault.
    """
    found: set[str] = set()
    frontier = [entity]
    hierarchy = (Relation.CARRIES, Relation.SERVES, Relation.HOSTS)
    while frontier:
        node = frontier.pop()
        for relation in hierarchy:
            for child in _related(graph, node, relation, incoming=False):
                if child not in found:
                    found.add(child)
                    frontier.append(child)
    return sorted(found)


# --- serialization -----------------------------------------------------------------


def topology_to_dict(graph: nx.DiGraph) -> dict[str, Any]:
    """Serialize *graph* to a JSON-ready dict with stable ordering.

    Nodes and edges are sorted so the rendered file is byte-identical across runs, which
    is what makes the incident generator's determinism test meaningful.
    """
    nodes = []
    for node in sorted(graph.nodes):
        data = dict(graph.nodes[node])
        kind = data.pop("kind")
        nodes.append({"id": node, "kind": kind, "attributes": dict(sorted(data.items()))})

    edges = [
        {"source": source, "target": target, "relation": graph.edges[source, target]["relation"]}
        for source, target in sorted(graph.edges)
    ]

    return {
        "schema_version": 1,
        "counts": {
            EntityKind.CORE.value: CORE_COUNT,
            EntityKind.LINK.value: LINK_COUNT,
            EntityKind.SITE.value: SITE_COUNT,
            EntityKind.CELL.value: CELL_COUNT,
        },
        "nodes": nodes,
        "edges": edges,
    }


def topology_from_dict(payload: dict[str, Any]) -> nx.DiGraph:
    """Rebuild a graph from :func:`topology_to_dict` output."""
    graph: nx.DiGraph = nx.DiGraph()
    for node in payload["nodes"]:
        graph.add_node(node["id"], kind=node["kind"], **node["attributes"])
    for edge in payload["edges"]:
        graph.add_edge(edge["source"], edge["target"], relation=edge["relation"])
    return graph


def write_topology(graph: nx.DiGraph, path: Path) -> None:
    """Write *graph* to *path* as formatted JSON."""
    path.write_text(
        json.dumps(topology_to_dict(graph), indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


def read_topology(path: Path) -> nx.DiGraph:
    """Read a topology JSON file written by :func:`write_topology`."""
    payload: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return topology_from_dict(payload)
