"""Identifier format and parent-resolution tests."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from nettrace.simulator.ids import (
    CELLS_PER_SITE,
    EntityKind,
    InvalidEntityIdError,
    cell_id,
    core_id,
    entity_kind,
    is_entity_id,
    link_id,
    parse_entity_id,
    site_id,
    site_of_cell,
)


def test_identifiers_match_the_documented_examples() -> None:
    """The spec's example identifiers must be exactly what the builders produce."""
    assert core_id(1) == "core:CORE-01"
    assert link_id(1) == "link:LINK-001"
    assert site_id(14) == "site:BLR-014"
    assert cell_id("site:BLR-014", 2) == "cell:BLR-0142"


def test_site_of_cell_resolves_without_a_graph() -> None:
    assert site_of_cell("cell:BLR-0142") == "site:BLR-014"
    assert site_of_cell("cell:BLR-0011") == "site:BLR-001"


@pytest.mark.parametrize(
    "value",
    [
        "BLR-014",  # no kind prefix
        "zone:BLR-014",  # unknown kind
        "site:BLR-14",  # site index not zero-padded to three digits
        "cell:BLR-014",  # missing the cell digit
        "cell:BLR-0144",  # cell index above CELLS_PER_SITE
        "cell:BLR-0140",  # cell index below 1
        "core:CORE-1",  # core index not zero-padded to two digits
        "link:LINK-01",  # link index not zero-padded to three digits
        "",
    ],
)
def test_malformed_identifiers_are_rejected(value: str) -> None:
    assert not is_entity_id(value)
    with pytest.raises(InvalidEntityIdError):
        parse_entity_id(value)


def test_cell_id_rejects_a_non_site_parent() -> None:
    with pytest.raises(InvalidEntityIdError):
        cell_id("link:LINK-001", 1)


def test_cell_id_rejects_an_out_of_range_index() -> None:
    with pytest.raises(ValueError, match="cell_index must be"):
        cell_id("site:BLR-001", CELLS_PER_SITE + 1)


def test_site_of_cell_rejects_a_non_cell() -> None:
    with pytest.raises(InvalidEntityIdError):
        site_of_cell("site:BLR-001")


@given(
    site_index=st.integers(min_value=1, max_value=999),
    cell_index=st.integers(min_value=1, max_value=CELLS_PER_SITE),
)
def test_cell_round_trips_to_its_site(site_index: int, cell_index: int) -> None:
    """Building a cell under a site and resolving back must be lossless.

    This is the property the whole identifier scheme rests on: normalizers in later
    milestones resolve a cell's parent by string slicing, so any site index that breaks the
    round trip would silently misattribute evidence.
    """
    site = site_id(site_index)
    cell = cell_id(site, cell_index)
    assert site_of_cell(cell) == site
    assert entity_kind(cell) is EntityKind.CELL
    assert entity_kind(site) is EntityKind.SITE


@given(index=st.integers(min_value=1, max_value=99))
def test_builders_emit_parseable_identifiers(index: int) -> None:
    for builder, kind in (
        (core_id, EntityKind.CORE),
        (link_id, EntityKind.LINK),
        (site_id, EntityKind.SITE),
    ):
        entity = builder(index)
        assert parse_entity_id(entity).kind is kind


def test_entity_id_renders_back_to_its_source_string() -> None:
    assert str(parse_entity_id("cell:BLR-0142")) == "cell:BLR-0142"
