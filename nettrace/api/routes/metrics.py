"""The API's Prometheus scrape endpoint.

A registry belongs to a process, so this endpoint reports what the *API* did: requests it
refused, and the depth of the shared queue. Everything an investigation does - agent latency,
tokens, retries, timeouts - happens in a worker, and the worker exposes its own endpoint on
``worker_metrics_port`` for Prometheus to scrape separately. Reporting only this one would
leave every agent panel on the dashboard permanently empty.

**Queue depth is read here rather than published by a worker.** It is a property of the
database, not of any process, and sampling it in each worker's poll loop would give as many
differing answers as there are workers. Reading it at scrape time gives one authoritative
value, and it costs one indexed count per scrape interval.

The honest limitation: with several worker processes each keeps its own registry, so a
complete picture needs a scrape per process - which service discovery handles, and which
aggregating inside the application would not, because that would mean inventing numbers.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Response

from nettrace.db.session import session_scope
from nettrace.runtime.queue import queue_depth
from nettrace.telemetry import metrics

logger = logging.getLogger(__name__)

router = APIRouter(tags=["observability"])


@router.get(
    "/metrics",
    summary="Prometheus metrics",
    response_class=Response,
    responses={200: {"content": {"text/plain": {}}, "description": "Metrics exposition"}},
)
async def scrape() -> Response:
    """Render the registry in Prometheus' exposition format."""
    try:
        async with session_scope() as session:
            metrics.queue_depth.set(await queue_depth(session))
    # Broad by design: a database problem must not take the metrics endpoint down with it.
    # Losing visibility at the exact moment something is wrong is the worst possible time,
    # and the counters in this registry do not depend on the database to be accurate.
    except Exception:
        logger.exception("could not sample the queue depth; serving the rest of the registry")

    payload, content_type = metrics.render()
    return Response(content=payload, media_type=content_type)
