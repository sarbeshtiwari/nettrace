"""Runbook retrieval tools."""

from __future__ import annotations

from nettrace.tools.source import IncidentSource, Runbook


async def list_runbooks(source: IncidentSource) -> list[Runbook]:
    """Every available runbook, sorted by name."""
    return await source.fetch_runbooks()


async def get_runbook(source: IncidentSource, name: str) -> Runbook | None:
    """One runbook by name, or ``None`` if there is no such runbook."""
    for runbook in await source.fetch_runbooks():
        if runbook.name == name:
            return runbook
    return None


async def search_runbooks(source: IncidentSource, query: str) -> list[Runbook]:
    """Runbooks whose name, title or body mentions *query*, case-insensitively.

    A substring search rather than anything cleverer: there are a dozen runbooks, so
    retrieval quality is not the bottleneck here and an embedding index would be machinery
    without a problem to solve.
    """
    needle = query.casefold()
    return [
        runbook
        for runbook in await source.fetch_runbooks()
        if needle in runbook.name.casefold()
        or needle in runbook.title.casefold()
        or needle in runbook.body.casefold()
    ]
