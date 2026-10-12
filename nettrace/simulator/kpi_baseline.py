"""Healthy KPI series for every entity in the network.

The baseline is a *pure function* of ``(entity, metric, timestamp)``: there is no random
number generator involved. That property matters more than it first appears.

A scenario degrades KPIs by overwriting samples in a time range, and noise injection
perturbs unrelated entities. If the baseline were drawn from a shared RNG stream, emitting
one extra scenario sample would shift every subsequent baseline value, and "noise does not
change the ground truth" would stop being testable. With a pure baseline, a delta touches
exactly the samples it names and nothing else.
"""

from __future__ import annotations

import hashlib
import math
from datetime import datetime
from typing import Final

import networkx as nx

from nettrace.simulator.ids import EntityKind
from nettrace.simulator.records import METRICS_BY_KIND, KpiSample, Metric
from nettrace.simulator.window import IncidentWindow

#: Values are rounded to this many decimals. Float noise in the last bits would otherwise
#: make byte-level determinism checks fail across platforms.
VALUE_PRECISION: Final = 3

_LINK_BASE_LATENCY_MS: Final = {"fiber": 8.0, "microwave": 14.0}

#: User-plane latency floor for a lightly loaded cell.
_CELL_BASE_LATENCY_MS: Final = 12.0


def _unit_noise(entity: str, metric: Metric, timestamp: datetime) -> float:
    """A stable pseudo-random value in ``[0, 1)`` for one sample.

    Hashing the sample's own coordinates gives reproducible variation without any mutable
    generator state, so the value does not depend on how many samples were produced before.
    """
    key = f"{entity}|{metric.value}|{timestamp.isoformat()}".encode()
    digest = hashlib.blake2b(key, digest_size=8).digest()
    return int.from_bytes(digest, "little") / 2**64


def _diurnal_load(timestamp: datetime) -> float:
    """Traffic load in ``[0, 1]`` following a daily curve.

    Peaks at roughly 20:00 UTC and bottoms out around 08:00, which gives scenarios a
    realistic busy hour to overload and a quiet hour where the same absolute traffic is
    unremarkable.
    """
    hours = timestamp.hour + timestamp.minute / 60
    return 0.5 - 0.5 * math.cos(2 * math.pi * (hours - 8) / 24)


def baseline_value(
    graph: nx.DiGraph,
    entity: str,
    metric: Metric,
    timestamp: datetime,
) -> float:
    """The healthy value of *metric* for *entity* at *timestamp*.

    Raises:
        KeyError: If *entity* is not in the graph.
        ValueError: If *entity*'s kind does not report *metric*.
    """
    attributes = graph.nodes[entity]
    kind = attributes["kind"]
    if metric not in METRICS_BY_KIND[kind]:
        raise ValueError(f"{kind} entities do not report {metric.value}")

    jitter = _unit_noise(entity, metric, timestamp)
    load = _diurnal_load(timestamp)

    match metric:
        case Metric.AVAILABILITY_PCT:
            value = 99.5 + 0.5 * jitter
        case Metric.PRB_UTILIZATION_PCT:
            # Busy-hour utilisation tops out in the high sixties on a healthy cell, which
            # leaves clear headroom below the 90% overload threshold.
            value = 22.0 + 45.0 * load + 6.0 * jitter
        case Metric.THROUGHPUT_MBPS:
            scale = 180.0 if kind == EntityKind.CELL.value else 520.0
            value = scale * (0.25 + 0.7 * load) * (0.92 + 0.16 * jitter)
        case Metric.ACTIVE_USERS:
            value = float(round(40 + 180 * load + 25 * jitter))
        case Metric.LATENCY_MS:
            # Links report transport latency, which depends on the medium. Cells report
            # user-plane latency, which climbs with radio load - that coupling is what
            # makes latency corroborating evidence for a capacity problem.
            if kind == EntityKind.LINK.value:
                base = _LINK_BASE_LATENCY_MS[attributes["medium"]]
                value = base * (0.9 + 0.25 * load) + 1.5 * jitter
            else:
                value = _CELL_BASE_LATENCY_MS * (0.85 + 0.4 * load) + 2.0 * jitter
        case Metric.PACKET_LOSS_PCT:
            value = 0.01 + 0.06 * jitter
        case Metric.TLS_HANDSHAKE_FAILURES:
            # A healthy core sees the occasional client-side failure and nothing more.
            value = float(int(3 * jitter))

    return round(value, VALUE_PRECISION)


def baseline_samples(graph: nx.DiGraph, window: IncidentWindow) -> list[KpiSample]:
    """Every healthy KPI sample for the whole network across *window*.

    Returned in a stable order — entity, then metric, then timestamp — so the Parquet file
    written from it is reproducible.
    """
    samples: list[KpiSample] = []
    timestamps = window.samples()
    for entity in sorted(graph.nodes):
        kind = graph.nodes[entity]["kind"]
        for metric in METRICS_BY_KIND[kind]:
            for timestamp in timestamps:
                samples.append(
                    KpiSample(
                        entity=entity,
                        timestamp=timestamp,
                        metric=metric,
                        value=baseline_value(graph, entity, metric, timestamp),
                    )
                )
    return samples
