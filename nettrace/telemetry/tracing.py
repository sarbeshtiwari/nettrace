"""OpenTelemetry tracing: one trace per investigation.

The span hierarchy mirrors how the work is actually organised::

    investigation
      agent_step (triage)
        llm_call
      agent_step (kpi_analyst)     <- these four are siblings and genuinely concurrent
        tool_call (compare_before_after)
        llm_call
      ...
      agent_step (hypothesis_ranker)

That shape is the point. A flat log of agent steps tells you a KPI analyst took nine seconds;
a trace tells you eight of them were one tool call, and that the four analysts really did
overlap rather than queueing behind a lock. Both of those were actual bugs in this project,
and the second one - four agents sharing a session, so a row lock serialised what was supposed
to be concurrent - is invisible in logs and obvious in a trace.

**Tracing degrades rather than fails.** With no exporter configured the SDK records spans
into a no-op and nothing breaks, so a developer without a Jaeger container runs the same code
path as production. Making telemetry a hard dependency would mean an observability outage
became an investigation outage.

The attributes recorded are the ones the specification asks for - agent, context version in
and out, model, tokens, retries, timeout status, tool name, duration - because each of them
answers a question that a trace is uniquely able to answer.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Final

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode

logger = logging.getLogger(__name__)

#: Name every span in this project shares as a prefix, so a Jaeger search is scoped.
INSTRUMENTATION_NAME: Final = "nettrace"

_configured = False


def configure_tracing(
    *,
    service_name: str = "nettrace",
    endpoint: str = "",
) -> None:
    """Install the tracer provider, exporting to *endpoint* when one is given.

    Idempotent: a worker that configures tracing and then imports a module that also does
    should end up with one provider, not two feeding duplicate spans to the collector.

    With no endpoint the provider is still installed but exports nowhere. Spans are then
    cheap no-ops and every code path stays identical to production, which is what keeps
    "it only breaks with tracing on" from being possible.
    """
    global _configured
    if _configured:
        return

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))

    if endpoint:
        try:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

            provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True))
            )
            logger.info("exporting traces to %s", endpoint)
        # Broad by design: an unreachable collector, a bad endpoint or a missing gRPC
        # dependency must leave the service running untraced rather than refusing to
        # start. ruff accepts the blind except because the handler logs it with
        # logging.exception.
        except Exception:
            logger.exception("could not configure the trace exporter; continuing untraced")
    else:
        logger.info("no trace endpoint configured; spans are recorded but not exported")

    trace.set_tracer_provider(provider)
    _configured = True


def tracer() -> trace.Tracer:
    """The tracer for this project."""
    return trace.get_tracer(INSTRUMENTATION_NAME)


def current_trace_id() -> str | None:
    """The active trace id as a hex string, for correlating logs with traces.

    A log line carrying the trace id is what turns "something was slow" into "open this
    trace" - without it the two systems have to be joined by timestamp and guesswork.
    """
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None
    return format(context.trace_id, "032x")


@contextmanager
def investigation_span(
    investigation_id: str,
    *,
    incident_path: str = "",
    scenario: str = "",
) -> Iterator[trace.Span]:
    """The root span for one investigation.

    Everything an investigation does hangs off this, which is what makes "show me that
    investigation" a single query in Jaeger rather than a correlation exercise.
    """
    with tracer().start_as_current_span(
        "investigation",
        kind=SpanKind.SERVER,
        attributes={
            "nettrace.investigation_id": investigation_id,
            "nettrace.incident_path": incident_path,
            "nettrace.scenario": scenario,
        },
    ) as span:
        yield span


@contextmanager
def agent_span(agent: str, *, context_version_in: int, round_number: int) -> Iterator[trace.Span]:
    """A span for one agent step.

    The outgoing context version is not known until the patch lands, so it is set on the span
    afterwards by :func:`record_agent_outcome` rather than at creation.
    """
    with tracer().start_as_current_span(
        "agent_step",
        attributes={
            "nettrace.agent": agent,
            "nettrace.context_version_in": context_version_in,
            "nettrace.round": round_number,
        },
    ) as span:
        yield span


def record_agent_outcome(
    span: trace.Span,
    *,
    status: str,
    context_version_out: int,
    input_tokens: int = 0,
    output_tokens: int = 0,
    retries: int = 0,
    timed_out: bool = False,
    repaired: bool = False,
    phantom_references: int = 0,
) -> None:
    """Attach what a step produced to its span."""
    span.set_attribute("nettrace.status", status)
    span.set_attribute("nettrace.context_version_out", context_version_out)
    span.set_attribute("nettrace.tokens.input", input_tokens)
    span.set_attribute("nettrace.tokens.output", output_tokens)
    span.set_attribute("nettrace.retries", retries)
    span.set_attribute("nettrace.timed_out", timed_out)
    span.set_attribute("nettrace.output_repaired", repaired)
    span.set_attribute("nettrace.phantom_references", phantom_references)

    if status != "ok":
        # Marked as an error so a trace search for failures finds the step rather than only
        # the investigation that contained it.
        span.set_status(Status(StatusCode.ERROR, description=status))


@contextmanager
def tool_span(tool: str, *, entity_count: int = 0) -> Iterator[trace.Span]:
    """A span for one tool query.

    These are what reveal where an agent step's time actually went - a step that looks slow
    is usually one tool call that was slow, and nothing short of a trace shows which.
    """
    with tracer().start_as_current_span(
        "tool_call",
        attributes={"nettrace.tool": tool, "nettrace.entity_count": entity_count},
    ) as span:
        yield span


@contextmanager
def llm_span(agent: str, *, model: str, effort: str = "") -> Iterator[trace.Span]:
    """A span for one provider call."""
    with tracer().start_as_current_span(
        "llm_call",
        kind=SpanKind.CLIENT,
        attributes={
            "nettrace.agent": agent,
            "nettrace.model": model,
            "nettrace.effort": effort,
        },
    ) as span:
        yield span


def record_exception(span: trace.Span, error: BaseException) -> None:
    """Attach a failure to a span and mark it errored."""
    span.record_exception(error)
    span.set_status(Status(StatusCode.ERROR, description=str(error)))


def set_attributes(span: trace.Span, attributes: dict[str, Any]) -> None:
    """Set several attributes, skipping any that are ``None``.

    OpenTelemetry rejects null attribute values, and a caller assembling optional fields
    should not have to filter them at every call site.
    """
    for key, value in attributes.items():
        if value is not None:
            span.set_attribute(key, value)
