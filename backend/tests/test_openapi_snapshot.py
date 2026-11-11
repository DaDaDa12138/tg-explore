"""The HTTP surface, pinned as a checked-in snapshot.

Two failures this catches, both silent before:

* a route that is renamed or dropped (the UI only notices when someone clicks it);
* an endpoint that loses its response_model and therefore its OpenAPI schema —
  which is exactly the drift that lets frontend/src/types.ts rot.

Regenerate after an intentional change:

    UPDATE_SNAPSHOTS=1 .venv/bin/python -m pytest backend/tests/test_openapi_snapshot.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

SNAPSHOT = Path(__file__).parent / "snapshots" / "openapi.json"
METHODS = {"get", "post", "put", "patch", "delete"}


def _schema_name(operation: dict) -> str | None:
    """Name of the declared success response model, or None for an untyped dict.

    A `response_model=list[RouteOut]` produces an array schema whose item is the
    model, so both shapes have to be read here — otherwise a typed list endpoint
    looks untyped and the snapshot silently stops protecting it.
    """
    responses = operation.get("responses", {})
    payload = responses.get("200") or responses.get("201") or {}
    content = (payload.get("content") or {}).get("application/json") or {}
    schema = content.get("schema") or {}
    ref = schema.get("$ref")
    if isinstance(ref, str):
        return ref.rsplit("/", 1)[-1]
    items = (schema.get("items") or {}).get("$ref")
    if isinstance(items, str):
        return f"{items.rsplit('/', 1)[-1]}[]"
    return None


def _inventory(schema: dict) -> dict[str, str | None]:
    routes: dict[str, str | None] = {}
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            if method in METHODS:
                routes[f"{method.upper()} {path}"] = _schema_name(operation)
    return dict(sorted(routes.items()))


@pytest.fixture()
def inventory(client) -> dict[str, str | None]:
    response = client.get("/openapi.json")
    assert response.status_code == 200
    return _inventory(response.json())


def test_route_inventory_matches_snapshot(inventory):
    if os.environ.get("UPDATE_SNAPSHOTS"):
        SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT.write_text(json.dumps(inventory, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        pytest.skip("snapshot regenerated")

    assert SNAPSHOT.exists(), f"missing snapshot: run UPDATE_SNAPSHOTS=1 to create {SNAPSHOT}"
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))

    removed = sorted(set(expected) - set(inventory))
    added = sorted(set(inventory) - set(expected))
    assert not removed, f"routes disappeared from the API: {removed[:10]}"
    assert not added, f"routes were added; regenerate the snapshot: {added[:10]}"

    changed = {key: (expected[key], inventory[key]) for key in expected if expected[key] != inventory[key]}
    assert not changed, f"response models changed: {changed}"


def test_frontend_schema_is_current(client):
    """frontend/openapi.json feeds `openapi-typescript`; a stale copy silently lies.

    The generated file is checked in so `pnpm build` needs no Python, which means
    nothing else would notice when the backend schema moves.
    """
    path = Path(__file__).resolve().parents[2] / "frontend" / "openapi.json"
    assert path.exists(), "frontend/openapi.json is missing: run 'pnpm gen:api' in frontend/"
    checked_in = json.loads(path.read_text(encoding="utf-8"))
    current = client.get("/openapi.json").json()
    assert checked_in == current, "frontend/openapi.json is stale: run 'pnpm gen:api' in frontend/"


def test_operation_ids_are_unique(client):
    """One id per operation: a route answering GET+HEAD used to emit the same id twice."""
    spec = client.get("/openapi.json").json()
    ids = [
        operation["operationId"]
        for operations in spec["paths"].values()
        for operation in operations.values()
        if isinstance(operation, dict) and "operationId" in operation
    ]
    duplicates = sorted({value for value in ids if ids.count(value) > 1})
    assert not duplicates, f"duplicate operation ids break generated clients: {duplicates}"


def test_some_endpoints_declare_a_response_model(inventory):
    typed = sorted(key for key, model in inventory.items() if model)
    assert typed, "no endpoint declares a response_model, so /openapi.json describes nothing"
    # Guards the slow migration to typed responses: it must not go backwards.
    assert len(typed) >= 3, f"typed endpoints shrank to {len(typed)}: {typed}"
