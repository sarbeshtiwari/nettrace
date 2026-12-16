"""The four specialist analysts.

Alarm, log, KPI and configuration analysts differ in *which tools they run*, not in what
they produce. Each collects evidence from its own source with deterministic tools, is shown
the shared context, and returns findings plus candidate hypotheses. So there is one agent
implementation here and four specifications, rather than four classes that would drift apart.

Each analyst is told what its source is good and bad at. That is not prompt decoration: the
commonest failure in this investigation is an analyst over-reading its own source. Logs
record that something happened, not that it mattered. A configuration change near the
incident is a lead, not a cause - every generated incident contains an innocent one placed
exactly there to catch an analyst that convicts on timing alone.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from nettrace.context.normalizers.alarms import normalize_alarms
from nettrace.context.normalizers.config import normalize_config_changes
from nettrace.context.normalizers.kpis import (
    normalize_before_after,
    normalize_gaps,
    normalize_threshold_breach,
)
from nettrace.context.normalizers.logs import normalize_logs
from nettrace.context.patches import ContextPatch
from nettrace.context.schemas import (
    Evidence,
    EvidenceSource,
    Hypothesis,
    InvestigationContext,
)
from nettrace.graph.agents.base import (
    AgentDeps,
    AgentResult,
    AgentStatus,
    ask_model,
    build_questions,
    empty_patch,
    make_handoff,
    missing_evidence,
    render_view,
    resolve_evidence_ids,
    stable_digest,
)
from nettrace.graph.agents.schemas import AnalystOutput, ProposedHypothesis
from nettrace.runtime.semaphores import CapacityError
from nettrace.runtime.timeouts import collect_with_timeout
from nettrace.simulator.records import LogLevel, Metric
from nettrace.telemetry import metrics
from nettrace.telemetry.tracing import tool_span
from nettrace.tools import alarms as alarm_tools
from nettrace.tools import config as config_tools
from nettrace.tools import kpis as kpi_tools
from nettrace.tools import logs as log_tools

#: Window either side of the incident start that analysts query.
_WINDOW: Final = timedelta(minutes=45)

#: Thresholds the KPI analyst checks. Taken from the KPI baselining runbook so the agent and
#: the documented procedure cannot disagree.
_THRESHOLDS: Final[tuple[tuple[Metric, float, bool], ...]] = (
    (Metric.PRB_UTILIZATION_PCT, 90.0, True),
    (Metric.AVAILABILITY_PCT, 99.0, False),
    (Metric.PACKET_LOSS_PCT, 1.0, True),
)

Collector = Callable[[InvestigationContext, AgentDeps], Awaitable[list[Evidence]]]


@dataclass(frozen=True, slots=True)
class AnalystSpec:
    """One analyst: its name, its source, and what it is told about that source."""

    name: str
    task: str
    guidance: str
    preferred_sources: frozenset[EvidenceSource]
    collect: Collector
    #: Which concurrency limiter this analyst's queries contend for. Declared per spec
    #: because the resources genuinely differ: a KPI query decodes Parquet and is CPU-bound,
    #: while alarm, log and config queries read small JSON files. One shared limit would
    #: either throttle the cheap sources to protect the expensive one, or be set so high it
    #: protects nothing.
    resource: str = "records"


def _scope(context: InvestigationContext, deps: AgentDeps) -> list[str]:
    """Entities this analyst should query, falling back to the whole network if unscoped."""
    if context.scope_entities:
        return [entity for entity in context.scope_entities if entity in deps.graph]
    return sorted(deps.graph.nodes)


async def _collect_alarms(context: InvestigationContext, deps: AgentDeps) -> list[Evidence]:
    """Alarms in scope across the window, plus whatever was active at the incident start."""
    found = await alarm_tools.get_alarms(
        deps.source,
        entities=_scope(context, deps),
        since=deps.incident_start - _WINDOW,
        until=deps.incident_start + _WINDOW,
    )
    # Alarms standing at T0 matter even if they were raised before the window: a link that
    # went down an hour earlier and never cleared is the cause, not background.
    active = await alarm_tools.get_active_alarms(
        deps.source, deps.incident_start, entities=_scope(context, deps)
    )
    return normalize_alarms(
        {alarm.id: alarm for alarm in (*found, *active)}.values(), produced_by="alarm_analyst"
    )


async def _collect_logs(context: InvestigationContext, deps: AgentDeps) -> list[Evidence]:
    """Warning-level and above, in scope, across the window.

    Informational chatter is skipped. Most log lines in a healthy network say nothing about
    the incident, and normalizing all of them spends the context budget on noise - exactly
    what the context-precision metric penalises.
    """
    found = await log_tools.get_logs(
        deps.source,
        entities=_scope(context, deps),
        since=deps.incident_start - _WINDOW,
        until=deps.incident_start + _WINDOW,
        levels=(LogLevel.ERROR, LogLevel.WARN),
    )
    return normalize_logs(found, produced_by="log_analyst")


async def _collect_kpis(context: InvestigationContext, deps: AgentDeps) -> list[Evidence]:
    """Before-and-after comparisons, threshold breaches and collection gaps.

    All three are arithmetic, done in pandas. The model is asked what the numbers mean, never
    to compute them.
    """
    scope = _scope(context, deps)
    window_start = deps.incident_start - timedelta(hours=3)
    window_end = deps.incident_start + timedelta(hours=1)

    collected: list[Evidence] = []

    comparisons = await kpi_tools.compare_before_after(
        deps.source, deps.incident_start, entities=scope
    )
    for comparison in comparisons:
        # Only series that actually moved. A metric flat across the incident is not a
        # finding, and 40 unchanged series would bury the three that matter.
        change = comparison.percent_change
        if change is not None and abs(change) < 10.0:
            continue
        collected.append(
            normalize_before_after(
                comparison,
                window_start=window_start,
                window_end=window_end,
                boundary=deps.incident_start,
                produced_by="kpi_analyst",
            )
        )

    for metric, threshold, above in _THRESHOLDS:
        breaches = await kpi_tools.find_threshold_breaches(
            deps.source,
            metric,
            threshold,
            above=above,
            entities=scope,
            since=deps.incident_start,
            until=window_end,
        )
        for entity, count in breaches.items():
            series = await kpi_tools.get_series(
                deps.source, entity, metric, since=deps.incident_start, until=window_end
            )
            collected.append(
                normalize_threshold_breach(
                    entity=entity,
                    metric=metric.value,
                    threshold=threshold,
                    breaching_samples=count,
                    total_samples=max(count, int(series.size)),
                    above=above,
                    window_start=deps.incident_start,
                    window_end=window_end,
                    produced_by="kpi_analyst",
                )
            )

    gaps = await kpi_tools.find_sample_gaps(deps.source, entities=scope)
    collected.extend(normalize_gaps(gaps, produced_by="kpi_analyst"))

    return collected


async def _collect_config(context: InvestigationContext, deps: AgentDeps) -> list[Evidence]:
    """Configuration changes near the incident, in scope and out of it.

    Deliberately not limited to the scope. A change pushed to an entity triage never
    considered can still be the cause, and the audit trail is small enough to read in full.
    """
    in_scope = await config_tools.get_changes_near(
        deps.source, deps.incident_start, window=_WINDOW, entities=_scope(context, deps)
    )
    everything = await config_tools.get_changes_near(
        deps.source, deps.incident_start, window=_WINDOW
    )
    merged = {change.id: change for change in (*in_scope, *everything)}
    return normalize_config_changes(merged.values(), produced_by="config_analyst")


SPECS: Final[dict[str, AnalystSpec]] = {
    "alarm_analyst": AnalystSpec(
        name="alarm_analyst",
        task="correlate alarms and identify the sequence",
        guidance=(
            "Alarms are thresholded interpretations, not measurements. Judge the SEQUENCE: "
            "what alarmed first, and does anything upstream of the symptom also alarm. "
            "Repeated alarms that clear and re-raise indicate flapping, which is different "
            "from an outage. Several entities alarming together usually share a cause - find "
            "the entity they all depend on. Low-severity alarms on entities with no "
            "dependency relationship to the fault are almost always background noise."
        ),
        preferred_sources=frozenset({EvidenceSource.ALARM}),
        collect=_collect_alarms,
    ),
    "log_analyst": AnalystSpec(
        name="log_analyst",
        task="find the error sequence in the logs",
        guidance=(
            "Logs record that something happened, not that it mattered. They are the "
            "least reliable source here, so treat a log line as corroboration for a finding "
            "from another source rather than as a finding on its own. What logs are uniquely "
            "good for is ORDERING - which subsystem failed first, and what it said while "
            "failing. A component reporting a health check passed is evidence AGAINST a "
            "hardware fault there."
        ),
        preferred_sources=frozenset({EvidenceSource.LOG}),
        collect=_collect_logs,
    ),
    "kpi_analyst": AnalystSpec(
        name="kpi_analyst",
        task="assess KPI deviation against the pre-incident baseline",
        guidance=(
            "The arithmetic is already done; your job is to say what it means. Distinguish a "
            "FAILURE from a LIMIT: availability collapsing with traffic going to zero is an "
            "outage, whereas utilisation above 90% with users still arriving and throughput "
            "flat is saturation - nothing is broken, the cell is full. Traffic collapsing "
            "while radio utilisation holds points behind the radio, at transport. A reported "
            "collection gap means you cannot conclude anything about that period; say so "
            "rather than assuming the data was healthy."
        ),
        preferred_sources=frozenset({EvidenceSource.KPI}),
        collect=_collect_kpis,
        resource="kpi",
    ),
    "config_analyst": AnalystSpec(
        name="config_analyst",
        task="check whether a configuration change explains the incident",
        guidance=(
            "Proximity in time is a reason to LOOK at a change, never a reason to blame it. "
            "Every incident here contains at least one innocent change close to the fault, "
            "placed there deliberately. Before implicating a change, verify that the "
            "parameter it altered actually governs the entity that failed, and that the "
            "change precedes the first symptom. A logging-verbosity change on an unrelated "
            "site is not a cause however well its timestamp lines up."
        ),
        preferred_sources=frozenset({EvidenceSource.CONFIG_CHANGE}),
        collect=_collect_config,
    ),
}


def _system_prompt(spec: AnalystSpec) -> str:
    return f"""You are the {spec.name.replace("_", " ")} in a network incident investigation.

