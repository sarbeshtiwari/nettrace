"""A deterministic investigator that drives the fake provider.

This is what makes NetTrace demonstrable and measurable without an API key. The fake
provider returns whatever its router gives it; this module *is* that router. It reads the
evidence out of an agent's prompt, applies the same reasoning a competent analyst would, and
replies in that agent's schema.

It is not a language model and does not pretend to be one. It is a rule engine that reaches
the right answer on the six generated scenarios by recognising their evidence signatures -
which is exactly what makes it useful as a baseline. A regression in the context fabric, the
handoff ranking, the patch validator or the scorer shows up as a changed outcome here,
because the only thing that *cannot* change between runs is the investigator itself.

Where it lives matters. The fake provider knows nothing about agents; this module knows about
agents but is not the provider. That keeps ``llm/`` free of any dependency on ``graph/``.

Its limits are real and worth stating: it recognises signatures rather than reasoning, so it
would be defeated by a scenario it has no rule for, and its accuracy says nothing about how a
real model would perform. The evaluation harness reports fake-provider and real-provider numbers
separately for that reason.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Final

from nettrace.graph.agents.schemas import RootCauseType
from nettrace.llm.base import LLMRequest

#: Matches the evidence lines :func:`nettrace.graph.agents.base.render_view` emits.
_EVIDENCE_LINE: Final = re.compile(
    r"^\s+(?P<id>ev-[0-9a-f]+) \| (?P<source>\w+) \| (?P<entity>[a-z]+:[A-Z0-9-]+) \| "
    r"(?P<observed>\S+) \| (?P<summary>.*)$"
)

#: Matches the hypothesis lines in a rendered view.
_HYPOTHESIS_LINE: Final = re.compile(
    r"^\s+(?P<id>hyp-[\w-]+) \| (?P<cause>\w+) at (?P<entity>\S+) \| (?P<statement>.*)$"
)


@dataclass(frozen=True, slots=True)
class SeenEvidence:
    """One evidence line parsed out of a prompt."""

    id: str
    source: str
    entity: str
    summary: str

    def mentions(self, *needles: str) -> bool:
        """Whether the summary contains all of *needles*, case-insensitively."""
        text = self.summary.casefold()
        return all(needle.casefold() in text for needle in needles)


def parse_evidence(prompt: str) -> list[SeenEvidence]:
    """Extract the evidence an agent was shown."""
    found: list[SeenEvidence] = []
    for line in prompt.splitlines():
        match = _EVIDENCE_LINE.match(line)
        if match:
            found.append(
                SeenEvidence(
                    id=match["id"],
                    source=match["source"],
                    entity=match["entity"],
                    summary=match["summary"],
                )
            )
    # De-duplicate: collected evidence and context evidence can both list the same item.
    return list({item.id: item for item in found}.values())


def parse_hypotheses(prompt: str) -> list[tuple[str, str, str]]:
    """Extract ``(id, cause, entity)`` for the hypotheses an agent was shown."""
    return [
        (match["id"], match["cause"], match["entity"])
        for line in prompt.splitlines()
        if (match := _HYPOTHESIS_LINE.match(line))
    ]


def _site_of(entity: str) -> str | None:
    """The site that owns *entity*, by string shape rather than graph lookup."""
    if entity.startswith("site:"):
        return entity
    if entity.startswith("cell:"):
        return f"site:{entity.split(':', 1)[1][:-1]}"
    return None


@dataclass(frozen=True, slots=True)
class Signature:
    """One recognisable fault signature and what it concludes."""

    cause: RootCauseType
    #: Evidence phrases that identify this signature, any of which is sufficient.
    markers: tuple[tuple[str, ...], ...]
    #: Which entity to blame, given the evidence that matched.
    blame: str  # "entity" | "site" | "matched"
    statement: str
    confidence: float


#: Ordered most specific first. A site power failure and a bad configuration push both
#: produce dead cells, so the distinguishing marker has to be checked before the generic one.
_SIGNATURES: Final[tuple[Signature, ...]] = (
    Signature(
        cause=RootCauseType.SITE_POWER_FAILURE,
        markers=(("mains_power_failure",), ("battery_backup_unavailable",), ("rectifier",)),
        blame="site",
        statement=(
            "the site lost mains power with no working battery backup, " "taking all its cells down"
        ),
        confidence=0.9,
    ),
    Signature(
        cause=RootCauseType.EXPIRED_CERTIFICATE,
        # Keyed on the alarm and the expiry, never on the bare metric name: a healthy
        # core reports tls_handshake_failures as a routine counter, and matching that
        # invented a certificate fault in every incident whose scope included a core.
        markers=(
            ("certificate_expired",),
            ("certificate has expired",),
            ("tls_handshake_failure_rate_high",),
            ("expired certificate presented",),
        ),
        blame="matched",
        statement=(
            "an expired TLS certificate on the core is failing authentication "
            "for the sites behind it"
        ),
        confidence=0.9,
    ),
    Signature(
        cause=RootCauseType.LINK_FLAPPING,
        markers=(("link_instability",), ("link state changed",), ("bfd session went down",)),
        blame="matched",
        statement="the transport link is flapping, degrading the sites behind it intermittently",
        confidence=0.85,
    ),
    Signature(
        cause=RootCauseType.BAD_CONFIG_PUSH,
        markers=(("carrier_config", "locked"), ("admin_state", "locked")),
        blame="matched",
        statement="a carrier lock pushed to the site took one of its cells out of service",
        confidence=0.9,
    ),
    Signature(
        cause=RootCauseType.CAPACITY_OVERLOAD,
        markers=(
            ("prb_utilization_pct", "above 90"),
            ("prb_utilization_high",),
            ("resource block allocation saturated",),
        ),
        blame="matched",
        statement=(
            "demand exceeded the cell's capacity; utilisation passed 90% "
            "with no underlying fault"
        ),
        confidence=0.8,
    ),
)


def _match_signature(evidence: list[SeenEvidence]) -> tuple[Signature, SeenEvidence] | None:
    """Find the first signature the evidence supports, with the item that matched it."""
    for signature in _SIGNATURES:
        for marker in signature.markers:
            for item in evidence:
                if item.mentions(*marker):
                    return signature, item
    return None


def _blamed_entity(signature: Signature, matched: SeenEvidence) -> str:
    if signature.blame == "site":
        return _site_of(matched.entity) or matched.entity
    return matched.entity


def _supporting_ids(
    evidence: list[SeenEvidence],
    signature: Signature,
    matched: SeenEvidence,
    *,
    limit: int = 6,
) -> list[str]:
    """Evidence that corroborates the matched signature.

    The matched item first, then anything concerning the blamed entity or its cells - which
    is how a real analyst would build the supporting set, rather than citing everything.
    """
    blamed = _blamed_entity(signature, matched)
    local = blamed.split(":", 1)[1] if ":" in blamed else blamed

    ids = [matched.id]
    for item in evidence:
        if item.id == matched.id:
            continue
        if local in item.entity or item.entity == blamed:
            ids.append(item.id)
    return ids[:limit]


def _triage_reply(prompt: str) -> str:
    """Scope the investigation to the chain the prompt already computed."""
    evidence = parse_evidence(prompt)
    chain_match = re.search(r"immediate blast radius are: (?P<entities>.+)", prompt)
    scope = (
        [entity.strip() for entity in chain_match["entities"].split(",")]
        if chain_match
        else sorted({item.entity for item in evidence})
    )

    payload: dict[str, Any] = {
        "scope_entities": scope[:20],
        "assessment": (
            "the triggering alarm concerns a downstream entity; the cause may sit anywhere "
            "on its upstream chain, so the chain is in scope"
        ),
        "open_questions": [
            {
                "text": "is any data source incomplete over the incident window?",
                "entities": scope[:3],
            }
        ],
        "priority_evidence_ids": [item.id for item in evidence[:5]],
    }
    return json.dumps(payload)


def _analyst_reply(prompt: str, agent: str) -> str:
    """Interpret what this analyst's source shows."""
    evidence = parse_evidence(prompt)
    match = _match_signature(evidence)

    if match is None:
        # Nothing recognisable. Saying so explicitly is a finding; silence is ambiguous, and
        # the noise-only scenario depends on an analyst being willing to report nothing.
        return json.dumps(
            {
                "assessment": f"{agent} found nothing in its source bearing on this incident",
                "relevant_evidence_ids": [item.id for item in evidence[:3]],
                "hypotheses": [],
                "open_questions": [],
                "found_nothing": True,
            }
        )

    signature, matched = match
    blamed = _blamed_entity(signature, matched)
    supporting = _supporting_ids(evidence, signature, matched)

    return json.dumps(
        {
            "assessment": f"{agent} identified evidence consistent with {signature.cause.value}",
            "relevant_evidence_ids": supporting,
            "hypotheses": [
                {
                    "statement": signature.statement,
                    "root_cause_type": signature.cause.value,
                    "root_entity": blamed,
                    "supporting_evidence_ids": supporting,
                    "contradicting_evidence_ids": [],
                    "claimed_confidence": signature.confidence,
                }
            ],
            "open_questions": [],
            "found_nothing": False,
        }
    )


