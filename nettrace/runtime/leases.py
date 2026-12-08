"""Lease policy for claimed jobs.

A worker holds a job for a bounded time, not forever. The lease is renewed by a heartbeat
while the worker is alive, and lapses if the worker dies - at which point another worker may
claim the job and resume it from the last checkpoint.

**The interval and the duration are not independent.** The heartbeat has to fire several
times within one lease or an ordinary scheduling delay would look like a death: one slow
event-loop tick, one garbage-collection pause, and a perfectly healthy worker loses a job it
is still processing. Two workers then run the same investigation concurrently, which is the
one thing the lease exists to prevent. A duration of several heartbeat intervals buys
tolerance for that at the cost of taking longer to notice a genuine crash - and a few
seconds of delayed recovery is a far cheaper failure than a split-brain investigation.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Final

#: How long a claim holds a job before it must be renewed.
LEASE_DURATION: Final = timedelta(seconds=60)

#: How often a working worker renews its lease.
HEARTBEAT_INTERVAL: Final = timedelta(seconds=15)

#: Heartbeats that must be missed before a lease lapses. Derived rather than configured, so
#: it cannot silently drift out of step with the two values above.
MISSED_HEARTBEATS_BEFORE_EXPIRY: Final = int(
    LEASE_DURATION.total_seconds() // HEARTBEAT_INTERVAL.total_seconds()
)


def lease_deadline(*, now: datetime | None = None) -> datetime:
    """When a lease claimed or renewed at *now* expires."""
    return (now or datetime.now(UTC)) + LEASE_DURATION


def is_expired(lease_expires_at: datetime | None, *, now: datetime | None = None) -> bool:
    """Whether a lease has lapsed.

    A null expiry counts as expired. A job in ``running`` with no lease is one whose worker
    died between claiming and recording the lease, and treating that as "still owned" would
    strand it forever.
    """
    if lease_expires_at is None:
        return True
    return lease_expires_at <= (now or datetime.now(UTC))
