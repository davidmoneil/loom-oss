"""Metric builder: whitelist, validation and identical results on both backends."""

import json
import uuid

import pytest
from fastapi.testclient import TestClient

from loom.observability.metric_builder import MetricQueryError, field_catalog, validate_spec


def _rec(storage, *, model="haiku", cost=0.01, tin=100, tout=10, status=200,
         session=None, tags=None, latency=50.0, auth_type=None):
    storage.record_metrics(
        request_id=uuid.uuid4().hex[:12], model=model, provider="anthropic",
        tokens_in=tin, tokens_out=tout, latency_ms=latency, cost=cost,
        status_code=status, session_id=session,
        tags=json.dumps(tags) if tags else None, auth_type=auth_type,
    )


def _seed(storage):
    _rec(storage, model="haiku", cost=0.01, tin=100, tags={"job": "a", "project": "p1"}, session="s1")
    _rec(storage, model="haiku", cost=0.03, tin=300, tags={"job": "b"}, session="s1")
    _rec(storage, model="sonnet", cost=0.10, tin=1000, status=429)


def test_fields_catalog_whitelist():
    cat = field_catalog()
    dims = {d["name"] for d in cat["dimensions"]}
    assert {"model", "auth_type", "status", "session", "tag:job", "tag:project", "tag:persona"} <= dims
    assert "tokens_in" in {m["name"] for m in cat["measures"]}


@pytest.mark.parametrize("spec", [
    {"measure": "id; DROP TABLE metrics"},
    {"measure": "cost", "group_by": "request_id"},
    {"measure": "cost", "filters": [{"field": "tags", "value": "x"}]},
    {"measure": "cost", "filters": [{"field": "model", "value": {"a": 1}}]},
    {"measure": "cost", "aggregation": "median"},
    {"measure": "requests", "hours": 0},
    {"measure": "cost", "aggregation": "count"},
])
def test_validate_rejects(spec):
    with pytest.raises(MetricQueryError):
        validate_spec(spec)


def test_query_split_and_filter(storage):
    _seed(storage)
    out = storage.query_metric_builder({"measure": "cost", "aggregation": "sum", "group_by": "model"})
    by = {s["key"]: s["total"] for s in out["series"]}
    assert by == {"sonnet": 0.1, "haiku": 0.04}
    assert out["series"][0]["key"] == "sonnet"

    out = storage.query_metric_builder({"measure": "requests", "filters": [{"field": "model", "value": "haiku"}]})
    assert out["series"][0]["total"] == 2

    out = storage.query_metric_builder({"measure": "tokens_in", "aggregation": "avg", "group_by": "tag:job"})
    by = {s["key"]: s["total"] for s in out["series"]}
    assert by == {"a": 100.0, "b": 300.0, "untagged": 1000.0}

    out = storage.query_metric_builder({"measure": "requests", "filters": [{"field": "tag:project", "value": "p1"}]})
    assert out["series"][0]["total"] == 1

    out = storage.query_metric_builder({"measure": "requests", "group_by": "status"})
    assert {s["key"]: s["total"] for s in out["series"]} == {"200": 2, "429": 1}


def test_query_split_by_auth_type(storage):
    _rec(storage, auth_type="oauth", cost=0.02)
    _rec(storage, auth_type="oauth", cost=0.03)
    _rec(storage, auth_type="api_key", cost=0.10)
    out = storage.query_metric_builder({"measure": "cost", "aggregation": "sum", "group_by": "auth_type"})
    assert {s["key"]: s["total"] for s in out["series"]} == {"api_key": 0.1, "oauth": 0.05}
    out = storage.query_metric_builder({"measure": "requests", "filters": [{"field": "auth_type", "value": "oauth"}]})
    assert out["series"][0]["total"] == 2


def test_query_time_bucket(storage):
    _seed(storage)
    out = storage.query_metric_builder({"measure": "requests", "bucket_seconds": 3600})
    pts = out["series"][0]["points"]
    assert sum(p["value"] for p in pts) == 3
    assert all(p["ts"] % 3600 == 0 for p in pts)


def test_endpoints():
    from loom.gateway.app import app

    c = TestClient(app)
    r = c.get("/api/metrics/fields")
    assert r.status_code == 200 and r.json()["measures"]
    assert c.post("/api/metrics/query", json={"measure": "password"}).status_code == 400
    assert c.post("/api/metrics/query", json={"measure": "cost", "group_by": "sql"}).status_code == 400
    assert c.post("/api/metrics/query", content="nope").status_code == 400