def _ranker_reply(prompt: str) -> str:
    """Attach evidence to each hypothesis on the record.

    Supporting evidence is whatever concerns the blamed entity. Contradicting evidence is
    anything reporting health on an entity a fault there should have affected - which is the
    one judgement the analysts had no reason to make.
    """
    evidence = parse_evidence(prompt)
    hypotheses = parse_hypotheses(prompt)

    assessments = []
    for hypothesis_id, cause, entity in hypotheses:
        local = entity.split(":", 1)[1] if ":" in entity else entity
        supporting = [item.id for item in evidence if local in item.entity][:8]
        contradicting = [
            item.id
            for item in evidence
            if local in item.entity
            and item.mentions("health check passed")
            or (local in item.entity and item.mentions("hardware_status=ok"))
        ]
        # Capacity overload is the case where a passing health check supports rather than
        # contradicts: nothing is broken is the finding.
        if cause == RootCauseType.CAPACITY_OVERLOAD.value:
            contradicting = []

        assessments.append(
            {
                "hypothesis_id": hypothesis_id,
                "supporting_evidence_ids": supporting,
                "contradicting_evidence_ids": [
                    item for item in contradicting if item not in supporting
                ][:4],
                "reasoning": (
                    f"evidence concerning {entity} is consistent with {cause}; "
                    "no competing explanation accounts for the same symptoms with fewer faults"
                ),
                "claimed_confidence": 0.85,
            }
        )

    return json.dumps(
        {
            "assessments": assessments,
            "missing_evidence": [] if assessments else ["no hypothesis was proposed to assess"],
            "wants_another_round": not assessments,
            "reasoning": (
                f"assessed {len(assessments)} hypothesis/es against the evidence in context"
            ),
        }
    )


