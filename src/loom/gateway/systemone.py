"""Helpers for the ``POST /v1/systemone`` passthrough (System One decision models).

A System One request is ``{"model", "state", "questions"}`` and the answers are
probabilities. Loom forwards the body untouched and records the request. It
applies no thresholds and no decision logic.
"""

from __future__ import annotations

import json
from collections import Counter
from fnmatch import fnmatchcase
from typing import Any, Optional

from loom.config import SystemOneConfig, SystemOneUpstream

PATH = "/v1/systemone"

# Upstream response headers a client may act on.
FORWARDED_RESPONSE_HEADERS = ("retry-after", "request-id", "x-request-id")


def pick_upstream(cfg: SystemOneConfig, model: str) -> Optional[SystemOneUpstream]:
    """First upstream whose ``models`` pattern matches ``model``."""
    for upstream in cfg.upstreams:
        if any(fnmatchcase(model, pattern) for pattern in upstream.models):
            return upstream
    return None


def upstream_url(upstream: SystemOneUpstream) -> str:
    base = upstream.api_base.rstrip("/")
    return base + (PATH[len("/v1"):] if base.endswith("/v1") else PATH)


def question_tags(questions: Any) -> dict[str, str]:
    """Question count and types as request tags. Never includes question text."""
    if isinstance(questions, dict):
        items = list(questions.values())
    elif isinstance(questions, list):
        items = questions
    else:
        return {}
    types = Counter(
        str(q.get("type") or "unknown")[:32] if isinstance(q, dict) else "unknown"
        for q in items
    )
    tags = {"questions": str(len(items))}
    if types:
        tags["question_types"] = ",".join(f"{t}={n}" for t, n in sorted(types.items()))
    return tags


def parse_object(content: bytes) -> Optional[dict]:
    try:
        data = json.loads(content)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def input_cost(upstream: SystemOneUpstream, tokens_in: int, override: Any = None) -> float:
    """USD cost. Output is free; ``override`` is a ``pricing:`` entry (per 1K)."""
    if override is not None:
        return tokens_in * override.input / 1_000
    return tokens_in * upstream.input_price_per_1m / 1_000_000
