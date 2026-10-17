"""Serialization of generated incidents to disk.

Every writer here is ordering-stable. Determinism is the simulator's core guarantee, and
it is only as good as its weakest writer: an unsorted dict or an unstable record order
would produce different bytes from identical inputs.

JSONL files are compared byte-for-byte by the determinism tests. Parquet is compared by
logical content instead, because pyarrow embeds writer metadata in the file footer that is
outside this module's control.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pandas as pd

from nettrace.simulator.records import Alarm, ConfigChange, KpiSample, LogRecord
from nettrace.simulator.scenarios.base import GroundTruth

#: Column order of the KPI Parquet file.
KPI_COLUMNS: tuple[str, ...] = ("timestamp", "entity", "metric", "value")


def write_jsonl(path: Path, records: Sequence[Alarm | LogRecord | ConfigChange]) -> None:
    """Write *records* as newline-delimited JSON with sorted keys."""
    lines = [
        json.dumps(record.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        for record in records
    ]
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL file into a list of dicts.

    Raises:
        FileNotFoundError: If *path* does not exist. Incident data sources are never
            silently empty — a missing file is a real condition the caller must handle.
    """
    text = path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def kpi_frame(samples: Sequence[KpiSample]) -> pd.DataFrame:
    """Build the long-format KPI DataFrame from *samples*, sorted deterministically."""
    frame = pd.DataFrame(
        {
            "timestamp": pd.Series(
                [sample.timestamp for sample in samples], dtype="datetime64[ns, UTC]"
            ),
            "entity": pd.Series([sample.entity for sample in samples], dtype="string"),
            "metric": pd.Series([sample.metric.value for sample in samples], dtype="string"),
            "value": pd.Series([sample.value for sample in samples], dtype="float64"),
        }
    )
    frame = frame.sort_values(["entity", "metric", "timestamp"], kind="stable")
    return frame.reset_index(drop=True)[list(KPI_COLUMNS)]


def write_kpis(path: Path, samples: Sequence[KpiSample]) -> None:
    """Write KPI *samples* to a Parquet file."""
    kpi_frame(samples).to_parquet(path, engine="pyarrow", index=False, compression="snappy")


def read_kpis(path: Path) -> pd.DataFrame:
    """Read a KPI Parquet file written by :func:`write_kpis`."""
    return pd.read_parquet(path, engine="pyarrow")


def write_truth(path: Path, truth: GroundTruth) -> None:
    """Write ground truth as JSON.

    Agents never read this file. It is consumed by the evaluation harness, and by the demo
    tooling which needs ``trigger_alarm_id`` to start an investigation.
    """
    payload = asdict(truth)
    payload["incident_start"] = truth.incident_start.isoformat().replace("+00:00", "Z")
    payload["relevant_entities"] = sorted(truth.relevant_entities)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def read_truth(path: Path) -> dict[str, Any]:
    """Read a ground-truth file."""
    payload: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return payload
