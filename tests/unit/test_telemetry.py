"""Metrics, tracing and structured logging.

Instrumentation is easy to write and easy to get subtly wrong, and its failures are quiet:
a counter that never increments looks identical to a system that never failed, and a gauge
that only decrements on the happy path drifts upwards until it reads like a load problem.
So these assert on the exported numbers rather than on the calls that produced them.

Tracing is tested against an in-memory exporter. The alternative - a running Jaeger - would
make the suite depend on a container to answer a question about span structure, and span
structure is what the assertions are actually about.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from nettrace.telemetry import metrics, tracing
from nettrace.telemetry.logging import (
    InvestigationFilter,
    configure_logging,
    event,
    investigation_context,
    log_context,
)


def _sample(name: str, **labels: str) -> float:
    """Read one sample out of the registry, or 0.0 when it has never been set."""
    value = metrics.REGISTRY.get_sample_value(name, labels or None)
    return 0.0 if value is None else value


# --- metrics -------------------------------------------------------------------------


def test_a_recorded_step_lands_in_both_the_histogram_and_the_counter() -> None:
    """One entry point, so a step cannot be counted in one place and missed in the other.

    A dashboard whose latency panel and whose throughput panel disagree is worse than no
    dashboard, because it costs an investigation of its own.
    """
    before = _sample("nettrace_agent_steps_total", agent="probe_agent", status="ok")

    metrics.record_step(
        agent="probe_agent",
        status="ok",
        duration_seconds=1.5,
        input_tokens=120,
        output_tokens=40,
    )

    assert _sample("nettrace_agent_steps_total", agent="probe_agent", status="ok") == before + 1
    assert _sample("nettrace_agent_step_duration_seconds_count", agent="probe_agent") >= 1
    assert _sample("nettrace_llm_tokens_total", agent="probe_agent", direction="input") >= 120
    assert _sample("nettrace_llm_tokens_total", agent="probe_agent", direction="output") >= 40


def test_a_step_with_no_tokens_does_not_record_a_zero_token_sample() -> None:
    """A step that made no model call is not a step that used zero tokens.

    Recording the zero would drag the per-agent token average towards nothing and hide the
    cost of the agents that do call a model.
    """
    metrics.record_step(agent="tokenless_agent", status="ok", duration_seconds=0.2)
    assert (
        metrics.REGISTRY.get_sample_value(
            "nettrace_llm_tokens_total", {"agent": "tokenless_agent", "direction": "input"}
        )
        is None
    )


def test_retries_and_timeouts_are_counted_from_the_step_record() -> None:
    retries_before = _sample(
        "nettrace_retries_total", operation="agent:retry_agent", reason="retryable"
    )
    timeouts_before = _sample("nettrace_timeouts_total", kind="agent_step")

    metrics.record_step(
        agent="retry_agent",
        status="provider_error",
        duration_seconds=4.0,
        retries=2,
        timed_out=True,
    )

    assert (
        _sample("nettrace_retries_total", operation="agent:retry_agent", reason="retryable")
        == retries_before + 2
    )
    assert _sample("nettrace_timeouts_total", kind="agent_step") == timeouts_before + 1


def test_invalid_output_is_counted_separately_from_provider_failure() -> None:
    """A model returning unusable output twice is a prompt problem, not a transport one."""
    before = _sample("nettrace_invalid_output_total", agent="confused_agent")
    metrics.record_step(agent="confused_agent", status="invalid_output", duration_seconds=2.0)
    assert _sample("nettrace_invalid_output_total", agent="confused_agent") == before + 1


def test_a_finished_investigation_is_counted_with_its_token_cost() -> None:
    before = _sample("nettrace_investigations_total", outcome="completed")
    count_before = _sample("nettrace_tokens_per_investigation_count")

    metrics.record_investigation_finished(outcome="completed", total_tokens=34_000)

    assert _sample("nettrace_investigations_total", outcome="completed") == before + 1
    assert _sample("nettrace_tokens_per_investigation_count") == count_before + 1


def test_metrics_render_in_the_prometheus_exposition_format() -> None:
    metrics.record_step(agent="render_probe", status="ok", duration_seconds=0.1)
    payload, content_type = metrics.render()
    text = payload.decode()

    assert "text/plain" in content_type
    assert "nettrace_agent_steps_total" in text
    # HELP and TYPE lines are what make a metric legible in Prometheus' own UI.
    assert "# HELP nettrace_queue_depth" in text


def test_the_registry_is_private_to_this_project() -> None:
    """Not the global default, which is populated by whatever else happens to be imported.

    A test asserting on a counter should not be reading a value some other library
    incremented - and the scrape output should not carry another library's metrics either.
    """
    from prometheus_client import REGISTRY as GLOBAL_REGISTRY

    assert metrics.REGISTRY is not GLOBAL_REGISTRY
    assert GLOBAL_REGISTRY.get_sample_value("nettrace_queue_depth") is None


# --- tracing -------------------------------------------------------------------------


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    """Capture spans in memory for the duration of one test.

    The provider is swapped on the module's own ``tracer()`` rather than installed globally:
    ``trace.set_tracer_provider`` refuses to replace an existing provider, so a test that
    set one would silently leak into every later test in the process.
    """
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    original = tracing.tracer
    tracing.tracer = lambda: provider.get_tracer("test")
    try:
        yield exporter
    finally:
        tracing.tracer = original
        provider.shutdown()


def test_agent_steps_nest_inside_the_investigation_span(spans: InMemorySpanExporter) -> None:
    """The hierarchy is the point.

    A flat log says a KPI analyst took nine seconds; a trace says eight of them were one tool
    call. Both of those were real bugs here, and the nesting is what made the second visible.
    """
    with (
        tracing.investigation_span("inv-1", scenario="link_flapping"),
        tracing.agent_span("kpi_analyst", context_version_in=3, round_number=1),
        tracing.tool_span("kpi_analyst.collect", entity_count=12),
    ):
        pass

    finished = {span.name: span for span in spans.get_finished_spans()}
    assert set(finished) == {"investigation", "agent_step", "tool_call"}

    investigation = finished["investigation"]
    agent_step = finished["agent_step"]
    tool_call = finished["tool_call"]

    assert agent_step.parent is not None
    assert agent_step.parent.span_id == investigation.context.span_id
    assert tool_call.parent is not None
    assert tool_call.parent.span_id == agent_step.context.span_id
    # One trace per investigation, which is what makes "show me that investigation" a single
    # query rather than a correlation exercise.
    assert tool_call.context.trace_id == investigation.context.trace_id


def test_a_step_outcome_is_attached_to_its_span(spans: InMemorySpanExporter) -> None:
    with tracing.agent_span("ranker", context_version_in=5, round_number=2) as span:
        tracing.record_agent_outcome(
            span,
            status="ok",
            context_version_out=6,
            input_tokens=900,
            output_tokens=150,
            retries=1,
        )

    attributes = spans.get_finished_spans()[0].attributes or {}
    assert attributes["nettrace.agent"] == "ranker"
    assert attributes["nettrace.context_version_in"] == 5
    assert attributes["nettrace.context_version_out"] == 6
    assert attributes["nettrace.retries"] == 1
    assert attributes["nettrace.tokens.input"] == 900


def test_a_failed_step_marks_its_span_as_an_error(spans: InMemorySpanExporter) -> None:
    """So a trace search for failures finds the step, not only the investigation."""
    with tracing.agent_span("log_analyst", context_version_in=1, round_number=1) as span:
        tracing.record_agent_outcome(span, status="provider_error", context_version_out=1)

    recorded = spans.get_finished_spans()[0]
    assert recorded.status.is_ok is False
    assert recorded.status.description == "provider_error"


def test_an_exception_is_recorded_on_the_span(spans: InMemorySpanExporter) -> None:
    with tracing.investigation_span("inv-2") as span:
        tracing.record_exception(span, RuntimeError("the worker died"))

    recorded = spans.get_finished_spans()[0]
    assert recorded.status.is_ok is False
    assert [item.name for item in recorded.events] == ["exception"]


def test_null_attributes_are_skipped(spans: InMemorySpanExporter) -> None:
    """OpenTelemetry rejects null values, and optional fields should not have to be
    filtered at every call site."""
    with tracing.investigation_span("inv-3") as span:
        tracing.set_attributes(span, {"nettrace.present": "yes", "nettrace.absent": None})

    attributes = spans.get_finished_spans()[0].attributes or {}
    assert attributes["nettrace.present"] == "yes"
    assert "nettrace.absent" not in attributes


def test_configuring_tracing_without_an_endpoint_does_not_fail() -> None:
    """A developer with no Jaeger container runs the same code path as production.

    Making telemetry a hard dependency would turn an observability outage into an
    investigation outage.
    """
    tracing.configure_tracing(service_name="nettrace-test", endpoint="")
    assert tracing.tracer() is not None


def test_the_trace_id_is_absent_outside_a_span() -> None:
    assert tracing.current_trace_id() is None


# --- structured logging ------------------------------------------------------------


@pytest.fixture
def captured_context(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """caplog, with the investigation filter installed on its handler.

    The filter is attached to the application's own handler rather than to a logger, because
    a logger-level filter only sees records created by that logger and not ones propagated
    from its children - which is every record this project emits. pytest's capture handler
    is a different handler, so it needs the filter installed explicitly; without this the
    test would assert on records that never passed through the code under test.
    """
    caplog.handler.addFilter(InvestigationFilter())
    return caplog


def test_log_records_carry_the_investigation_context(
    captured_context: pytest.LogCaptureFixture,
) -> None:
    """Without this, correlating a log line to an investigation means guessing by
    timestamp."""
    caplog = captured_context
    logger = logging.getLogger("nettrace.test.context")

    with caplog.at_level(logging.INFO), investigation_context("inv-7", context_version=4):
        event(logger, "patch_applied", "applied a patch", author="triage")

    record = caplog.records[-1]
    assert record.investigation_id == "inv-7"  # type: ignore[attr-defined]
    assert record.context_version == 4  # type: ignore[attr-defined]
    assert record.event_type == "patch_applied"  # type: ignore[attr-defined]
    assert record.author == "triage"  # type: ignore[attr-defined]


def test_nested_contexts_merge_rather_than_replace(
    captured_context: pytest.LogCaptureFixture,
) -> None:
    """An agent's context must not erase the investigation's: a line tagged with the agent
    and not the investigation cannot be grouped with the rest of the run."""
    caplog = captured_context
    logger = logging.getLogger("nettrace.test.nesting")

    with (
        caplog.at_level(logging.INFO),
        log_context(investigation_id="inv-8"),
        log_context(agent="writer"),
    ):
        logger.info("writing")

    record = caplog.records[-1]
    assert record.investigation_id == "inv-8"  # type: ignore[attr-defined]
    assert record.agent == "writer"  # type: ignore[attr-defined]


def test_a_context_is_removed_when_its_block_ends(
    captured_context: pytest.LogCaptureFixture,
) -> None:
    """A leaked context attributes later lines to an investigation that already finished."""
    caplog = captured_context
    logger = logging.getLogger("nettrace.test.cleanup")

    with caplog.at_level(logging.INFO):
        with log_context(investigation_id="inv-9"):
            logger.info("inside")
        logger.info("outside")

    assert caplog.records[-2].investigation_id == "inv-9"  # type: ignore[attr-defined]
    assert not hasattr(caplog.records[-1], "investigation_id")


def test_json_logging_emits_one_parsable_object_per_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """JSON because that is what a log shipper can query; one line because that is what it
    can split on."""
    configure_logging(level="INFO", json_output=True)
    logger = logging.getLogger("nettrace.test.json")

    with investigation_context("inv-10", agent="triage"):
        event(logger, "agent_step", "triage finished", status="ok")

    captured = capsys.readouterr()
    line = next(item for item in captured.out.splitlines() if "agent_step" in item)
    payload = json.loads(line)

    assert payload["event_type"] == "agent_step"
    assert payload["investigation_id"] == "inv-10"
    assert payload["agent"] == "triage"
    assert payload["status"] == "ok"
    assert payload["message"] == "triage finished"

    # Leave the suite's logging as it found it.
    configure_logging(level="INFO", json_output=False)


def test_the_trace_id_reaches_the_log_record(
    captured_context: pytest.LogCaptureFixture,
) -> None:
    """The join between a slow log line and the trace that explains it.

    Without the trace id on the record, a slow investigation found in Grafana and the span
    that explains it are joined by timestamp and hope.
    """
    caplog = captured_context
    tracing.configure_tracing(service_name="nettrace-test", endpoint="")
    logger = logging.getLogger("nettrace.test.trace")

    with caplog.at_level(logging.INFO), tracing.investigation_span("inv-11"):
        in_span = tracing.current_trace_id()
        logger.info("inside the span")

    assert in_span is not None
    assert caplog.records[-1].trace_id == in_span  # type: ignore[attr-defined]
