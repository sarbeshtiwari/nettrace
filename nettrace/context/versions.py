"""The context service: persistence and concurrency for the version history.

All the merge logic lives in :mod:`nettrace.context.patches` as a pure function. This module
adds exactly two things that function cannot provide: durability, and a guarantee that two
agents writing concurrently cannot both win.

**How the concurrency guarantee works.** Three layers, deliberately overlapping:

1. The patch declares the version it was built against, and :func:`apply_patch` refuses to
   apply it to any other version.
2. :meth:`ContextService.apply_patch` takes a row lock on the investigation before reading
   the head, so two transactions serialise rather than interleave their read-modify-write.
3. ``context_versions`` has a composite primary key on ``(investigation_id, version)``. Even
   if both earlier layers were wrong, the database refuses the second insert of a version.

Layer 3 is the one that actually holds. Layers 1 and 2 exist so the failure is a clean,
explainable rejection the caller can rebase from, rather than an integrity error surfacing
from the driver.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from nettrace.context.patches import (
    ContextPatch,
    PatchValidationError,
    StaleContextPatchError,
    apply_patch,
)
from nettrace.context.schemas import InvestigationContext, InvestigationStatus
from nettrace.db.models.context_version import ContextVersion

#: Author recorded for the genesis snapshot.
GENESIS_AUTHOR = "system"


class ContextNotFoundError(LookupError):
    """Raised when an investigation has no stored context."""


class VersionNotFoundError(LookupError):
    """Raised when a requested version does not exist."""


@dataclass(frozen=True, slots=True)
class VersionRecord:
    """One entry in the version history, for inspection and the API."""

    version: int
    parent_version: int | None
    author_agent: str
    summary: str
    created_at: Any


class ContextService:
    """Reads and writes investigation contexts.

    Holds a session rather than creating one, so the caller controls the transaction
    boundary. A patch application that is part of a larger unit of work - recording an
    agent step and its patch together - must commit or roll back as one.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_context(
        self,
        context: InvestigationContext,
        *,
        author: str = GENESIS_AUTHOR,
    ) -> InvestigationContext:
        """Persist the genesis snapshot at version 0.

        Raises:
            PatchValidationError: If *context* is not at version 0. Genesis is version 0 by
                definition; accepting anything else would make replay start somewhere
                unpredictable.
            IntegrityError: If a context already exists for this investigation.
        """
        if context.version != 0:
            raise PatchValidationError(f"genesis context must be version 0, got {context.version}")

        row = ContextVersion(
            investigation_id=context.investigation_id,
            version=0,
            parent_version=None,
            author_agent=author,
            patch_json=context.model_dump(mode="json"),
        )
        self._session.add(row)
        await self._session.flush()
        return context

    async def apply_patch(self, patch: ContextPatch) -> InvestigationContext:
        """Apply *patch* to the head and persist the resulting version.

        Returns:
            The new head context.

        Raises:
            ContextNotFoundError: If the investigation has no genesis context.
            StaleContextPatchError: If the head has advanced past the patch's parent.
            PatchValidationError: If the patch is inconsistent.
        """
        await self._lock_investigation(patch.investigation_id)

        head = await self.get_head(patch.investigation_id)
        # Raises StaleContextPatchError when the head has moved. Checked here as well as
        # inside apply_patch so the lock is held while the comparison is made.
        if patch.parent_version != head.version:
            raise StaleContextPatchError(expected=patch.parent_version, actual=head.version)

        updated = apply_patch(head, patch)

        row = ContextVersion(
            investigation_id=patch.investigation_id,
            version=updated.version,
            parent_version=head.version,
            author_agent=patch.author,
            patch_json=patch.model_dump(mode="json"),
        )
        self._session.add(row)
        try:
            await self._session.flush()
        except IntegrityError as exc:
            # The primary key refused a duplicate version. Another writer won the race
            # despite the lock - which should not happen, but if it does the caller gets the
            # same recoverable error as any other stale patch rather than a driver
            # exception.
            await self._session.rollback()
            raise StaleContextPatchError(
                expected=patch.parent_version, actual=updated.version
            ) from exc

        return updated

    async def _lock_investigation(self, investigation_id: str) -> None:
        """Take a row lock on the investigation, serialising concurrent patch writers.

        Uses the investigation row rather than the version rows because the row being
        protected is the one that does not exist yet - the new version. Locking the parent
        is the standard way to serialise an insert whose key is derived from a read.
        """
        result = await self._session.execute(
            text("SELECT id FROM investigations WHERE id = :id FOR UPDATE"),
            {"id": investigation_id},
        )
        if result.first() is None:
            raise ContextNotFoundError(f"no investigation {investigation_id}")

    async def get_head(self, investigation_id: str) -> InvestigationContext:
        """The current context, folded from the full version history.

        Raises:
            ContextNotFoundError: If no genesis context exists.
        """
        return await self.get_context_at_version(investigation_id, version=None)

    async def get_context_at_version(
        self,
        investigation_id: str,
        version: int | None = None,
    ) -> InvestigationContext:
        """Replay the history up to *version*, or to the head when it is ``None``.

        Replaying from genesis every time, rather than caching a materialised context, is
        deliberate at this scale: an investigation accumulates a couple of dozen patches, so
        the fold is cheap, and a cache would introduce the one failure mode this design
        exists to prevent - a stored context that disagrees with the patches that produced
        it.

        Raises:
            ContextNotFoundError: If the investigation has no genesis context.
            VersionNotFoundError: If *version* is beyond the recorded history.
        """
        rows = await self._load_versions(investigation_id)
        if not rows:
            raise ContextNotFoundError(f"no context for investigation {investigation_id}")

        genesis_row, *patch_rows = rows
        if genesis_row.version != 0 or genesis_row.parent_version is not None:
            raise ContextNotFoundError(
                f"investigation {investigation_id} has no genesis snapshot at version 0"
            )

        highest = rows[-1].version
        target = highest if version is None else version
        if target < 0 or target > highest:
            raise VersionNotFoundError(
                f"investigation {investigation_id} has versions 0..{highest}, asked for {target}"
            )

        context = InvestigationContext.model_validate(genesis_row.patch_json)
        for row in patch_rows:
            if row.version > target:
                break
            context = apply_patch(context, ContextPatch.model_validate(row.patch_json))
        return context

    async def get_patch(self, investigation_id: str, version: int) -> ContextPatch:
        """The patch that produced *version*.

        Raises:
            VersionNotFoundError: If the version does not exist, or is the genesis snapshot
                - version 0 is a context, not a patch.
        """
        if version == 0:
            raise VersionNotFoundError("version 0 is the genesis snapshot, not a patch")

        row = await self._session.get(ContextVersion, (investigation_id, version))
        if row is None:
            raise VersionNotFoundError(f"no version {version} for investigation {investigation_id}")
        return ContextPatch.model_validate(row.patch_json)

    async def list_versions(self, investigation_id: str) -> list[VersionRecord]:
        """The version history, oldest first.

        The summaries make a history readable at a glance - which agent changed what, in
        what order - without reconstructing each context.
        """
        rows = await self._load_versions(investigation_id)
        if not rows:
            raise ContextNotFoundError(f"no context for investigation {investigation_id}")

        history = []
        for row in rows:
            if row.is_genesis:
                summary = "genesis snapshot"
            else:
                summary = ContextPatch.model_validate(row.patch_json).summary()
            history.append(
                VersionRecord(
                    version=row.version,
                    parent_version=row.parent_version,
                    author_agent=row.author_agent,
                    summary=summary,
                    created_at=row.created_at,
                )
            )
        return history

    async def head_version(self, investigation_id: str) -> int:
        """The highest stored version number.

        Cheaper than folding the whole history when a caller only needs to know what to
        build its next patch against.
        """
        result = await self._session.execute(
            select(ContextVersion.version)
            .where(ContextVersion.investigation_id == investigation_id)
            .order_by(ContextVersion.version.desc())
            .limit(1)
        )
        highest = result.scalar_one_or_none()
        if highest is None:
            raise ContextNotFoundError(f"no context for investigation {investigation_id}")
        return highest

    async def _load_versions(self, investigation_id: str) -> list[ContextVersion]:
        result = await self._session.execute(
            select(ContextVersion)
            .where(ContextVersion.investigation_id == investigation_id)
            .order_by(ContextVersion.version)
        )
        return list(result.scalars().all())


def new_context(
    *,
    investigation_id: str,
    trigger_alarm_id: str,
    scope_entities: tuple[str, ...] = (),
    token_budget: int = 0,
    status: InvestigationStatus = InvestigationStatus.TRIAGING,
) -> InvestigationContext:
    """Build a genesis context for a new investigation."""
    return InvestigationContext(
        investigation_id=investigation_id,
        version=0,
        trigger_alarm_id=trigger_alarm_id,
        scope_entities=scope_entities,
        remaining_token_budget=token_budget,
        status=status,
    )
