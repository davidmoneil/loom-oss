"""Comparison engine: Loom-tracked usage vs provider-reported usage.

Loom's `metrics` table (SQLite) is bucketed by (provider, model, time window)
and diffed against `ProviderUsageRecord` rows from the ingestion adapters.
Buckets where the provider reports usage that Loom never saw (or saw much
less of) are surfaced as discrepancies: shadow traffic bypassing the gateway.

Part of AIProjects-8rl7; this module is AIProjects-srdn.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .models import ProviderUsageRecord

BucketKey = tuple[str, str, datetime]

# A bucket is flagged when the provider-reported total exceeds Loom's by more
# than this percentage (and by more than zero tokens).
DEFAULT_THRESHOLD_PCT = 5.0


@dataclass(frozen=True, slots=True)
class UsageDiscrepancy:
    provider: str
    model: str
    window_start: datetime
    window_end: datetime
    loom_tokens: int
    provider_tokens: int
    loom_requests: int
    provider_requests: int
    token_variance: int  # provider - loom
    variance_pct: float | None  # None when Loom total is zero
    kind: str  # "shadow_traffic" | "loom_only" | "variance"


@dataclass
class UsageComparison:
    loom_usage_by_window: list[ProviderUsageRecord] = field(default_factory=list)
    provider_usage_by_window: list[ProviderUsageRecord] = field(default_factory=list)
    variance_pct: float | None = None  # overall (provider - loom) / loom * 100
    discrepancies: list[UsageDiscrepancy] = field(default_factory=list)

    @property
    def has_shadow_traffic(self) -> bool:
        return any(d.kind == "shadow_traffic" for d in self.discrepancies)


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def get_loom_usage_by_window(
    conn: sqlite3.Connection,
    start: datetime,
    end: datetime,
    window_seconds: int = 86400,
) -> list[ProviderUsageRecord]:
    """Bucket Loom's `metrics` rows by (provider, model, epoch-aligned window).

    Windows are aligned to the Unix epoch (UTC days by default, matching the
    provider usage APIs). Rows with a NULL provider or model are excluded.
    Only rows with start <= timestamp < end are counted.
    """
    if window_seconds <= 0:
        raise ValueError("window_seconds must be positive")
    rows = conn.execute(
        """
        SELECT provider, model,
               CAST(timestamp / ? AS INTEGER) * ? AS bucket,
               COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0),
               COUNT(*)
        FROM metrics
        WHERE provider IS NOT NULL AND model IS NOT NULL
          AND timestamp >= ? AND timestamp < ?
        GROUP BY provider, model, bucket
        ORDER BY bucket, provider, model
        """,
        (window_seconds, window_seconds, start.timestamp(), end.timestamp()),
    ).fetchall()
    return [
        ProviderUsageRecord(
            provider=provider,
            model=model,
            window_start=_utc(bucket),
            window_end=_utc(bucket + window_seconds),
            input_tokens=tin,
            output_tokens=tout,
            request_count=count,
        )
        for provider, model, bucket, tin, tout, count in rows
    ]


def _key(r: ProviderUsageRecord) -> BucketKey:
    return (r.provider, r.model, r.window_start)


def _total(r: ProviderUsageRecord | None) -> int:
    return 0 if r is None else r.input_tokens + r.output_tokens


def _pct(variance: int, base: int) -> float | None:
    return None if base == 0 else variance / base * 100.0


def compare_usage(
    loom: list[ProviderUsageRecord],
    provider: list[ProviderUsageRecord],
    threshold_pct: float = DEFAULT_THRESHOLD_PCT,
) -> UsageComparison:
    """Diff Loom-tracked usage against provider-reported usage.

    Buckets are keyed on (provider, model, window_start). Both inputs are
    `ProviderUsageRecord` lists, so Anthropic and OpenAI data (already
    normalized by their adapters) compare uniformly.
    """
    loom_map = {_key(r): r for r in loom}
    prov_map = {_key(r): r for r in provider}
    discrepancies: list[UsageDiscrepancy] = []

    for key in sorted(loom_map.keys() | prov_map.keys(), key=lambda k: (k[2], k[0], k[1])):
        l, p = loom_map.get(key), prov_map.get(key)
        lt, pt = _total(l), _total(p)
        variance = pt - lt
        pct = _pct(variance, lt)
        if l is None:
            kind = "shadow_traffic"
        elif p is None:
            kind = "loom_only"
        elif variance > 0 and (pct is None or pct > threshold_pct):
            kind = "variance"
        else:
            continue
        if kind == "shadow_traffic" and pt == 0:
            continue
        ref = p or l
        discrepancies.append(
            UsageDiscrepancy(
                provider=key[0],
                model=key[1],
                window_start=ref.window_start,
                window_end=ref.window_end,
                loom_tokens=lt,
                provider_tokens=pt,
                loom_requests=l.request_count if l else 0,
                provider_requests=p.request_count if p else 0,
                token_variance=variance,
                variance_pct=pct,
                kind=kind,
            )
        )

    loom_total = sum(_total(r) for r in loom)
    prov_total = sum(_total(r) for r in provider)
    return UsageComparison(
        loom_usage_by_window=sorted(loom, key=lambda r: (r.window_start, r.provider, r.model)),
        provider_usage_by_window=sorted(provider, key=lambda r: (r.window_start, r.provider, r.model)),
        variance_pct=_pct(prov_total - loom_total, loom_total),
        discrepancies=discrepancies,
    )
