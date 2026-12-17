"""The golden dataset: incidents with known ground truth.

A case is a scenario and a seed. Both are needed: the scenario fixes *what* went wrong, the
seed fixes *which* entity it happened to and what noise sits around it. Evaluating one seed
per scenario would measure whether the system can solve six specific incidents, which is a
different and much easier question than whether it can solve that *kind* of incident.

Incidents are generated on demand rather than committed. They are a pure function of
``(scenario, seed)`` - that property is tested in its own right - so generating them is
reproducible, and committing roughly 17,000 KPI samples per case would put megabytes of
derived data into the repository for no gain.

**Nothing here is read by an agent.** The harness loads ``truth.json`` to grade with; the
investigation it grades receives only an incident directory and a trigger alarm id.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

import pandas as pd

from nettrace.simulator.generator import generate_incident, incident_directory
from nettrace.simulator.scenarios import scenario_names

#: Seeds the standard dataset runs. Three per scenario: enough that a result is not one lucky
#: incident, small enough that a full run finishes in minutes rather than hours. They are
#: fixed rather than random because an evaluation whose dataset changes between runs cannot
#: show whether a change helped.
DEFAULT_SEEDS: Final[tuple[int, ...]] = (42, 7, 101)

#: Where the harness generates incidents it needs. Separate from the demo directory so an
#: evaluation run cannot overwrite an incident someone is inspecting by hand.
DEFAULT_EVAL_ROOT: Final = Path("nettrace/simulator/data/eval")


class GroundTruthError(RuntimeError):
    """Raised when an incident's ground truth is missing or unreadable.

    Deliberately fatal. An evaluation that silently skipped a case it could not grade would
    report an accuracy figure over a dataset nobody can reconstruct.
    """


@dataclass(frozen=True, slots=True)
class Truth:
    """What actually happened, as the harness reads it back from disk."""

    root_cause_type: str
    root_entity: str | None
    incident_start: datetime
    #: Entities genuinely involved in the fault - the root entity and what it affected.
    #: Context coverage is measured against these.
    relevant_entities: frozenset[str]
    trigger_alarm_id: str

    @property
    def is_actionable(self) -> bool:
        """Whether there is a real fault to find.

        ``noise_only`` is the case this exists for: the correct answer is that there is no
        actionable cause, and an investigation that concludes anything else is wrong however
        plausible its reasoning.
        """
        return self.root_cause_type != "no_actionable_root_cause"


@dataclass(frozen=True, slots=True)
class GoldenCase:
    """One incident to investigate, with the answer the harness grades against."""

    scenario: str
    seed: int
    directory: Path
    truth: Truth

    @property
    def name(self) -> str:
        return f"{self.scenario}-{self.seed}"


def read_truth(directory: Path) -> Truth:
    """Load ground truth from an incident directory.

    Raises:
        GroundTruthError: If the file is absent or malformed.
    """
    path = directory / "truth.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise GroundTruthError(f"no ground truth at {path}") from exc
    except json.JSONDecodeError as exc:
        raise GroundTruthError(f"ground truth at {path} is not valid JSON: {exc}") from exc

    try:
        return Truth(
            root_cause_type=str(raw["root_cause_type"]),
            root_entity=raw["root_entity"],
            incident_start=pd.Timestamp(raw["incident_start"]).to_pydatetime(),
            relevant_entities=frozenset(raw.get("relevant_entities", ())),
            trigger_alarm_id=str(raw["trigger_alarm_id"]),
        )
    except KeyError as exc:
        raise GroundTruthError(f"ground truth at {path} is missing {exc}") from exc


def build_case(
    scenario: str,
    seed: int,
    *,
    root: Path = DEFAULT_EVAL_ROOT,
    regenerate: bool = False,
) -> GoldenCase:
    """Return one case, generating its incident if it is not already on disk.

    Reusing an existing directory is safe precisely because generation is deterministic: the
    files that are there are the files that would be written. ``regenerate`` forces a rewrite
    for the case where the simulator itself changed.
    """
    directory = incident_directory(scenario, seed, root=root)
    if regenerate or not (directory / "truth.json").exists():
        generate_incident(scenario, seed, root=root)

    return GoldenCase(
        scenario=scenario,
        seed=seed,
        directory=directory,
        truth=read_truth(directory),
    )


def build_dataset(
    *,
    scenarios: tuple[str, ...] | None = None,
    seeds: tuple[int, ...] = DEFAULT_SEEDS,
    root: Path = DEFAULT_EVAL_ROOT,
    regenerate: bool = False,
) -> tuple[GoldenCase, ...]:
    """The cross product of *scenarios* and *seeds*, in a stable order.

    Ordered by scenario then seed rather than by whatever the filesystem returns, so two runs
    of the same dataset produce reports that can be diffed line by line.
    """
    return tuple(
        build_case(scenario, seed, root=root, regenerate=regenerate)
        for scenario in (scenarios if scenarios is not None else tuple(scenario_names()))
        for seed in seeds
    )
