"""Tests for the Loom-vs-provider usage comparison engine."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from loom.reconciliation.anthropic_usage import normalize_anthropic_usage
from loom.reconciliation.comparison import (
    UsageComparison,
    compare_usage,
    get_loom_usage_by_window,
)
from loom.reconciliation.models import ProviderUsageRecord
from loom.reconciliation.openai_usage import normalize_openai_usage

D1 = datetime(2025, 8, 14, tzinfo=timezone.utc)
D2 = datetime(2025, 8, 15, tzinfo=timezone.utc)
D3 = datetime(2025, 8, 16, tzinfo=timezone.utc)


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.execute(
        "CREATE TABLE metrics (id INTEGER PRIMARY KEY, timestamp REAL, model TEXT,"
        " provider TEXT, tokens_in INTEGER, tokens_out INTEGER)"
    )
    return c


def add(conn, ts, provider, model, tin, tout):
    conn.execute(
        "INSERT INTO metrics (timestamp, provider, model, tokens_in, tokens_out) VALUES (?,?,?,?,?)",
        (ts.timestamp(), provider, model, tin, tout),
    )


def rec(provider, model, start, tin, tout, n=1):
    return ProviderUsageRecord(provider, model, start, start.replace(day=start.day + 1), tin, tout, n)


def test_bucketing_sums_within_window(conn):
    add(conn, D1.replace(hour=3), "anthropic", "claude", 100, 10)
    add(conn, D1.replace(hour=20), "anthropic", "claude", 50, 5)
    out = get_loom_usage_by_window(conn, D1, D3)
    assert len(out) == 1
    assert (out[0].input_tokens, out[0].output_tokens, out[0].request_count) == (150, 15, 2)
    assert out[0].window_start == D1 and out[0].window_end == D2


def test_bucketing_splits_days_and_models(conn):
    add(conn, D1.replace(hour=1), "anthropic", "a", 1, 1)
    add(conn, D1.replace(hour=2), "anthropic", "b", 1, 1)
    add(conn, D2.replace(hour=1), "anthropic", "a", 1, 1)
    assert len(get_loom_usage_by_window(conn, D1, D3)) == 3


def test_bucketing_excludes_null_provider_and_out_of_range(conn):
    add(conn, D1.replace(hour=1), None, "a", 5, 5)
    add(conn, D3, "anthropic", "a", 5, 5)
    assert get_loom_usage_by_window(conn, D1, D3) == []


def test_bucketing_rejects_bad_window(conn):
    with pytest.raises(ValueError):
        get_loom_usage_by_window(conn, D1, D2, window_seconds=0)


def test_matching_usage_has_no_discrepancies():
    r = rec("anthropic", "m", D1, 100, 10)
    c = compare_usage([r], [r])
    assert isinstance(c, UsageComparison)
    assert c.discrepancies == []
    assert c.variance_pct == 0.0


def test_provider_only_bucket_is_shadow_traffic():
    c = compare_usage([], [rec("anthropic", "m", D1, 100, 10, 4)])
    assert c.has_shadow_traffic
    d = c.discrepancies[0]
    assert d.kind == "shadow_traffic" and d.token_variance == 110 and d.variance_pct is None
    assert d.provider_requests == 4 and d.loom_requests == 0


def test_provider_exceeding_loom_flags_variance():
    c = compare_usage([rec("anthropic", "m", D1, 100, 0)], [rec("anthropic", "m", D1, 200, 0)])
    assert c.discrepancies[0].kind == "variance"
    assert c.discrepancies[0].variance_pct == 100.0
    assert c.variance_pct == 100.0


def test_small_variance_under_threshold_ignored():
    c = compare_usage([rec("anthropic", "m", D1, 1000, 0)], [rec("anthropic", "m", D1, 1020, 0)])
    assert c.discrepancies == []


def test_loom_only_bucket_reported():
    c = compare_usage([rec("openai", "g", D1, 10, 10)], [])
    assert c.discrepancies[0].kind == "loom_only"
    assert not c.has_shadow_traffic


def test_zero_loom_total_no_division_error():
    c = compare_usage([], [])
    assert c.variance_pct is None and c.discrepancies == []


def test_anthropic_and_openai_normalized_compare():
    anth = normalize_anthropic_usage(
        {"data": [{"starting_at": "2025-08-14T00:00:00Z", "ending_at": "2025-08-15T00:00:00Z",
                   "results": [{"model": "claude", "uncached_input_tokens": 100,
                                "output_tokens": 10, "num_requests": 2}]}]}
    )
    oai = normalize_openai_usage(
        {"data": [{"start_time": 1755129600, "end_time": 1755216000,
                   "results": [{"model": "gpt-4o", "input_tokens": 300,
                                "output_tokens": 30, "num_model_requests": 3}]}]}
    )
    loom = [rec("anthropic", "claude", D1, 100, 10, 2)]
    c = compare_usage(loom, anth + oai)
    assert [d.provider for d in c.discrepancies] == ["openai"]
    assert c.discrepancies[0].kind == "shadow_traffic"
    assert len(c.provider_usage_by_window) == 2 and len(c.loom_usage_by_window) == 1
