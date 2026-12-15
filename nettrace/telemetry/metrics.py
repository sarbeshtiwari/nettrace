"""Prometheus metrics.

Every metric here answers a question an operator would actually ask during an incident, which
is the filter for whether it earns its place. A metric nobody would look at still costs
cardinality, scrape time and attention.

**Labels are deliberately low-cardinality.** Agent name and scenario are bounded sets.
Investigation id is not, and labelling by it would give Prometheus a new time series per
investigation - which is how a metrics backend gets taken down by its own instrumentation.
Per-investigation detail belongs in traces and in ``agent_steps``, both of which are built
for high cardinality.

Token usage is a histogram rather than a counter. A total tells you what you spent; a
distribution tells you whether the spend is uniform or whether one investigation in twenty is
costing twenty times the rest, which is the question that leads somewhere.
"""

from __future__ import annotations

from typing import Final

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

#: A registry of this project's own, rather than the global default. The default is populated
#: by whatever else happens to be imported, and a test that asserts on a counter should not
#: be reading a value some other module incremented.
REGISTRY: Final = CollectorRegistry()

#: Buckets for an agent step, in seconds. Spread around the range a step actually takes: a
#: tool-only step is sub-second, a step with a model call is seconds, and anything past a
#: minute is heading for its timeout.
_STEP_BUCKETS: Final = (0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 180.0)

#: Buckets for tokens per investigation. Logarithmic, because the interesting question is
#: order of magnitude rather than precision.
_TOKEN_BUCKETS: Final = (1_000, 5_000, 10_000, 25_000, 50_000, 100_000, 200_000, 500_000)


# --- queue and lifecycle -------------------------------------------------------------

queue_depth = Gauge(
    "nettrace_queue_depth",
    "Investigations waiting to be claimed by a worker.",
    registry=REGISTRY,
)

active_investigations = Gauge(
    "nettrace_active_investigations",
    "Investigations currently held by a worker.",
    registry=REGISTRY,
)

investigations_total = Counter(
    "nettrace_investigations_total",
    "Investigations that reached a terminal state, by outcome.",
    labelnames=("outcome",),
    registry=REGISTRY,
)

#: Separate from the generic rejection counter because a full queue is the one rejection an
#: operator can act on directly - by adding workers.
requests_rejected_total = Counter(
    "nettrace_requests_rejected_total",
    "Requests refused before any work began, by reason.",
    labelnames=("reason",),
    registry=REGISTRY,
)


# --- agent steps ----------------------------------------------------------------------

agent_step_duration_seconds = Histogram(
    "nettrace_agent_step_duration_seconds",
    "Wall-clock duration of one agent step.",
    labelnames=("agent",),
    buckets=_STEP_BUCKETS,
    registry=REGISTRY,
)

agent_steps_total = Counter(
    "nettrace_agent_steps_total",
    "Agent steps completed, by agent and status.",
    labelnames=("agent", "status"),
    registry=REGISTRY,
)

#: A model returning unusable output twice is a prompt problem, not a transport problem, and
#: needs to be visible separately from provider failures.
invalid_output_total = Counter(
    "nettrace_invalid_output_total",
    "Agent replies that failed validation even after the repair attempt.",
    labelnames=("agent",),
    registry=REGISTRY,
)


# --- reliability -------------------------------------------------------------------------

retries_total = Counter(
    "nettrace_retries_total",
    "Retry attempts, by what was being retried and why the previous attempt failed.",
    labelnames=("operation", "reason"),
    registry=REGISTRY,
)

timeouts_total = Counter(
    "nettrace_timeouts_total",
    "Operations that exceeded their timeout, by kind.",
    labelnames=("kind",),
    registry=REGISTRY,
)

capacity_rejections_total = Counter(
    "nettrace_capacity_rejections_total",
    "Callers that could not acquire a concurrency slot in time, by resource.",
    labelnames=("resource",),
    registry=REGISTRY,
)

stale_patches_total = Counter(
    "nettrace_stale_patches_total",
    "Context patches rejected because the head had advanced, by author.",
    labelnames=("author",),
    registry=REGISTRY,
)


# --- cost -----------------------------------------------------------------------------------

tokens_per_investigation = Histogram(
    "nettrace_tokens_per_investigation",
    "Total tokens consumed by one investigation.",
    buckets=_TOKEN_BUCKETS,
    registry=REGISTRY,
)

llm_tokens_total = Counter(
    "nettrace_llm_tokens_total",
    "Tokens consumed, by agent and direction.",
    labelnames=("agent", "direction"),
    registry=REGISTRY,
)

llm_calls_total = Counter(
    "nettrace_llm_calls_total",
    "Provider calls, by agent and outcome.",
    labelnames=("agent", "outcome"),
    registry=REGISTRY,
)


def render() -> tuple[bytes, str]:
    """Render the registry for the ``/metrics`` endpoint.

    The content type must match the body. ``generate_latest`` emits the plain text exposition
    format, and declaring OpenMetrics instead would promise a trailing ``# EOF`` that is not
    there - which a strict scraper rejects and a lenient one accepts, making it the kind of
    bug that only appears after the monitoring is relied upon.

    Returns the payload and its content type.
    """
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


def record_step(
    *,
    agent: str,
    status: str,
    duration_seconds: float,
    input_tokens: int = 0,
    output_tokens: int = 0,
    retries: int = 0,
    timed_out: bool = False,
) -> None:
    """Record one completed agent step.

    A single entry point rather than scattered increments, so a step cannot be counted in the
    duration histogram and missed in the status counter - which is how a dashboard ends up
    disagreeing with itself.
    """
    agent_step_duration_seconds.labels(agent=agent).observe(duration_seconds)
    agent_steps_total.labels(agent=agent, status=status).inc()

    if input_tokens:
        llm_tokens_total.labels(agent=agent, direction="input").inc(input_tokens)
    if output_tokens:
        llm_tokens_total.labels(agent=agent, direction="output").inc(output_tokens)
    if retries:
        retries_total.labels(operation=f"agent:{agent}", reason="retryable").inc(retries)
    if timed_out:
        timeouts_total.labels(kind="agent_step").inc()
    if status == "invalid_output":
        invalid_output_total.labels(agent=agent).inc()

    llm_calls_total.labels(agent=agent, outcome="ok" if status == "ok" else "failed").inc()


def record_investigation_finished(*, outcome: str, total_tokens: int) -> None:
    """Record an investigation reaching a terminal state."""
    investigations_total.labels(outcome=outcome).inc()
    if total_tokens:
        tokens_per_investigation.observe(total_tokens)
