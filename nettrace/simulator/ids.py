"""Canonical entity identifiers for the simulated network.

Every entity in NetTrace is addressed by a ``kind:local`` string, for example
``cell:BLR-0142``. Agents, evidence records and topology all use the same spelling, so
correlating an alarm with a KPI sample is a string comparison rather than a lookup.

The cell identifier deliberately embeds its site identifier: ``cell:BLR-0142`` belongs to
``site:BLR-014``. That makes the parent lookup a pure string operation with no graph access
and no mapping table, which matters because normalizers in later milestones resolve parents
on every incoming record.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Final, NamedTuple


class EntityKind(StrEnum):
    """The four entity types the simulated network is built from."""

    CORE = "core"
    LINK = "link"
    SITE = "site"
    CELL = "cell"


#: Sites all sit in one metro region. A single prefix keeps cell identifiers unambiguous:
#: because every site code is ``BLR-NNN``, a cell code is always that plus one digit.
SITE_REGION: Final = "BLR"

#: Cells per site. Used by both the topology builder and the identifier validators.
CELLS_PER_SITE: Final = 3

_PATTERNS: Final[dict[EntityKind, re.Pattern[str]]] = {
    EntityKind.CORE: re.compile(r"^CORE-\d{2}$"),
    EntityKind.LINK: re.compile(r"^LINK-\d{3}$"),
    EntityKind.SITE: re.compile(rf"^{SITE_REGION}-\d{{3}}$"),
    EntityKind.CELL: re.compile(rf"^{SITE_REGION}-\d{{3}}[1-{CELLS_PER_SITE}]$"),
}


class EntityId(NamedTuple):
    """A parsed entity identifier."""

    kind: EntityKind
    local: str

    def __str__(self) -> str:
        return f"{self.kind.value}:{self.local}"


class InvalidEntityIdError(ValueError):
    """Raised when a string is not a well-formed entity identifier."""


def core_id(index: int) -> str:
    """Identifier for the *index*-th core node, 1-based."""
    return f"{EntityKind.CORE.value}:CORE-{index:02d}"


def link_id(index: int) -> str:
    """Identifier for the *index*-th transport link, 1-based."""
    return f"{EntityKind.LINK.value}:LINK-{index:03d}"


def site_id(index: int) -> str:
    """Identifier for the *index*-th site, 1-based."""
    return f"{EntityKind.SITE.value}:{SITE_REGION}-{index:03d}"


def cell_id(site: str, cell_index: int) -> str:
    """Identifier for a cell under *site*.

    Args:
        site: A full site identifier such as ``site:BLR-014``.
        cell_index: 1-based cell number within the site.

    Raises:
        InvalidEntityIdError: If *site* is not a site identifier.
        ValueError: If *cell_index* is outside ``1..CELLS_PER_SITE``.
    """
    parsed = parse_entity_id(site)
    if parsed.kind is not EntityKind.SITE:
        raise InvalidEntityIdError(f"expected a site identifier, got {site!r}")
    if not 1 <= cell_index <= CELLS_PER_SITE:
        raise ValueError(f"cell_index must be in 1..{CELLS_PER_SITE}, got {cell_index}")
    return f"{EntityKind.CELL.value}:{parsed.local}{cell_index}"


def parse_entity_id(entity: str) -> EntityId:
    """Split *entity* into its kind and local part, validating the local format.

    Raises:
        InvalidEntityIdError: If the prefix is unknown or the local part is malformed.
    """
    kind_text, separator, local = entity.partition(":")
    if not separator:
        raise InvalidEntityIdError(f"missing ':' separator in {entity!r}")
    try:
        kind = EntityKind(kind_text)
    except ValueError as exc:
        raise InvalidEntityIdError(f"unknown entity kind {kind_text!r} in {entity!r}") from exc
    if not _PATTERNS[kind].match(local):
        raise InvalidEntityIdError(f"malformed {kind.value} identifier: {entity!r}")
    return EntityId(kind, local)


def entity_kind(entity: str) -> EntityKind:
    """Return the kind of *entity*, validating it on the way."""
    return parse_entity_id(entity).kind


def site_of_cell(cell: str) -> str:
    """Return the site identifier that owns *cell*.

    Raises:
        InvalidEntityIdError: If *cell* is not a cell identifier.
    """
    parsed = parse_entity_id(cell)
    if parsed.kind is not EntityKind.CELL:
        raise InvalidEntityIdError(f"expected a cell identifier, got {cell!r}")
    return f"{EntityKind.SITE.value}:{parsed.local[:-1]}"


def is_entity_id(value: str) -> bool:
    """Return whether *value* is a well-formed entity identifier."""
    try:
        parse_entity_id(value)
    except InvalidEntityIdError:
        return False
    return True
