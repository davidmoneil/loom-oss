"""Metric builder: whitelisted fields and a safe query for the dashboard.

The browser never sends SQL. It sends a spec (measure, filters, group-by,
time bucket) made only of whitelisted names. Column names come from the
tables below, values are bound as parameters, and aggregation runs in Python
over the filtered rows so SQLite and Postgres return identical results.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional

from loom.observability.request_tags import parse_tags_json

MAX_HOURS = 24 * 90
MAX_SERIES = 50
MAX_FILTERS = 10

# Numeric measures: name -> column (None = row count).
MEASURE_FIELDS: dict[str, Optional[str]] = {
    "requests": None,
    "tokens_in": "tokens_in",
    "tokens_out": "tokens_out",
    "cost": "cost_estimate",
    "latency_ms": "latency_ms",
    "tokens_saved": "tokens_saved",
}
AGGREGATIONS = ("count", "sum", "avg", "max")

# Dimensions: name -> column.
DIMENSION_COLUMNS: dict[str, str] = {
    "model": "model",
    "provider": "provider",
    "status": "status_code",
    "session": "session_id",
    "source": "source",
    "task_type": "task_type",
    "auth_type": "auth_type",
}
TAG_DIMENSIONS = ("job", "project", "persona")
TAG_PREFIX = "tag:"


def field_catalog() -> dict:
    """Payload for GET /api/metrics/fields."""
    measures = [
        {"name": n, "type": "number", "aggregations": ["count"] if c is None else ["sum", "avg", "max"]}
        for n, c in MEASURE_FIELDS.items()
    ]
    dims = [{"name": n, "type": "string"} for n in DIMENSION_COLUMNS]
    dims += [{"name": TAG_PREFIX + t, "type": "string", "source": "request_tags"} for t in TAG_DIMENSIONS]
    return {
        "measures": measures,
        "dimensions": dims,
        "aggregations": list(AGGREGATIONS),
        "limits": {"max_hours": MAX_HOURS, "max_series": MAX_SERIES, "max_filters": MAX_FILTERS},
    }


class MetricQueryError(ValueError):
    """Spec rejected (maps to HTTP 400)."""


def _is_dim(name: Any) -> bool:
    return isinstance(name, str) and (
        name in DIMENSION_COLUMNS
        or (name.startswith(TAG_PREFIX) and name[len(TAG_PREFIX):] in TAG_DIMENSIONS)
    )


def validate_spec(spec: dict) -> dict:
    if not isinstance(spec, dict):
        raise MetricQueryError("spec must be an object")
    measure = spec.get("measure", "requests")
    if measure not in MEASURE_FIELDS:
        raise MetricQueryError(f"field not allowed: {measure!r}")
    agg = spec.get("aggregation") or ("count" if MEASURE_FIELDS[measure] is None else "sum")
    if agg not in AGGREGATIONS:
        raise MetricQueryError(f"aggregation not allowed: {agg!r}")
    if MEASURE_FIELDS[measure] is None:
        agg = "count"
    elif agg == "count":
        raise MetricQueryError("count only applies to the requests measure")
    group_by = spec.get("group_by")
    if group_by is not None and not _is_dim(group_by):
        raise MetricQueryError(f"field not allowed: {group_by!r}")
    filters = spec.get("filters") or []
    if not isinstance(filters, list) or len(filters) > MAX_FILTERS:
        raise MetricQueryError("filters must be a list of at most %d" % MAX_FILTERS)
    clean = []
    for f in filters:
        if not isinstance(f, dict) or not _is_dim(f.get("field")):
            raise MetricQueryError(f"field not allowed: {(f or {}).get('field') if isinstance(f, dict) else f!r}")
        if not isinstance(f.get("value"), (str, int, float)) or isinstance(f.get("value"), bool):
            raise MetricQueryError("filter value must be a string or number")
        clean.append({"field": f["field"], "value": str(f["value"])})
    try:
        hours = int(spec.get("hours", 24))
        bucket = spec.get("bucket_seconds")
        bucket = int(bucket) if bucket is not None else None
    except (TypeError, ValueError):
        raise MetricQueryError("hours and bucket_seconds must be integers")
    if not 1 <= hours <= MAX_HOURS:
        raise MetricQueryError(f"hours must be 1..{MAX_HOURS}")
    if bucket is not None and bucket < 60:
        raise MetricQueryError("bucket_seconds must be >= 60")
    return {
        "measure": measure, "aggregation": agg, "group_by": group_by,
        "filters": clean, "hours": hours, "bucket_seconds": bucket,
    }


def run_query(execute: Callable[[str, tuple], list], ph: str, spec: dict) -> dict:
    """``execute(sql, params)`` returns rows as tuples; ``ph`` is the
    placeholder ('?' for SQLite, '%s' for Postgres)."""
    s = validate_spec(spec)
    col = MEASURE_FIELDS[s["measure"]]
    dim_cols = list(DIMENSION_COLUMNS.values())
    select = ["timestamp", col or "1", "tags"] + dim_cols
    where = [f"timestamp >= {ph}"]
    params: list = [time.time() - s["hours"] * 3600]
    tag_filters: list[tuple[str, str]] = []
    for f in s["filters"]:
        if f["field"] in DIMENSION_COLUMNS:
            c = DIMENSION_COLUMNS[f["field"]]
            # status_code is INTEGER; compare as text so both backends agree.
            where.append(f"CAST({c} AS TEXT) = {ph}")
            params.append(f["value"])
        else:
            tag_filters.append((f["field"][len(TAG_PREFIX):], f["value"]))
    rows = execute(
        f"SELECT {', '.join(select)} FROM metrics WHERE {' AND '.join(where)}",
        tuple(params),
    )
    dim_idx = {n: 3 + i for i, n in enumerate(DIMENSION_COLUMNS)}
    gb = s["group_by"]
    # series key -> bucket -> [sum, count, max]
    acc: dict[str, dict[int, list]] = {}
    for r in rows:
        tags = None
        if tag_filters or (gb and gb.startswith(TAG_PREFIX)):
            tags = parse_tags_json(r[2])
            if any(str(tags.get(n)) != v for n, v in tag_filters):
                continue
        if gb is None:
            key = "all"
        elif gb in dim_idx:
            v = r[dim_idx[gb]]
            key = "unknown" if v is None or v == "" else str(v)
        else:
            v = (tags or {}).get(gb[len(TAG_PREFIX):])
            key = "untagged" if v is None else str(v)
        b = int(r[0] // s["bucket_seconds"]) * s["bucket_seconds"] if s["bucket_seconds"] else 0
        val = float(r[1] or 0)
        slot = acc.setdefault(key, {}).setdefault(b, [0.0, 0, val])
        slot[0] += val
        slot[1] += 1
        slot[2] = max(slot[2], val)

    def final(slot: list) -> float:
        agg = s["aggregation"]
        out = slot[1] if agg == "count" else slot[0] if agg == "sum" else slot[2] if agg == "max" else slot[0] / slot[1]
        return round(float(out), 6)

    series = []
    for key, buckets in acc.items():
        points = [{"ts": b, "value": final(sl)} for b, sl in sorted(buckets.items())]
        total_slot = [sum(sl[0] for sl in buckets.values()), sum(sl[1] for sl in buckets.values()),
                      max(sl[2] for sl in buckets.values())]
        series.append({"key": key, "total": final(total_slot), "points": points})
    series.sort(key=lambda x: (-x["total"], x["key"]))
    return {"spec": s, "series": series[:MAX_SERIES], "truncated": len(series) > MAX_SERIES}
