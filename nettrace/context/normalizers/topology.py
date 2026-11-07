"""Normalize topology facts into evidence.

Topology is the one source with no timestamp of its own: a site either has battery backup
or it does not, and that was true before the incident started. Facts are therefore stamped
with the investigation's reference time - normally the incident start - so they sort
sensibly alongside measurements and so their evidence identifiers stay stable for a given
investigation.

Only facts that bear on the incident are normalized. Dumping the whole graph into the
context would add 93 entities of which a handful matter, which is exactly the kind of
padding the context-precision metric penalises.
"""

from __future__ import annotations

from datetime import datetime

import networkx as nx

from nettrace.context.normalizers.common import (
    SOURCE_RELIABILITY,
    canonical_entity,
    ensure_utc,
    truncate,
)
from nettrace.context.schemas import Evidence, EvidenceSource, evidence_id
from nettrace.simulator.topology import ancestors_of, descendants_of

PAYLOAD_FILE = "topology.json"


def normalize_entity_attributes(
    graph: nx.DiGraph,
    entity: str,
    *,
    observed_at: datetime,
    produced_by: str,
) -> Evidence:
    """Convert one entity's attributes into evidence.

    These are what let an investigator corroborate a fault from the network model rather
    than from alarm text: that the flapping link is microwave, that the dark site has no
    battery backup.

    Raises:
        KeyError: If *entity* is not in the graph.
    """
    resolved = canonical_entity(entity)
    if resolved not in graph:
        raise KeyError(f"{resolved} is not in the topology")

    moment = ensure_utc(observed_at)
    attributes = dict(graph.nodes[resolved])
    kind = attributes.pop("kind")
    rendered = ", ".join(f"{key}={value}" for key, value in sorted(attributes.items()))

    return Evidence(
        id=evidence_id(EvidenceSource.TOPOLOGY, f"{resolved}:attributes", moment),
        source=EvidenceSource.TOPOLOGY,
        entity=resolved,
        observed_at=moment,
        summary=truncate(f"{kind} attributes: {rendered}"),
        payload_ref=f"{PAYLOAD_FILE}#{resolved}",
        confidence=SOURCE_RELIABILITY["topology"],
        produced_by=produced_by,
    )


def normalize_dependency_chain(
    graph: nx.DiGraph,
    entity: str,
    *,
    observed_at: datetime,
    produced_by: str,
) -> Evidence:
    """Convert an entity's upstream chain into evidence.

    The chain is how a cell-level symptom is traced to a site, link or core cause, so it
    belongs in the context explicitly rather than being re-derived by every agent that
    needs it.
    """
    resolved = canonical_entity(entity)
    if resolved not in graph:
        raise KeyError(f"{resolved} is not in the topology")

    moment = ensure_utc(observed_at)
    chain = ancestors_of(graph, resolved)
    rendered = " -> ".join(chain) if chain else "none (this is a core node)"

    return Evidence(
        id=evidence_id(EvidenceSource.TOPOLOGY, f"{resolved}:ancestors", moment),
        source=EvidenceSource.TOPOLOGY,
        entity=resolved,
        observed_at=moment,
        summary=truncate(f"depends upstream on: {rendered}"),
        payload_ref=f"{PAYLOAD_FILE}#{resolved}",
        confidence=SOURCE_RELIABILITY["topology"],
        produced_by=produced_by,
    )


def normalize_blast_radius(
    graph: nx.DiGraph,
    entity: str,
    *,
    observed_at: datetime,
    produced_by: str,
) -> Evidence:
    """Convert an entity's downstream reach into evidence.

    What a candidate root cause *would* affect if it failed. A hypothesis whose blast radius
    does not cover the entities actually reporting symptoms is contradicted by the topology,
    and that comparison needs the reach recorded to be made at all.
    """
    resolved = canonical_entity(entity)
    if resolved not in graph:
        raise KeyError(f"{resolved} is not in the topology")

    moment = ensure_utc(observed_at)
    downstream = descendants_of(graph, resolved)
    by_kind: dict[str, int] = {}
    for node in downstream:
        node_kind = graph.nodes[node]["kind"]
        by_kind[node_kind] = by_kind.get(node_kind, 0) + 1
    rendered = ", ".join(f"{count} {kind}" for kind, count in sorted(by_kind.items()))

    return Evidence(
        id=evidence_id(EvidenceSource.TOPOLOGY, f"{resolved}:descendants", moment),
        source=EvidenceSource.TOPOLOGY,
        entity=resolved,
        observed_at=moment,
        summary=truncate(
            f"failure here would affect {len(downstream)} entities ({rendered})"
            if downstream
            else "no downstream dependents"
        ),
        payload_ref=f"{PAYLOAD_FILE}#{resolved}",
        confidence=SOURCE_RELIABILITY["topology"],
        produced_by=produced_by,
    )


def normalize_scope(
    graph: nx.DiGraph,
    entities: list[str],
    *,
    observed_at: datetime,
    produced_by: str,
    include_blast_radius: bool = True,
) -> list[Evidence]:
    """Normalize the topology facts relevant to a set of in-scope entities.

    Produces attributes and the dependency chain for each entity, plus its blast radius
    when asked. Returned in a stable order so the resulting patch is reproducible.
    """
    moment = ensure_utc(observed_at)
    produced: list[Evidence] = []
    for entity in sorted(set(entities)):
        produced.append(
            normalize_entity_attributes(graph, entity, observed_at=moment, produced_by=produced_by)
        )
        produced.append(
            normalize_dependency_chain(graph, entity, observed_at=moment, produced_by=produced_by)
        )
        if include_blast_radius:
            produced.append(
                normalize_blast_radius(graph, entity, observed_at=moment, produced_by=produced_by)
            )
    return produced
