"""Route contract: the gateway's public surface must not change by accident.

Guards the app.py -> routers split (AIProjects-fon9) and any later refactor.
It compares the live app against tests/contracts/routes.json:

1. inventory   - every (method, path) the app serves, plus mounts
2. resolution  - for every route, a sample URL still reaches the same
                 handler (catches a new route shadowing an old one when
                 router include order changes)
3. openapi     - parameters, request bodies, responses and tags per operation
4. get_smoke   - every parameter-free GET: status code and top-level JSON keys

A refactor that only moves code must pass this unchanged. If a change is
meant to alter the surface, regenerate the baseline and review the diff:

    LOOM_UPDATE_ROUTE_CONTRACT=1 pytest tests/test_route_contract.py
    git diff tests/contracts/routes.json
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Match, Mount

REPO = Path(__file__).resolve().parent.parent
BASELINE = REPO / "tests" / "contracts" / "routes.json"
UPDATE = os.environ.get("LOOM_UPDATE_ROUTE_CONTRACT") == "1"

# GETs with side effects or nondeterministic bodies are left out of the smoke pass.
SMOKE_SKIP: set[str] = set()


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    """A fresh app on the committed example config, so local and CI agree."""
    mp = pytest.MonkeyPatch()
    mp.setenv("LOOM_CONFIG", str(REPO / "loom.example.yaml"))
    mp.chdir(tmp_path_factory.mktemp("route-contract"))
    from loom.gateway.app import create_app

    yield create_app()
    mp.undo()


def _sample_path(path: str) -> str:
    return re.sub(r"\{([^}:]+)(:[^}]+)?\}", r"sample-\1", path)


def flat_routes(app) -> list:
    """app.routes in match order, with included routers expanded in place.

    FastAPI >= 0.13x wraps each include_router() in one _IncludedRouter entry;
    its effective_route_contexts() are the real routes (prefix applied, nested
    routers flattened). effective_candidates() is not enough: newer releases
    return stubs there that cannot be matched.
    """
    out = []
    for r in app.routes:
        contexts = getattr(r, "effective_route_contexts", None)
        if contexts is not None and not isinstance(r, (APIRoute, Mount)):
            out.extend(contexts())
        else:
            out.append(r)
    return out


def _is_api_route(r) -> bool:
    return isinstance(r, APIRoute) or type(r).__name__ == "_EffectiveRouteContext"


def inventory(app) -> list[dict]:
    out = []
    for r in flat_routes(app):
        if _is_api_route(r):
            for m in sorted(r.methods):
                out.append({"method": m, "path": r.path, "name": r.name,
                            "in_schema": r.include_in_schema})
        elif isinstance(r, Mount):
            out.append({"method": "MOUNT", "path": r.path, "name": r.name,
                        "in_schema": False})
    return sorted(out, key=lambda x: (x["path"], x["method"]))


def resolution(app) -> dict[str, str]:
    """For each route's sample URL, which handler wins (first full match)."""
    out = {}
    routes = flat_routes(app)
    for r in routes:
        if not _is_api_route(r):
            continue
        for m in sorted(r.methods):
            url = _sample_path(r.path)
            scope = {"type": "http", "method": m, "path": url,
                     "root_path": "", "query_string": b"", "headers": []}
            winner = None
            for cand in routes:
                match, _ = cand.matches(scope)
                if match == Match.FULL:
                    winner = getattr(cand, "name", type(cand).__name__)
                    break
            out[f"{m} {url}"] = winner
    return dict(sorted(out.items()))


def openapi_surface(app) -> dict:
    spec = app.openapi()
    out = {}
    for path, ops in spec.get("paths", {}).items():
        for method, op in ops.items():
            out[f"{method.upper()} {path}"] = {
                "operationId": op.get("operationId"),
                "tags": op.get("tags", []),
                "parameters": sorted(
                    (p.get("in"), p.get("name"), p.get("required", False))
                    for p in op.get("parameters", [])
                ),
                "requestBody": op.get("requestBody"),
                "responses": sorted(op.get("responses", {}).keys()),
            }
    return json.loads(json.dumps(dict(sorted(out.items())), default=list))


def get_smoke(app) -> dict:
    client = TestClient(app, raise_server_exceptions=False)
    out = {}
    for r in flat_routes(app):
        if not (_is_api_route(r) and "GET" in r.methods):
            continue
        if "{" in r.path or r.path in SMOKE_SKIP:
            continue
        resp = client.get(r.path)
        ctype = resp.headers.get("content-type", "").split(";")[0]
        keys = None
        if ctype == "application/json":
            body = resp.json()
            keys = sorted(body.keys()) if isinstance(body, dict) else type(body).__name__
        out[r.path] = {"status": resp.status_code, "content_type": ctype, "keys": keys}
    return dict(sorted(out.items()))


def build_contract(app) -> dict:
    return {
        "inventory": inventory(app),
        "resolution": resolution(app),
        "openapi": openapi_surface(app),
        "get_smoke": get_smoke(app),
    }


@pytest.fixture(scope="module")
def contract(app):
    current = build_contract(app)
    if UPDATE:
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
    if not BASELINE.exists():
        pytest.fail(f"No baseline at {BASELINE}; run with LOOM_UPDATE_ROUTE_CONTRACT=1")
    return current, json.loads(BASELINE.read_text())


def _diff_keys(cur: dict, base: dict) -> str:
    lines = []
    for k in sorted(set(base) - set(cur)):
        lines.append(f"  MISSING  {k}")
    for k in sorted(set(cur) - set(base)):
        lines.append(f"  NEW      {k}")
    for k in sorted(set(cur) & set(base)):
        if cur[k] != base[k]:
            lines.append(f"  CHANGED  {k}\n    was: {base[k]}\n    now: {cur[k]}")
    return "\n".join(lines)


def test_inventory_unchanged(contract):
    cur, base = contract
    as_map = lambda xs: {f"{x['method']} {x['path']}": x for x in xs}  # noqa: E731
    diff = _diff_keys(as_map(cur["inventory"]), as_map(base["inventory"]))
    assert not diff, "Route inventory changed:\n" + diff


def test_resolution_unchanged(contract):
    cur, base = contract
    diff = _diff_keys(cur["resolution"], base["resolution"])
    assert not diff, "A URL now reaches a different handler:\n" + diff


def test_openapi_unchanged(contract):
    cur, base = contract
    diff = _diff_keys(cur["openapi"], base["openapi"])
    assert not diff, "OpenAPI surface changed:\n" + diff


def test_get_smoke_unchanged(contract):
    cur, base = contract
    diff = _diff_keys(cur["get_smoke"], base["get_smoke"])
    assert not diff, "GET status or response keys changed:\n" + diff


def test_no_route_returns_500(contract):
    cur, _ = contract
    bad = {p: v for p, v in cur["get_smoke"].items() if v["status"] >= 500 and v["status"] != 503}
    assert not bad, f"GET routes failing with server errors: {bad}"