Your task: {spec.task}.

{spec.guidance}

Rules:
- Cite only evidence identifiers shown to you. Never invent one.
- Propose a hypothesis only when the evidence you can cite supports it. Proposing nothing is
  a valid and often correct answer - set found_nothing when your source has nothing bearing
  on this incident.
- When naming a root entity, name the entity that would CAUSE the symptoms, not the loudest
  one reporting them.
- Open a question for anything material your source cannot settle.
- Reply with JSON only."""


def _to_hypotheses(
    proposed: list[ProposedHypothesis],
    context: InvestigationContext,
    collected: list[Evidence],
    deps: AgentDeps,
    *,
    author: str,
) -> tuple[tuple[Hypothesis, ...], tuple[str, ...]]:
    """Convert proposed hypotheses into context hypotheses, dropping unusable ones.

    A hypothesis citing no resolvable evidence is dropped rather than recorded: the patch
    validator would accept it, the scorer would rank it near zero, and it would clutter the
    report with an explanation nothing supports.
    """
    hypotheses: list[Hypothesis] = []
    phantom: list[str] = []

    for item in proposed:
        supporting, missing_support = resolve_evidence_ids(
            item.supporting_evidence_ids, context, collected
        )
        contradicting, missing_contra = resolve_evidence_ids(
            item.contradicting_evidence_ids, context, collected
        )
        phantom.extend((*missing_support, *missing_contra))

        if not supporting:
            continue
        # Evidence cannot both support and contradict; the schema permits it, the context
        # model does not. Support wins, since that is what the analyst argued.
        contradicting = tuple(ref for ref in contradicting if ref not in set(supporting))

        root_entity = item.root_entity if item.root_entity in deps.graph else None

        # A hypothesis is identified by what it asserts - this cause, at this entity - and
        # deliberately NOT by who proposed it or how they worded it.
        #
        # This matters more than it looks. Four analysts examining four sources routinely
        # reach the same conclusion, which is the strongest signal an investigation can
        # produce. With author-scoped identifiers each would file a separate hypothesis, and
        # the scorer's margin rule would then read four analysts agreeing as four candidates
        # too close to separate - turning unanimity into "no actionable root cause". Sharing
        # the identifier makes agreement consolidate onto one hypothesis that accumulates
        # everyone's evidence, which is what agreement should do.
        identifier = f"hyp-{item.root_cause_type.value}-{stable_digest(str(root_entity), 6)}"
        if identifier in context.hypotheses:
            # Already on the record, proposed by whichever analyst got there first. The
            # ranker attaches this analyst's evidence to it; re-adding would be rejected and
            # re-asserting an unchanged conclusion is not new information.
            continue

        hypotheses.append(
            Hypothesis(
                id=identifier,
                statement=item.statement,
                supporting_evidence=supporting,
                contradicting_evidence=contradicting,
                score=item.claimed_confidence,
                proposed_by=author,
                root_cause_type=item.root_cause_type.value,
                root_entity=root_entity,
            )
        )

    return tuple(hypotheses), tuple(dict.fromkeys(phantom))


async def run_analyst(
    spec: AnalystSpec,
    context: InvestigationContext,
    deps: AgentDeps,
) -> AgentResult:
    """Run one analyst against *context*."""
    # Collection is bounded and allowed to fail. A tool that hangs must not hang the
    # investigation: it records that the source could not be read, and the analyst reasons
    # over the gap it knows about rather than over an absence it never noticed.
    limiter = deps.limits.for_resource(spec.resource)

    async def collect() -> list[Evidence]:
        try:
            async with limiter.hold():
                with tool_span(f"{spec.name}.collect", entity_count=len(_scope(context, deps))):
                    return await spec.collect(context, deps)
        except CapacityError:
            # Counted here rather than inside the limiter so the figure reflects callers that
            # actually gave up, not every contended acquire. Re-raised so the attempt records
            # the gap - a saturated limiter and a hung tool are both "this source could not
            # be read", and the analyst handles them identically.
            metrics.capacity_rejections_total.labels(resource=spec.resource).inc()
            raise

    attempt = await collect_with_timeout(
        collect,
        timeout_seconds=deps.bounded(deps.timeouts.tool),
        description=f"{spec.name} evidence collection",
    )

    if attempt.succeeded and attempt.value is not None:
        collected = attempt.value
        collection_failure = None
    else:
        if attempt.timed_out:
            metrics.timeouts_total.labels(kind="tool_call").inc()
        collection_failure = attempt.failure
        collected = [
            missing_evidence(
                source=next(iter(spec.preferred_sources)).value
                if spec.preferred_sources
                else spec.name,
                entity=context.scope_entities[0] if context.scope_entities else "core:CORE-01",
                observed_at=deps.incident_start,
                reason=attempt.failure or "unknown",
                produced_by=spec.name,
            )
        ]

    view = make_handoff(
        context,
        deps,
        agent=spec.name,
        task=spec.task,
        focus_entities=frozenset(context.scope_entities),
        preferred_sources=spec.preferred_sources,
    )
    prompt = (
        f"{render_view(view, collected=collected)}\n\n"
        f"The incident started at {deps.incident_start.isoformat()}.\n\n"
        f"Now {spec.task}."
    )

    outcome = await ask_model(
        deps, agent=spec.name, system=_system_prompt(spec), prompt=prompt, schema=AnalystOutput
    )
    output, usage = outcome.value, outcome.usage

    if output is None:
        # The evidence this analyst collected is still worth keeping. It was produced by
        # deterministic tools and is valid regardless of whether the model could interpret
        # it; discarding it would lose findings to a formatting failure.
        return AgentResult(
            patch=ContextPatch(
                investigation_id=context.investigation_id,
                parent_version=context.version,
                author=spec.name,
                add_evidence=tuple(collected),
                tokens_spent=usage.total,
            )
            if collected
            else empty_patch(context, author=spec.name, usage=usage),
            status=outcome.status,
            usage=usage,
            detail=outcome.detail,
            repaired=outcome.repaired,
            retries=outcome.retries,
            timed_out=outcome.timed_out or attempt.timed_out,
        )

    hypotheses, hypothesis_phantom = _to_hypotheses(
        output.hypotheses, context, collected, deps, author=spec.name
    )
    _relevant, relevant_phantom = resolve_evidence_ids(
        output.relevant_evidence_ids, context, collected
    )

    return AgentResult(
        patch=ContextPatch(
            investigation_id=context.investigation_id,
            parent_version=context.version,
            author=spec.name,
            add_evidence=tuple(collected),
            add_hypotheses=hypotheses,
            open_questions=build_questions(
                output.open_questions, author=spec.name, existing=context
            ),
            tokens_spent=usage.total,
        ),
        # A collection failure does not fail the step - the analyst still reasoned, over a
        # context that now records the gap - but it is reported so the step is not read as
        # a clean run.
        status=AgentStatus.MISSING_DATA if collection_failure else AgentStatus.OK,
        usage=usage,
        detail=collection_failure,
        phantom_references=tuple(dict.fromkeys((*hypothesis_phantom, *relevant_phantom))),
        repaired=outcome.repaired,
        retries=outcome.retries,
        timed_out=attempt.timed_out,
    )


async def run(name: str, context: InvestigationContext, deps: AgentDeps) -> AgentResult:
    """Run the analyst registered under *name*.

    Raises:
        KeyError: If *name* is not one of the four analysts.
    """
    return await run_analyst(SPECS[name], context, deps)