def _writer_reply(prompt: str) -> str:
    """Explain the conclusion the scorer reached."""
    conclusion = re.search(r"DETERMINISTIC RANKING \(conclusion: (?P<cause>[\w_]+)\)", prompt)
    cause = conclusion["cause"] if conclusion else RootCauseType.NO_ACTIONABLE_ROOT_CAUSE.value
    rationale = re.search(r"rationale: (?P<text>.+)", prompt)
    detail = rationale["text"] if rationale else "no rationale was supplied"

    if cause == RootCauseType.NO_ACTIONABLE_ROOT_CAUSE.value:
        return json.dumps(
            {
                "incident_summary": (
                    "An alarm was raised and investigated across alarms, logs, KPIs and the "
                    "configuration audit trail."
                ),
                "root_cause_statement": (
                    "No actionable root cause. The evidence does not support any explanation "
                    "strongly enough to act on."
                ),
                "reasoning": detail,
                "limitations": (
                    "Concluding that there is no actionable cause is not the same as "
                    "establishing that nothing is wrong. Data gaps in the window and any "
                    "unanswered questions above both limit this conclusion."
                ),
                "recommended_remediation": [],
                "alternative_explanations": [],
            }
        )

    return json.dumps(
        {
            "incident_summary": (
                f"An incident consistent with {cause} was investigated across alarms, logs, "
                "KPIs and the configuration audit trail."
            ),
            "root_cause_statement": f"The root cause is {cause}.",
            "reasoning": detail,
            "limitations": (
                "The conclusion rests on the evidence collected within the incident window. "
                "Any reported collection gap means that period could not be assessed, and "
                "unanswered questions above remain open."
            ),
            "recommended_remediation": [
                {
                    "action": f"address the {cause} condition on the identified entity",
                    "entity": None,
                    "is_destructive": True,
                }
            ],
            "alternative_explanations": [],
        }
    )


def investigate(request: LLMRequest) -> str:
    """Route one request to the reply its agent expects.

    This is the callable handed to :class:`nettrace.llm.fake.FakeLLM` as its router.
    """
    # A repair request restates the original prompt, so routing on the agent still works and
    # the reply will be the same valid JSON - which is the correct behaviour: the first reply
    # was rejected for shape, not content.
    match request.agent:
        case "triage":
            return _triage_reply(request.prompt)
        case "alarm_analyst" | "log_analyst" | "kpi_analyst" | "config_analyst":
            return _analyst_reply(request.prompt, request.agent)
        case "hypothesis_ranker":
            return _ranker_reply(request.prompt)
        case "root_cause_writer":
            return _writer_reply(request.prompt)
        case _:
            return "{}"
