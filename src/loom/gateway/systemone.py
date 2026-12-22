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
from loom.netcheck import UnsafeURLError, validate_outbound_url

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


def validate_upstreams(items: Any) -> tuple[list[dict], list[str]]:
    """Check an upstream list sent to the API. Returns (clean list, errors)."""
    if not isinstance(items, list) or not items:
        return [], ["upstreams must be a non-empty list"]
    clean: list[dict] = []
    errors: list[str] = []
    for i, item in enumerate(items):
        try:
            up = SystemOneUpstream.model_validate(item)
        except ValueError:
            errors.append(f"upstream {i}: needs name, api_base, models and numeric price/timeout")
            continue
        if not up.name.strip() or not any(m.strip() for m in up.models):
            errors.append(f"upstream {i}: name and at least one model pattern are required")
        if not (up.input_price_per_1m >= 0 and up.timeout_seconds > 0):
            errors.append(f"upstream {i}: price must be >= 0 and timeout > 0")
        try:
            # LAN upstreams are a supported case; link-local stays blocked.
            validate_outbound_url(up.api_base, allow_private=True)
        except UnsafeURLError as exc:
            errors.append(f"upstream {i}: api_base rejected: {exc}")
        clean.append(up.model_dump())
    return clean, errors
