"""The data-access seam between agents and whatever is holding incident data.

Agents never open files. They call the tool functions in this package, which in turn go
through an :class:`IncidentSource`. Replacing the simulator with a real fault-management
system, log store and performance-management warehouse means implementing this protocol —
no agent, prompt or context logic changes.

The protocol methods take entity and time-range filters even though the file-backed
implementation applies them in process. That is deliberate: a production source must push
predicates down to the server rather than fetching a day of alarms and discarding most of
them, and keeping the filters in the signature means that implementation is a drop-in
rather than a redesign.

Reads are off-thread. Parquet decoding and JSON parsing are blocking CPU-and-IO work, and
an agent graph that runs four analysts concurrently would otherwise serialise on them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol, TypeVar

import networkx as nx
import pandas as pd

from nettrace.simulator.generator import IncidentPaths
from nettrace.simulator.records import Alarm, ConfigChange, LogRecord
from nettrace.simulator.topology import read_topology
from nettrace.simulator.writers import read_jsonl, read_kpis

#: Where runbooks live. They describe the network, not one incident, so they are read from
#: the package rather than from an incident directory.
RUNBOOK_ROOT: Path = Path(__file__).resolve().parent.parent / "simulator" / "runbooks"


class IncidentDataError(RuntimeError):
    """Base class for incident data-access failures."""


class IncidentNotFoundError(IncidentDataError):
    """Raised when an incident directory does not exist."""


class MissingDataFileError(IncidentDataError):
    """Raised when an incident is missing one of its data files.

    Deliberately an error rather than an empty result. An investigation that silently reads
    zero alarms because a file is absent would reach confident conclusions from nothing;
    the absence has to reach the caller so it can be recorded as missing evidence.
    """


@dataclass(frozen=True, slots=True)
class Runbook:
    """One operational runbook."""

    name: str
    title: str
    body: str


class IncidentSource(Protocol):
    """Read access to one incident's evidence."""

    async def fetch_alarms(
        self,
        *,
        entities: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[Alarm]:
        """Alarms raised within the window, ordered by time."""
        ...

    async def fetch_logs(
        self,
        *,
        entities: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[LogRecord]:
        """Log records within the window, ordered by time."""
        ...

    async def fetch_config_changes(
        self,
        *,
        entities: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[ConfigChange]:
        """Configuration changes within the window, ordered by time."""
        ...

    async def fetch_kpis(
        self,
        *,
        entities: Collection[str] | None = None,
        metrics: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> pd.DataFrame:
        """KPI samples in long format: ``timestamp, entity, metric, value``."""
        ...

    async def fetch_topology(self) -> nx.DiGraph:
        """The network graph the incident was observed on."""
        ...

    async def fetch_runbooks(self) -> list[Runbook]:
        """Every available runbook."""
        ...


_RecordT = TypeVar("_RecordT", Alarm, LogRecord, ConfigChange)


def _within(
    records: Sequence[_RecordT],
    timestamp_of: str,
    entities: Collection[str] | None,
    since: datetime | None,
    until: datetime | None,
) -> list[_RecordT]:
    """Filter *records* by entity and half-open time range ``[since, until)``."""
    wanted = set(entities) if entities is not None else None
    selected = []
    for record in records:
        if wanted is not None and record.entity not in wanted:
            continue
        moment: datetime = getattr(record, timestamp_of)
        if since is not None and moment < since:
            continue
        if until is not None and moment >= until:
            continue
        selected.append(record)
    return selected


class FileIncidentSource:
    """An :class:`IncidentSource` backed by a generated incident directory.

    Parsed data is cached per instance because an incident directory is immutable once
    written, and four analyst agents querying the same KPI file should decode it once. The
    lock makes that cache safe when those agents run concurrently: without it, concurrent
    first-time reads would each decode the file.
    """

    def __init__(self, directory: Path) -> None:
        if not directory.is_dir():
            raise IncidentNotFoundError(f"no incident directory at {directory}")
        self._paths = IncidentPaths(directory)
        self._lock = asyncio.Lock()
        self._alarms: list[Alarm] | None = None
        self._logs: list[LogRecord] | None = None
        self._config_changes: list[ConfigChange] | None = None
        self._kpis: pd.DataFrame | None = None
        self._topology: nx.DiGraph | None = None
        self._runbooks: list[Runbook] | None = None

    @property
    def directory(self) -> Path:
        """The incident directory being read."""
        return self._paths.directory

    @property
    def paths(self) -> IncidentPaths:
        """Paths to the incident's files."""
        return self._paths

    def _require(self, path: Path) -> Path:
        if not path.is_file():
            raise MissingDataFileError(f"{path.name} is missing from {self._paths.directory}")
        return path

    async def _load_alarms(self) -> list[Alarm]:
        async with self._lock:
            if self._alarms is None:
                path = self._require(self._paths.alarms)
                rows = await asyncio.to_thread(read_jsonl, path)
                self._alarms = sorted(
                    (Alarm.model_validate(row) for row in rows),
                    key=lambda alarm: (alarm.raised_at, alarm.id),
                )
            return self._alarms

    async def _load_logs(self) -> list[LogRecord]:
        async with self._lock:
            if self._logs is None:
                path = self._require(self._paths.logs)
                rows = await asyncio.to_thread(read_jsonl, path)
                self._logs = sorted(
                    (LogRecord.model_validate(row) for row in rows),
                    key=lambda log: (log.timestamp, log.id),
                )
            return self._logs

    async def _load_config_changes(self) -> list[ConfigChange]:
        async with self._lock:
            if self._config_changes is None:
                path = self._require(self._paths.config_changes)
                rows = await asyncio.to_thread(read_jsonl, path)
                self._config_changes = sorted(
                    (ConfigChange.model_validate(row) for row in rows),
                    key=lambda change: (change.applied_at, change.id),
                )
            return self._config_changes

    async def _load_kpis(self) -> pd.DataFrame:
        async with self._lock:
            if self._kpis is None:
                path = self._require(self._paths.kpis)
                self._kpis = await asyncio.to_thread(read_kpis, path)
            return self._kpis

    async def fetch_alarms(
        self,
        *,
        entities: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[Alarm]:
        """Alarms raised within the window, ordered by time."""
        return _within(await self._load_alarms(), "raised_at", entities, since, until)

    async def fetch_logs(
        self,
        *,
        entities: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[LogRecord]:
        """Log records within the window, ordered by time."""
        return _within(await self._load_logs(), "timestamp", entities, since, until)

    async def fetch_config_changes(
        self,
        *,
        entities: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[ConfigChange]:
        """Configuration changes within the window, ordered by time."""
        return _within(await self._load_config_changes(), "applied_at", entities, since, until)

    async def fetch_kpis(
        self,
        *,
        entities: Collection[str] | None = None,
        metrics: Collection[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> pd.DataFrame:
        """KPI samples in long format: ``timestamp, entity, metric, value``."""
        frame = await self._load_kpis()
        mask = pd.Series(True, index=frame.index)
        if entities is not None:
            mask &= frame["entity"].isin(list(entities))
        if metrics is not None:
            mask &= frame["metric"].isin(list(metrics))
        if since is not None:
            mask &= frame["timestamp"] >= since
        if until is not None:
            mask &= frame["timestamp"] < until
        # A copy, so a caller mutating the result cannot corrupt the shared cache.
        return frame.loc[mask].reset_index(drop=True).copy()

    async def fetch_topology(self) -> nx.DiGraph:
        """The network graph the incident was observed on."""
        async with self._lock:
            if self._topology is None:
                path = self._require(self._paths.topology)
                self._topology = await asyncio.to_thread(read_topology, path)
            return self._topology

    async def fetch_runbooks(self) -> list[Runbook]:
        """Every available runbook, sorted by name."""
        async with self._lock:
            if self._runbooks is None:
                self._runbooks = await asyncio.to_thread(_read_runbooks, RUNBOOK_ROOT)
            return self._runbooks


def _read_runbooks(root: Path) -> list[Runbook]:
    """Read every Markdown runbook under *root*.

    Raises:
        MissingDataFileError: If the runbook directory is absent or empty.
    """
    if not root.is_dir():
        raise MissingDataFileError(f"no runbook directory at {root}")

    runbooks = []
    for path in sorted(root.glob("*.md")):
        body = path.read_text(encoding="utf-8")
        first_line = body.lstrip().split("\n", 1)[0]
        runbooks.append(
            Runbook(
                name=path.stem,
                title=first_line.removeprefix("#").strip(),
                body=body,
            )
        )
    if not runbooks:
        raise MissingDataFileError(f"no runbooks found in {root}")
    return runbooks
