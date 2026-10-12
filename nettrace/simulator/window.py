"""The observation window of a generated incident.

Determinism requires that no part of the generator reads the wall clock. Every timestamp
in an incident is therefore derived from a fixed anchor plus a seed-derived offset, so
``(scenario, seed)`` fully determines when the incident happened.

The offset deliberately spreads incidents across the hours of a day. KPI baselines follow a
diurnal curve, so a golden dataset built from many seeds exercises quiet-hour and
busy-hour conditions instead of repeatedly testing the same traffic level.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

#: Fixed point all generated timestamps are measured from.
ANCHOR: Final = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)

#: Total span of collected data per incident.
WINDOW_HOURS: Final = 4

#: How much healthy history precedes the fault. Analysts need a "before" to compare against,
#: and three hours of five-minute samples is enough to establish a baseline.
PRE_INCIDENT_HOURS: Final = 3

#: KPI sampling period.
SAMPLE_INTERVAL_MINUTES: Final = 5


@dataclass(frozen=True, slots=True)
class IncidentWindow:
    """Timestamps bounding one generated incident."""

    start: datetime
    incident_start: datetime
    end: datetime
    interval: timedelta

    def samples(self) -> list[datetime]:
        """Every KPI sampling timestamp in the window, ascending."""
        timestamps: list[datetime] = []
        current = self.start
        while current < self.end:
            timestamps.append(current)
            current += self.interval
        return timestamps

    def samples_in(self, start: datetime, end: datetime) -> list[datetime]:
        """Sampling timestamps within ``[start, end)``."""
        return [sample for sample in self.samples() if start <= sample < end]

    def after_incident(self) -> list[datetime]:
        """Sampling timestamps from the fault onwards."""
        return self.samples_in(self.incident_start, self.end)

    def before_incident(self) -> list[datetime]:
        """Sampling timestamps strictly before the fault."""
        return self.samples_in(self.start, self.incident_start)

    def offset(self, minutes: float) -> datetime:
        """A timestamp *minutes* after the incident start, clamped into the window.

        Scenarios place alarms and log lines at arbitrary minute offsets from the fault;
        clamping keeps a scenario from emitting records outside the data it ships.
        """
        moment = self.incident_start + timedelta(minutes=minutes)
        return min(max(moment, self.start), self.end - self.interval)


def build_window(seed: int) -> IncidentWindow:
    """Build the observation window for *seed*.

    The multiplier is coprime with the number of minutes in a day, so consecutive seeds
    land at well-separated times of day rather than clustering.
    """
    offset = timedelta(minutes=(seed * 37) % (24 * 60))
    start = ANCHOR + offset
    return IncidentWindow(
        start=start,
        incident_start=start + timedelta(hours=PRE_INCIDENT_HOURS),
        end=start + timedelta(hours=WINDOW_HOURS),
        interval=timedelta(minutes=SAMPLE_INTERVAL_MINUTES),
    )
