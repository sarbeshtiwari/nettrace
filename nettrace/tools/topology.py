"""Topology retrieval tools.

Thin async wrappers over the graph helpers in :mod:`nettrace.simulator.topology`. The
indirection is intentional: agents depend on this module, so the simulator package can be
replaced by a real inventory system without touching agent code.
"""

from __future__ import annotations

from typing import Any

import networkx as nx

from nettrace.simulator import topology as graph_ops
from nettrace.tools.source import IncidentSource


async def get_topology(source: IncidentSource) -> nx.DiGraph:
    """The full network graph."""
    return await source.fetch_topology()


async def get_entity_attributes(source: IncidentSource, entity: str) -> dict[str, Any]:
    """Attributes of one entity, such as a link's medium or a site's power backup.

    Raises:
        KeyError: If *entity* is not in the topology.
    """
    graph = await source.fetch_topology()
    if entity not in graph:
        raise KeyError(f"{entity} is not in the topology")
    return dict(graph.nodes[entity])


async def get_dependents(source: IncidentSource, entity: str) -> list[str]:
    """Everything downstream of *entity*: its blast radius if it fails."""
    graph = await source.fetch_topology()
    return graph_ops.descendants_of(graph, entity)


async def get_dependency_chain(source: IncidentSource, entity: str) -> list[str]:
    """The upstream chain from *entity* to its core, nearest first.

    This is how a cell-level symptom gets traced to a site, link or core cause.
    """
    graph = await source.fetch_topology()
    return graph_ops.ancestors_of(graph, entity)


async def get_neighbours(source: IncidentSource, site: str) -> list[str]:
    """Geographic neighbours of a site, which absorb its traffic when it fails."""
    graph = await source.fetch_topology()
    return graph_ops.neighbors_of_site(graph, site)


async def get_common_ancestor(source: IncidentSource, entities: list[str]) -> str | None:
    """The nearest entity upstream of all of *entities*, or ``None`` if they share none.

    Several cells failing together is ambiguous on its own. If they share a site, the site
    is the likely cause; if their only common ancestor is a core, the fault is probably
    further up. This collapses a list of symptoms into the one entity that could explain
    all of them - deterministic graph work that does not need a model.
    """
    if not entities:
        return None
    graph = await source.fetch_topology()
    chains = [[entity, *graph_ops.ancestors_of(graph, entity)] for entity in entities]
    shared = set(chains[0]).intersection(*(set(chain) for chain in chains[1:]))
    if not shared:
        return None
    # The nearest shared entity is whichever appears earliest in the first chain, since
    # each chain is ordered from the entity upwards.
    return next(entity for entity in chains[0] if entity in shared)
