"""Effective route resolution shared by ingest and read-only views.

Ingest is the authority: a source-specific route wins over a folder route for
the same destination, disabled routes never apply, and two folder routes for
the same destination resolve to the lower id (legacy data; new overlaps are
rejected by the API). Read-only callers use this module instead of
re-implementing the rules, so "current effective rules" in the UI cannot drift
from what actually gets enqueued.
"""
from __future__ import annotations

import logging
from typing import Any, Sequence

from app.db.models import Route

log = logging.getLogger(__name__)


def route_applies(route: Route, *, source_id: int, folder_ids: set[int]) -> bool:
    """Whether this route covers the source at all (ignoring destination dedupe)."""
    if not route.enabled:
        return False
    if route.source_id is not None:
        return route.source_id == source_id
    return route.folder_id is not None and route.folder_id in folder_ids


def resolve_effective_routes(
    routes: Sequence[Route], *, source_id: int, folder_ids: set[int]
) -> list[Route]:
    """The routes ingest would use for this source, one per destination."""
    candidates = [route for route in routes if route_applies(route, source_id=source_id, folder_ids=folder_ids)]
    candidates.sort(key=lambda route: (route.source_id is None, route.id))
    by_destination: dict[int, Route] = {}
    for route in candidates:
        current = by_destination.get(route.destination_id)
        if current is not None and current.source_id is None and route.source_id is None:
            log.warning(
                "source %s: routes %s and %s both cover it for destination %s; using %s",
                source_id,
                current.id,
                route.id,
                route.destination_id,
                current.id,
            )
        if current is None or (current.source_id is None and route.source_id == source_id):
            by_destination[route.destination_id] = route
    return list(by_destination.values())


def classify_configured_routes(
    routes: Sequence[Route],
    *,
    source_id: int,
    folder_ids: set[int],
    effective: Sequence[Route],
) -> list[dict[str, Any]]:
    """Every configured route touching the source, with its status vs ingest.

    Status is one of effective / overridden / disabled / not_effective. A route
    for another source or an unrelated folder is never listed.
    """
    effective_ids = {route.id for route in effective}
    winner_by_destination = {route.destination_id: route for route in effective}
    rows: list[dict[str, Any]] = []
    for route in sorted(routes, key=lambda item: (item.source_id is None, item.id)):
        direct = route.source_id == source_id
        by_folder = route.source_id is None and route.folder_id is not None and route.folder_id in folder_ids
        if not direct and not by_folder:
            continue
        winner: Route | None = None
        if not route.enabled:
            status, reason = "disabled", "route_disabled"
        elif route.id in effective_ids:
            status, reason = "effective", "effective"
        else:
            winner = winner_by_destination.get(route.destination_id)
            if winner is not None:
                if winner.source_id == source_id and route.source_id is None:
                    reason = "overridden_by_source_route"
                else:
                    reason = "overridden_same_destination"
                status = "overridden"
            else:
                status, reason = "not_effective", "not_effective"
        rows.append(
            {
                "route": route,
                "status": status,
                "reason": reason,
                "winner_rule_id": winner.id if winner is not None and winner.id != route.id else None,
            }
        )
    return rows
