"""Loom gateway — FastAPI application.

A transparent proxy that speaks the OpenAI and Anthropic wire formats and
forwards requests to upstream providers, adding three optimizations along the
way:

* **Routing** — when a client requests ``model="auto"`` the routing engine picks
  a concrete model based on the inferred task type and the caller's source
  policy.
* **Compression** — graduated content compression is exposed at ``/v1/compress``.
* **Detection** — determinism/tier detection is exposed at ``/v1/detect``.

API keys are *pass-through*: they are read from the inbound request headers and
forwarded to the upstream provider. The server never stores provider keys.

Sibling engine modules (routing, detection, compression, observability) are
imported defensively — if one is unavailable the gateway still boots and the
affected feature degrades gracefully rather than crashing the process.
"""

from __future__ import annotations

import asyncio
import dataclasses
import math
import gzip
import hashlib
import json
import os
import pathlib
import re
import threading
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from loom import __version__
from loom import pricing
from loom.config import LoomConfig, ModelConfig, SourcePolicy, SystemOneConfig
from loom.observability.request_tags import (
    HeaderObserver,
    RequestTagsMiddleware,
    current_tags,
)
from loom.observability.reply_summary import (
    conversation_position as _conversation_position,
    is_user_prompt as _reply_is_user_prompt,
    turn_shape as _reply_turn_shape,
    summarize_message as _summarize_message,
    summarize_sse as _summarize_sse,
)
from loom.gateway.auth import (
    STORAGE_UNAVAILABLE,
    check_request_auth,
    gateway_keys_exist,
    is_public_path,
)
from loom.gateway import systemone
from loom.gateway.endpoint_limits import EndpointLimiter, LimitedBackend
from loom.logging_setup import configure_logging, get_logger
from loom.netcheck import UnsafeURLError, validate_outbound_url
from loom.storage import LoomStorage, create_storage

from .providers import (
    AnthropicBackend,
    GeminiBackend,
    OllamaBackend,
    OpenAIBackend,
    ProviderBackend,
    ProviderError,
)
from loom.gateway.schemas import (
    AuditContentResponse,
    AuditPageResponse,
    CompressionSummaryResponse,
    ConfigResponse,
    CostSummaryResponse,
    GovernorOverrideDeleteResponse,
    GovernorSettingsResponse,
    GovernorStatusResponse,
    HealthResponse,
    MetricsResponse,
    MetricsTimeseriesResponse,
    ModelListResponse,
    RateLimitResponse,
    RequestTagsResponse,
    RoutingStatsResponse,
    RoutingTableResponse,
    ScannerRuleUpdateResponse,
    ScannerRulesResponse,
    ScannerStatsResponse,
    SessionDetailResponse,
    SessionListResponse,
)

# --- Optional engines (owned by sibling agents) -----------------------------
# Imported defensively so a missing/in-progress module cannot stop the gateway.
try:
    from loom.observability import AuditLogger  # type: ignore
except Exception:  # pragma: no cover - degraded mode
    AuditLogger = None  # type: ignore

try:
    from loom.observability.ratelimit_sink import build_sink as _build_ratelimit_sink
except Exception:  # pragma: no cover - degraded mode
    _build_ratelimit_sink = None  # type: ignore

try:
    from loom.routing.engine import RoutingEngine  # type: ignore
except Exception:  # pragma: no cover - degraded mode
    RoutingEngine = None  # type: ignore

try:
    from loom.routing.providers import TIER_ORDER  # type: ignore
except Exception:  # pragma: no cover - degraded mode
    TIER_ORDER = {}  # type: ignore

try:
    from loom.detection.engine import DetectionEngine, classify_task_type as _detection_classify  # type: ignore
except Exception:  # pragma: no cover - degraded mode
    DetectionEngine = None  # type: ignore
    _detection_classify = None

try:
    from loom.detection.laya_shadow import LayaShadowClient  # type: ignore
except Exception:  # pragma: no cover - degraded mode / optional dependency
    LayaShadowClient = None  # type: ignore

try:
    from loom.compression.processor import ContentProcessor  # type: ignore
except Exception:  # pragma: no cover - degraded mode
    ContentProcessor = None  # type: ignore

try:
    from loom.compression.relevance import record_request_content  # type: ignore
except Exception:  # pragma: no cover - degraded mode
    record_request_content = None  # type: ignore

try:
    from loom.scanner import SensitiveDataScanner  # type: ignore
except Exception:  # pragma: no cover - degraded mode
    SensitiveDataScanner = None  # type: ignore

try:
    from loom.governor import GovernorValidationError, ThrottleGovernor  # type: ignore
except Exception:  # pragma: no cover - degraded mode
    ThrottleGovernor = None  # type: ignore
    GovernorValidationError = None  # type: ignore

try:
    from loom.compression.tiers import resolve_tier, strip_loom_tag, add_loom_tag, content_hash  # type: ignore
except Exception:  # pragma: no cover - degraded mode
    resolve_tier = None  # type: ignore

try:
    from loom.routing.programmatic_search import get_search_tier  # type: ignore
except Exception:  # pragma: no cover - degraded mode
    get_search_tier = None  # type: ignore

try:
    from loom.gateway.reroute import reroute_to_cloud, _ollama_generate_envelope, _ollama_chat_envelope  # type: ignore
except Exception:  # pragma: no cover - degraded mode
    reroute_to_cloud = None  # type: ignore


# --------------------------------------------------------------------------- #
#  Application state
# --------------------------------------------------------------------------- #
class GatewayState:
    """Holds long-lived objects created at startup and reused per request."""

    def __init__(self) -> None:
        self.started_at: float = time.time()
        self.request_count: int = 0
        self.error_count: int = 0
        # Cumulative compression rollup (estimated tokens) for /health.
        self.comp_tokens_before: int = 0
        self.comp_tokens_after: int = 0
        # Per-block-type rollup: {"tool_result": {"before": n, "after": n}, ...}
        self.comp_by_type: dict = {}
        # Cumulative skip/apply-reason rollup for /health (see _fold_skip_stats).
        self.comp_skip_stats: dict[str, int] = {}
        self.config: LoomConfig = LoomConfig()
        self.backends: dict[str, ProviderBackend] = {}
        # Created on the first /v1/systemone request.
        self.systemone_client: Optional[httpx.AsyncClient] = None
        # model id / display name -> (provider_name, ModelConfig)
        self.model_index: dict[str, tuple[str, ModelConfig]] = {}
        self.storage: Optional[LoomStorage] = None
        # Set when the configured storage backend failed to connect. Auth then
        # fails CLOSED (protected paths return 503) until a reconnect succeeds;
        # it must never be read as "no keys provisioned".
        self.storage_unavailable: bool = False
        self.storage_error: Optional[str] = None
        self.storage_reconnect_task: Optional[asyncio.Task] = None
        self.audit: Any = None
        self.ratelimit_sink: Any = None
        self.routing: Any = None
        self.detection: Any = None
        self.laya_shadow: Any = None
        self.compression: Any = None
        self.variants: Any = None
        self.scanner: Any = None
        self.governor: Any = None
        self.header_observer: Any = HeaderObserver()
        self.endpoint_limiter = EndpointLimiter()

    def build_backend(self, provider_name: str, api_base: str) -> ProviderBackend:
        name = provider_name.lower()
        if name == "anthropic":
            return AnthropicBackend(api_base)
        if name == "gemini":
            return GeminiBackend(api_base)
        if name == "ollama":
            return OllamaBackend(api_base)
        # Everything else is treated as OpenAI-compatible.
        return OpenAIBackend(api_base)

    def index_models(self) -> None:
        self.model_index.clear()
        for provider in self.config.providers:
            for model in provider.models:
                self.model_index[model.model_id] = (provider.name, model)
                if model.display_name:
                    self.model_index.setdefault(
                        model.display_name, (provider.name, model)
                    )

    def resolve_provider(self, model: str) -> Optional[tuple[str, ModelConfig]]:
        """Map a requested model to (provider_name, ModelConfig).

        Falls back to name-prefix inference, then to the sole configured
        provider, so a proxied model that isn't explicitly listed can still be
        forwarded.
        """
        if model in self.model_index:
            return self.model_index[model]

        lowered = model.lower()
        guess: Optional[str] = None
        if lowered.startswith("claude") or "anthropic" in lowered:
            guess = "anthropic"
        elif lowered.startswith(("gpt", "o1", "o3", "o4", "text-")):
            guess = "openai"
        elif lowered.startswith("gemini"):
            guess = "gemini"
        elif lowered.startswith("grok"):
            guess = "xai"
        if guess:
            for provider in self.config.providers:
                if provider.name == guess:
                    return provider.name, ModelConfig(model_id=model, display_name=model)

        if len(self.config.providers) == 1:
            only = self.config.providers[0]
            return only.name, ModelConfig(model_id=model, display_name=model)
        return None


def _extract_tokens(usage_or_response: Any) -> tuple[int, int, int, int]:
    """Pull (tokens_in, tokens_out, cache_read, cache_creation) from any provider's response shape.

    Handles: OpenAI (usage.prompt_tokens), Anthropic (usage.input_tokens),
    Ollama (top-level prompt_eval_count), Gemini (usageMetadata.promptTokenCount).
    tokens_in includes cache tokens; cache_read/cache_creation carry the split
    (Anthropic only — 0 for providers without prompt caching).
    """
    if not isinstance(usage_or_response, dict):
        return 0, 0, 0, 0
    d = usage_or_response
    tokens_in = (
        d.get("prompt_tokens")
        or d.get("input_tokens")
        or d.get("prompt_eval_count")  # Ollama
        or (d.get("usageMetadata") or {}).get("promptTokenCount")  # Gemini
        or 0
    )
    cache_creation = d.get("cache_creation_input_tokens", 0) or 0
    cache_read = d.get("cache_read_input_tokens", 0) or 0
    tokens_in += cache_creation
    tokens_in += cache_read
    tokens_out = (
        d.get("completion_tokens")
        or d.get("output_tokens")
        or d.get("eval_count")  # Ollama
        or (d.get("usageMetadata") or {}).get("candidatesTokenCount")  # Gemini
        or 0
    )
    try:
        return (
            int(tokens_in or 0),
            int(tokens_out or 0),
            int(cache_read or 0),
            int(cache_creation or 0),
        )
    except (TypeError, ValueError):
        return 0, 0, 0, 0


_COMMAND_NAME_RE = re.compile(r"<command-name>\s*/?([\w:.-]+)\s*</command-name>")


def _extract_skill(messages: Optional[list[dict]]) -> Optional[str]:
    """Most recently invoked Claude Code skill/command in the conversation.

    Claude Code injects a <command-name> block into the user message that
    triggered a slash command; every request after that point is attributed
    to that command until a newer one appears.
    """
    if not messages:
        return None
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            texts = [content]
        elif isinstance(content, list):
            texts = [
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
        else:
            continue
        for text in texts:
            matches = _COMMAND_NAME_RE.findall(text)
            if matches:
                return matches[-1]
    return None


try:
    from loom.gateway.providers.anthropic import SINK_ONLY_KEYS as _SINK_ONLY_KEYS
except Exception:  # pragma: no cover
    _SINK_ONLY_KEYS = frozenset()

_UA_FAMILIES = (
    ("claude-cli", "claude-cli"),
    ("claude-code", "claude-cli"),
    ("claude-sdk", "sdk-cli"),
    ("anthropic", "sdk-cli"),
    ("curl", "curl"),
    ("python", "python"),
    ("node", "node"),
    ("go-http", "go"),
)


def _client_identity(headers: Any) -> tuple[str, str]:
    """Return (client_app, client_job) from request headers.

    client_app is the client's ``x-app`` header, else a short user-agent
    family (never the full UA string). client_job is the optional
    ``x-nexus-job`` header, empty when absent. Never raises.
    """
    try:
        app = (headers.get("x-app") or "").strip()[:64]
        if not app:
            ua = (headers.get("user-agent") or "").lower()
            for needle, family in _UA_FAMILIES:
                if needle in ua:
                    app = family
                    break
            else:
                app = "unknown" if ua else ""
        job = (headers.get("x-nexus-job") or "").strip()[:128]
        return app, job
    except Exception:
        return "", ""


def _stream_stop_reason(lines: list[str]) -> Optional[str]:
    """Last Anthropic ``stop_reason`` found in SSE data lines, if any."""
    found = None
    for line in lines:
        if not line.startswith("data: ") or "stop_reason" not in line:
            continue
        try:
            event = json.loads(line[6:].strip())
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        sr = (event.get("delta") or {}).get("stop_reason") or (
            (event.get("message") or {}).get("stop_reason")
        )
        if sr:
            found = sr
    return found


_REQUEST_PARAM_KEYS = ("tool_choice", "max_tokens", "temperature", "top_p", "thinking", "stop_sequences")


def _request_params(body: dict) -> Optional[dict]:
    """Non-content request settings for the content log; tools by name only."""
    params = {k: body[k] for k in _REQUEST_PARAM_KEYS if body.get(k) is not None}
    tools = body.get("tools") or body.get("functions")
    if tools:
        params["tools"] = [
            t.get("name") or (t.get("function") or {}).get("name") for t in tools if isinstance(t, dict)
        ]
    return params or None


def _record_request(
    state: GatewayState,
    *,
    request_id: str,
    method: str,
    path: str,
    source: str,
    provider: str,
    model: str,
    requested_model: Optional[str],
    task_type: str,
    routing_reason: str,
    status_code: int,
    latency_ms: float,
    usage: Any = None,
    cost: float = 0.0,
    messages: Optional[list[dict]] = None,
    response_text: Optional[str] = None,
    result: Optional[dict] = None,
    compressed: bool = False,
    compression_ratio: float = 1.0,
    tokens_saved: int = 0,
    tier: Optional[str] = None,
    ratelimit: Optional[dict] = None,
    session_id: Optional[str] = None,
    skip_reasons: Optional[dict] = None,
    tokens_before: int = 0,
    tokens_after: int = 0,
    by_block_type: Optional[str] = None,
    client_app: Optional[str] = None,
    client_job: Optional[str] = None,
    stop_reason: Optional[str] = None,
    tags: Optional[dict] = None,
    system: Any = None,
    request_params: Optional[dict] = None,
    reply: Optional[dict] = None,
    position: Optional[dict] = None,
) -> None:
    """Persist + audit a completed request. Never raises into the request path.

    ``reply`` is a content-free summary of the model's reply (see
    ``observability.reply_summary``); ``position`` is the request's
    turn/hop index, taken from the messages before compression.
    """
    if reply is None and isinstance(result, dict):
        reply = _summarize_message(result)
    if stop_reason is None and reply:
        stop_reason = reply.get("stop_reason")
    tokens_in, tokens_out, cache_read, cache_creation = _extract_tokens(usage)
    if tags is None:
        tags = current_tags.get()
    tags_json = (
        json.dumps(tags, separators=(",", ":"), sort_keys=True) if tags else None
    )
    # Sink-only extras ride on the ratelimit snapshot; keep them out of the
    # audit row and the rate_limits table.
    upstream_request_id = None
    auth_type = None
    sink_rl = ratelimit
    if ratelimit:
        upstream_request_id = ratelimit.get("upstream_request_id")
        # "oauth" / "api_key" label only; "auth_type" alone is not a snapshot,
        # so it never makes an otherwise header-less response look like one.
        auth_type = ratelimit.get("auth_type")
        sink_rl = {k: v for k, v in ratelimit.items() if k != "auth_type"} or None
        ratelimit = {k: v for k, v in (sink_rl or {}).items() if k not in _SINK_ONLY_KEYS}
    skill = _extract_skill(messages)
    skip_reasons_json = (
        json.dumps(skip_reasons, separators=(",", ":")) if skip_reasons else None
    )

    if state.storage is not None:
        try:
            state.storage.record_metrics(
                request_id=request_id,
                model=model,
                requested_model=requested_model,
                provider=provider,
                task_type=task_type,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                latency_ms=latency_ms,
                cost=cost,
                source=source,
                compressed=compressed,
                compression_ratio=compression_ratio,
                tokens_saved=tokens_saved,
                tier=tier,
                session_id=session_id,
                status_code=status_code,
                cache_read_tokens=cache_read,
                cache_creation_tokens=cache_creation,
                skill=skill,
                skip_reasons=skip_reasons_json,
                tokens_before=tokens_before,
                tokens_after=tokens_after,
                by_block_type=by_block_type,
                tags=tags_json,
                turn_index=(position or {}).get("turn_index"),
                hop_index=(position or {}).get("hop_index"),
                tool_calls_this_turn=(position or {}).get("tool_calls_this_turn"),
                stop_reason=stop_reason,
                tool_names=",".join((reply or {}).get("tool_names") or []) or None,
                tool_actions=",".join((reply or {}).get("tool_actions") or []) or None,
                auth_type=auth_type,
            )
            if (reply or {}).get("tool_signatures"):
                state.storage.record_action_signatures(reply["tool_signatures"])
            if (reply or {}).get("shadow_hits"):
                state.storage.record_shadow_hits(reply["shadow_hits"])
        except Exception:
            pass
        try:
            state.storage.record_routing_decision(
                request_id=request_id,
                source=source,
                task_type=task_type,
                model=model,
                reason=routing_reason,
                model_recommended=requested_model,
            )
        except Exception:
            pass
        if ratelimit:
            try:
                state.storage.record_rate_limits(
                    request_id=request_id,
                    provider=provider,
                    model=model,
                    ratelimit=ratelimit,
                    auth_type=auth_type,
                )
            except Exception:
                pass

    if state.audit is not None:
        try:
            audit_kwargs: dict = dict(
                request_id=request_id,
                method=method,
                path=path,
                source=source,
                model=model,
                requested_model=requested_model,
                provider=provider,
                task_type=task_type,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                latency_ms=latency_ms,
                cost_estimate=cost,
                routing_reason=routing_reason,
                status_code=status_code,
                session_id=session_id,
                upstream_request_id=upstream_request_id,
                client_app=client_app,
                client_job=client_job,
                auth_type=auth_type,
            )
            if tags:
                audit_kwargs["tags"] = tags
            if stop_reason:
                audit_kwargs["stop_reason"] = stop_reason
            if reply:
                audit_kwargs["tool_names"] = reply.get("tool_names") or None
                audit_kwargs["tool_actions"] = reply.get("tool_actions") or None
                audit_kwargs["block_types"] = reply.get("block_types") or None
            if position:
                audit_kwargs["turn_index"] = position.get("turn_index")
                audit_kwargs["hop_index"] = position.get("hop_index")
            if ratelimit:
                audit_kwargs["ratelimit"] = ratelimit
            if skip_reasons_json:
                audit_kwargs["skip_reasons"] = skip_reasons_json
            if usage and isinstance(usage, dict):
                cache_read = usage.get("cache_read_input_tokens", 0) or 0
                cache_creation = usage.get("cache_creation_input_tokens", 0) or 0
                if cache_read or cache_creation:
                    audit_kwargs["cache_read_tokens"] = cache_read
                    audit_kwargs["cache_creation_tokens"] = cache_creation
            state.audit.log_request(**audit_kwargs)
        except Exception:
            pass
        try:
            state.audit.log_metrics(
                request_id=request_id,
                model=model,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                latency_ms=latency_ms,
                cost_estimate=cost,
            )
        except Exception:
            pass

    if state.ratelimit_sink is not None and sink_rl and provider == "anthropic":
        try:
            state.ratelimit_sink.emit(
                method=method,
                path=path,
                status_code=status_code,
                model=model,
                ratelimit=sink_rl,
                # tokens_in includes cache tokens; the table stores the raw split
                tokens_in=max(tokens_in - cache_read - cache_creation, 0),
                tokens_out=tokens_out,
                cache_creation_tokens=cache_creation,
                cache_read_tokens=cache_read,
                cost_usd=cost,
                latency_ms=latency_ms,
                stop_reason=stop_reason,
                auth_type=auth_type,
                reply=reply,
                position=position,
            )
        except Exception:
            pass

    if (
        record_request_content is not None
        and messages
        and status_code == 200
        and state.storage is not None
    ):
        try:
            record_request_content(messages, state.storage, source=source)
        except Exception:
            pass

    if state.audit is not None and messages and state.scanner is not None:
        try:
            response_content = None
            stop_reason_val = None
            response_model_val = None
            if result and isinstance(result, dict):
                response_content = result.get("content")
                stop_reason_val = result.get("stop_reason")
                response_model_val = result.get("model")
            if stop_reason_val is None:
                stop_reason_val = stop_reason
            state.audit.log_content(
                request_id=request_id,
                model=model,
                source=source,
                provider=provider,
                messages=messages,
                response_text=response_text,
                content_logging=state.scanner.content_logging,
                response_content=response_content,
                usage=usage,
                stop_reason=stop_reason_val,
                response_model=response_model_val,
                system=system,
                request_params=request_params,
                reply=reply,
                position=position,
            )
        except Exception:
            pass


def _record_upstream_429(
    state: GatewayState,
    *,
    request_id: str,
    path: str,
    source: str,
    provider: str,
    model: Optional[str],
    requested_model: Optional[str],
    ratelimit: Optional[dict],
    latency_ms: float,
    method: str = "POST",
    session_id: Optional[str] = None,
    client_app: Optional[str] = None,
    client_job: Optional[str] = None,
) -> None:
    """Record one upstream 429 attempt: an audit row plus a sink row.

    Used for the intermediate 429 of a retried call and for a terminal 429 that
    ends in a ProviderError. Writes no metrics/routing rows (the final attempt
    owns those) and never raises into the request path.
    """
    try:
        snap = dict(ratelimit or {})
        auth_type = snap.pop("auth_type", None)
        upstream_request_id = snap.get("upstream_request_id")
        audit_rl = {k: v for k, v in snap.items() if k not in _SINK_ONLY_KEYS}
        if state.audit is not None:
            try:
                kwargs: dict = dict(
                    request_id=request_id,
                    method=method,
                    path=path,
                    source=source,
                    model=model,
                    requested_model=requested_model,
                    provider=provider,
                    status_code=429,
                    latency_ms=latency_ms,
                    session_id=session_id,
                    upstream_request_id=upstream_request_id,
                    client_app=client_app,
                    client_job=client_job,
                    auth_type=auth_type,
                )
                tags = current_tags.get()
                if tags:
                    kwargs["tags"] = tags
                if audit_rl:
                    kwargs["ratelimit"] = audit_rl
                state.audit.log_request(**kwargs)
            except Exception:
                pass
        if state.ratelimit_sink is not None and provider == "anthropic":
            try:
                state.ratelimit_sink.emit(
                    method=method,
                    path=path,
                    status_code=429,
                    model=model,
                    ratelimit=snap,
                    latency_ms=latency_ms,
                    auth_type=auth_type,
                )
            except Exception:
                pass
    except Exception:
        pass


def _make_429_hook(
    state: GatewayState,
    *,
    request_id: str,
    path: str,
    source: str,
    provider: str,
    model: Optional[str],
    requested_model: Optional[str],
    t0: float,
    session_id: Optional[str],
    client_app: Optional[str],
    client_job: Optional[str],
) -> Callable[[dict], None]:
    """Build the per-request callback the Anthropic backend calls on a retried 429."""

    def _hook(snapshot: dict) -> None:
        _record_upstream_429(
            state, request_id=request_id, path=path, source=source,
            provider=provider, model=model, requested_model=requested_model,
            ratelimit=snapshot,
            latency_ms=round((time.monotonic() - t0) * 1000, 2),
            session_id=session_id, client_app=client_app, client_job=client_job,
        )

    return _hook


def _audit_error(state: GatewayState, request_id: str, path: str, source: str, status_code: int) -> None:
    if state.audit is None:
        return
    try:
        state.audit.log_request(
            request_id=request_id,
            method="POST",
            path=path,
            source=source,
            status_code=status_code,
        )
    except Exception:
        pass


def _extract_usage(result: Any, provider: str) -> dict:
    """Extract a normalized usage dict from any provider's response."""
    if not isinstance(result, dict):
        return {}
    if provider == "ollama":
        return {
            "prompt_tokens": result.get("prompt_eval_count", 0),
            "completion_tokens": result.get("eval_count", 0),
        }
    if provider == "gemini":
        um = result.get("usageMetadata", {})
        return {
            "prompt_tokens": um.get("promptTokenCount", 0),
            "completion_tokens": um.get("candidatesTokenCount", 0),
        }
    # OpenAI / Anthropic both put usage in a sub-dict
    return result.get("usage") or {}


def _normalize_response(result: dict, provider: str, model: str) -> dict:
    """Normalize any provider's response to OpenAI chat completion format."""
    if provider == "ollama":
        msg = result.get("message", {})
        content = msg.get("content", "")
        return {
            "id": f"chatcmpl-loom-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop" if result.get("done") else None,
                }
            ],
            "usage": {
                "prompt_tokens": result.get("prompt_eval_count", 0),
                "completion_tokens": result.get("eval_count", 0),
                "total_tokens": (result.get("prompt_eval_count", 0)
                                 + result.get("eval_count", 0)),
            },
        }
    if provider == "gemini":
        candidates = result.get("candidates", [{}])
        text = ""
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            text = "".join(p.get("text", "") for p in parts)
        um = result.get("usageMetadata", {})
        return {
            "id": f"chatcmpl-loom-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": um.get("promptTokenCount", 0),
                "completion_tokens": um.get("candidatesTokenCount", 0),
                "total_tokens": um.get("totalTokenCount", 0),
            },
        }
    if provider == "anthropic":
        content_blocks = result.get("content", [])
        text = ""
        if isinstance(content_blocks, list):
            text = "".join(
                b.get("text", "") for b in content_blocks
                if isinstance(b, dict) and b.get("type") == "text"
            )
        usage = result.get("usage", {})
        return {
            "id": f"chatcmpl-loom-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": result.get("stop_reason", "stop"),
                }
            ],
            "usage": {
                "prompt_tokens": usage.get("input_tokens", 0),
                "completion_tokens": usage.get("output_tokens", 0),
                "total_tokens": (
                    usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
                ),
            },
        }
    # OpenAI responses are already in standard format
    return result


def _cache_write_split(usage: Any, cache_creation: int) -> tuple[int, int]:
    """(5-minute, 1-hour) cache-write tokens. Unsplit writes count as 5-minute."""
    detail = usage.get("cache_creation") if isinstance(usage, dict) else None
    if isinstance(detail, dict):
        try:
            w5 = int(detail.get("ephemeral_5m_input_tokens") or 0)
            w1 = int(detail.get("ephemeral_1h_input_tokens") or 0)
        except (TypeError, ValueError):
            w5 = w1 = 0
        if w5 or w1:
            return w5, w1
    return cache_creation, 0


_unpriced_warned: set[str] = set()


def _model_cost(model_cfg: Optional[ModelConfig], usage: Any) -> float:
    """Estimated USD cost of one request.

    Price source, first match wins: ``pricing:`` in loom.yaml, a non-zero price
    on the configured model, the built-in table in loom/pricing.py. A model with
    none of these (e.g. a local model) costs 0.
    """
    if model_cfg is None:
        return 0.0
    tokens_in, tokens_out, cache_read, cache_creation = _extract_tokens(usage)
    w5, w1 = _cache_write_split(usage, cache_creation)
    model_id = model_cfg.model_id
    price = pricing.lookup_price(model_id, pricing._overrides) if pricing._overrides else None
    if price is None and (model_cfg.cost_per_1k_input or model_cfg.cost_per_1k_output):
        table = pricing.lookup_price(model_id)
        price = pricing.ModelPrice(
            input=model_cfg.cost_per_1k_input,
            output=model_cfg.cost_per_1k_output,
            cache_read=table.cache_read if table else None,
        )
    if price is None:
        price = pricing.lookup_price(model_id)
    if price is None:
        if model_id and model_id.lower().startswith(("claude", "gpt", "o1", "o3", "o4", "gemini", "grok")) \
                and model_id not in _unpriced_warned:
            _unpriced_warned.add(model_id)
            get_logger("loom.gateway").warning("no price for model %s: cost recorded as 0 (add it under pricing: in loom.yaml)", model_id)
        return 0.0
    return pricing.estimate_cost(price, tokens_in, tokens_out, cache_read, w5, w1)


# --------------------------------------------------------------------------- #
#  Routing helpers
# --------------------------------------------------------------------------- #
def _classify_task_type(body: dict, messages: list[dict]) -> str:
    """Classify the task type for routing decisions.

    Delegates to the detection engine's 7-type classifier when available,
    falling back to a lightweight heuristic for tool_use detection (which
    the detection engine doesn't cover since it's request-structure-based).

    Intent is per human turn, not per request: the classifier sees only the
    latest genuine user prompt (not a tool_result carried in a user-role
    message). Every tool hop resends the whole conversation, so a hop's latest
    genuine prompt is the turn's prompt and it inherits the turn's task_type
    with no per-session cache. "Has tools" is structural, not intent.
    """
    if _detection_classify is not None:
        prompt = None
        for msg in reversed(messages or []):
            if _reply_is_user_prompt(msg):
                prompt = msg
                break
        if prompt is not None:
            try:
                return _detection_classify([prompt])
            except Exception:
                return "general"
        if body.get("tools") or body.get("functions"):
            return "tool_use"
        try:
            return _detection_classify(messages)
        except Exception:
            return "general"
    if body.get("tools") or body.get("functions"):
        return "tool_use"
    response_format = body.get("response_format")
    if isinstance(response_format, dict) and response_format.get("type") in (
        "json_object",
        "json_schema",
    ):
        return "json_generation"
    return "general"


def _recommendation_model(rec: Any) -> Optional[str]:
    if rec is None:
        return None
    if isinstance(rec, str):
        return rec
    for attr in ("model_id", "model", "recommended_model"):
        value = getattr(rec, attr, None)
        if value:
            return value
    if isinstance(rec, dict):
        return rec.get("model_id") or rec.get("model")
    return None


def _fallback_model(config: LoomConfig, policy: SourcePolicy) -> Optional[str]:
    """Pick a model directly from config when routing is unavailable."""
    allowed = set(policy.allowed_providers or [])
    for provider in config.providers:
        if allowed and provider.name not in allowed:
            continue
        for model in provider.models:
            if policy.requires_tools and not model.supports_tools:
                continue
            return model.model_id
    # Last resort: anything at all.
    for provider in config.providers:
        if provider.models:
            return provider.models[0].model_id
    return None



def _extract_prompt_text(messages: list) -> str:
    """Flatten a messages list into the plain text a detector can score."""
    return "\n".join(
        part.get("text", "")
        for m in messages
        if isinstance(m, dict)
        for part in (
            m["content"] if isinstance(m.get("content"), list)
            else [{"text": m.get("content") or ""}]
        )
        if isinstance(part, dict)
    ).strip()


_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)


def _latest_user_text(messages: list) -> str:
    """The most recent user ask, for laya: one short item, not the whole thread.

    Skips user turns that only carry tool results, and strips injected
    ``<system-reminder>`` blocks (Claude Code adds them to user turns).
    """
    for m in reversed(messages):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        content = m.get("content")
        parts = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
        text = "\n".join(
            p.get("text", "") for p in parts
            if isinstance(p, dict) and p.get("type", "text") == "text"
        )
        text = _SYSTEM_REMINDER_RE.sub("", text).strip()
        if text:
            return text
    return ""


def _shadow_observe(gw: Any, request_id: str, source: str, messages: list) -> None:
    """Passively compare the rule detector against laya on real traffic.

    Neither result influences routing: ``/v1/chat/completions`` selects its
    model through :func:`_select_model` (task-type based), which this does not
    touch. This exists purely to accumulate comparison data on the prompts
    users actually send, since ``/v1/detect`` is a diagnostic endpoint that
    production traffic never reaches.

    Always silent. Any failure here must leave the request untouched.
    """
    if gw.laya_shadow is None:
        return
    allowed = getattr(gw.laya_shadow, "sources", None)
    if allowed is not None and source not in allowed:
        return
    try:
        prompt = _latest_user_text(messages)
        if not prompt:
            return

        rule_tier = None
        rule_confidence = None
        if gw.detection is not None:
            result = _jsonable(_run_detect(gw.detection, source, prompt))
            rule_tier = result.get("recommended_tier")
            rule_confidence = result.get("confidence")

        gw.laya_shadow.shadow(
            request_id,
            source,
            prompt,
            rule_tier=rule_tier,
            rule_confidence=rule_confidence,
        )
    except Exception:
        pass


def _detect_tier_floor(state: Any, source: str, messages: list) -> Optional[str]:
    """Return a detected tier to use as a routing floor, or None.

    Gated behind ``routing.detection_routing_enabled`` (off by default) plus
    a confidence threshold: a confident tier bump is worth the extra spend,
    a shaky one is not. Any failure here degrades to "no floor" — detection
    must never be able to break routing.
    """
    try:
        cfg = state.config.routing
        if not getattr(cfg, "detection_routing_enabled", False):
            return None
        if state.detection is None:
            return None
        prompt = _extract_prompt_text(messages)
        if not prompt:
            return None
        result = _jsonable(_run_detect(state.detection, source, prompt))
        tier = result.get("recommended_tier")
        confidence = result.get("confidence") or 0.0
        if not tier or confidence < cfg.detection_routing_min_confidence:
            return None
        return tier
    except Exception:
        return None


def _select_model(
    state: GatewayState,
    requested_model: Optional[str],
    source: str,
    body: dict,
    messages: list[dict],
) -> tuple[str, str, str]:
    """Resolve the model to use. Returns (model, task_type, routing_reason)."""
    policy = state.config.get_source_policy(source)
    task_type = _classify_task_type(body, messages)

    explicit = requested_model not in (None, "", "auto", "loom-auto")
    if explicit and not policy.per_turn_routing:
        return requested_model, task_type, "client_specified"  # type: ignore[return-value]

    if policy.pinned_model:
        return policy.pinned_model, task_type, "source_pinned"

    # A caller-supplied preferred model (e.g. a Pulse task's `model-preference:`
    # label, forwarded by the executor) is an *input* to routing, not a bypass:
    # unlike `requested_model` above, it never short-circuits — it only ever wins
    # by satisfying the same tier/provider/tool-support policy every other
    # candidate must satisfy. See `RoutingEngine.recommend`'s `preferred_model`
    # handling for the honor/override logic.
    preferred_model = _clean_preferred_model(body)
    preferred_required = bool(preferred_model) and _pin_is_required(body)

    if state.routing is not None:
        tier_floor = _detect_tier_floor(state, source, messages)
        rec = _try_recommend(
            state.routing, task_type, source, policy, tier_floor, preferred_model,
            preferred_required,
        )
        model = _recommendation_model(rec)
        if model:
            reason = getattr(rec, "routing_reason", "") or "routed"
            if tier_floor and TIER_ORDER.get(tier_floor, 0) > TIER_ORDER.get(
                policy.minimum_tier, 0
            ):
                reason = f"{reason}|detected_tier_floor:{tier_floor}"
            return model, task_type, reason

    fallback = _fallback_model(state.config, policy)
    if fallback:
        return fallback, task_type, "config_fallback"
    # Nothing configured — surface a clear error upstream.
    raise ProviderError(
        "no model available: routing produced no result and no providers are configured",
        status_code=503,
    )


def _pin_is_required(body: dict) -> bool:
    """True when the caller marked its preferred model a required pin
    (`model_pin: "required"` in the body; Nexus forwards its registry
    `model_pin` flag). Anything else, including absent, means optional."""
    val = body.get("model_pin")
    return isinstance(val, str) and val.strip().lower() == "required"


def _clean_preferred_model(body: dict) -> Optional[str]:
    """Extract an optional `preferred_model` from the request body.

    Distinct from `model`/`requested_model`: this is never a bypass, only a
    soft input to routing (see `_select_model`). Blank/whitespace-only values
    and the same "no preference" sentinels `model` accepts are treated as
    "no preference".
    """
    val = body.get("preferred_model")
    if not isinstance(val, str):
        return None
    val = val.strip()
    if val in ("", "auto", "loom-auto"):
        return None
    return val


def _try_recommend(
    engine: Any,
    task_type: str,
    source: str,
    policy: SourcePolicy,
    min_tier_floor: Optional[str] = None,
    preferred_model: Optional[str] = None,
    preferred_required: bool = False,
) -> Any:
    """Call RoutingEngine.recommend, tolerating minor signature drift."""
    try:
        return engine.recommend(
            task_type=task_type,
            source=source,
            requires_tools=policy.requires_tools,
            min_tier_floor=min_tier_floor,
            preferred_model=preferred_model,
            preferred_required=preferred_required,
        )
    except TypeError:
        pass
    except Exception:
        return None
    try:
        return engine.recommend(
            task_type=task_type,
            source=source,
            requires_tools=policy.requires_tools,
            min_tier_floor=min_tier_floor,
            preferred_model=preferred_model,
        )
    except TypeError:
        try:
            return engine.recommend(
                task_type=task_type,
                source=source,
                requires_tools=policy.requires_tools,
                min_tier_floor=min_tier_floor,
            )
        except TypeError:
            try:
                return engine.recommend(
                    task_type=task_type,
                    source=source,
                    requires_tools=policy.requires_tools,
                )
            except TypeError:
                try:
                    return engine.recommend(task_type=task_type, source=source)
                except Exception:
                    return None
            except Exception:
                return None
    except Exception:
        return None


# --------------------------------------------------------------------------- #
#  Request plumbing
# --------------------------------------------------------------------------- #
def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return auth.strip()


def _gateway_key(request: Request) -> str:
    """Extract gateway key: x-loom-gateway-key, x-api-key, or Authorization Bearer."""
    gk = request.headers.get("x-loom-gateway-key", "").strip()
    if gk:
        return gk
    xapi = request.headers.get("x-api-key", "").strip()
    if xapi:
        return xapi
    return _bearer(request)


def _provider_api_key(request: Request) -> str:
    """Extract the upstream provider API key, skipping the gateway key header.

    If x-loom-gateway-key carried the gateway credential, both x-api-key and
    Authorization are available for the provider.  If x-api-key carried it,
    fall back to Authorization.  If Authorization carried it, fall back to
    x-api-key.  This prevents the gateway key from being forwarded upstream.
    """
    gk_header = request.headers.get("x-loom-gateway-key", "").strip()
    xapi = request.headers.get("x-api-key", "").strip()
    bearer = _bearer(request)

    if gk_header:
        return xapi or bearer
    if xapi:
        return bearer
    return ""


def _source(request: Request) -> str:
    return request.headers.get("x-loom-source", "default")


def _resolve_request_tier(gw: GatewayState, request: Request, source: str) -> str:
    """Resolve the compression tier for this request.

    Priority (matches loom.compression.tiers.resolve_tier): per-request
    x-loom-compression header > per-source policy > config default_tier >
    LOOM_COMPRESSION_TIER env > medium.
    """
    if resolve_tier is None:
        return "medium"
    try:
        return resolve_tier(
            source=source,
            request_override=request.headers.get("x-loom-compression"),
            config=gw.config,
        )
    except Exception:
        return "medium"


def _extract_response_text(result: dict) -> Optional[str]:
    """Extract the assistant's text content from any response format."""
    for choice in result.get("choices", []):
        msg = choice.get("message", {})
        if msg.get("content"):
            return msg["content"]
    for block in result.get("content", []):
        if isinstance(block, dict) and block.get("type") == "text":
            return block.get("text", "")
    return None


def _scan_response(gw: GatewayState, result: dict, provider: str, model: str, source: str) -> dict:
    """Scan LLM response text for sensitive data. Never raises."""
    if gw.scanner is None or not gw.scanner.enabled:
        return result
    try:
        choices = result.get("choices", [])
        modified = False
        for choice in choices:
            msg = choice.get("message", {})
            text = msg.get("content", "")
            if text:
                scanned, matches = gw.scanner.apply(
                    text, source=source, provider=provider, model=model,
                )
                if matches:
                    msg["content"] = scanned
                    modified = True
        if not modified:
            # Anthropic format: result.content[].text
            content = result.get("content", [])
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text", "")
                        if text:
                            scanned, matches = gw.scanner.apply(
                                text, source=source, provider=provider, model=model,
                            )
                            if matches:
                                block["text"] = scanned
    except Exception:
        pass
    return result


def _error_response(exc: Exception, request_id: str, status: int = 500) -> JSONResponse:
    if isinstance(exc, ProviderError):
        payload = dict(exc.payload)
        payload.setdefault("error", {})
        if isinstance(payload.get("error"), dict):
            payload["error"].setdefault("request_id", request_id)
        return JSONResponse(
            payload, status_code=exc.status_code, headers=getattr(exc, "headers", None) or None
        )
    get_logger("loom.gateway").exception("Unhandled error (request_id=%s)", request_id)
    return JSONResponse(
        {
            "error": {
                "message": "internal server error",
                "type": "gateway_error",
                "request_id": request_id,
            }
        },
        status_code=status,
    )


async def _scan_ollama_stream(
    upstream: AsyncIterator[bytes],
    gw: GatewayState,
    request_id: str,
    source: str,
    provider: str,
    model: str,
    text_key: str,
    *,
    path: str = "/api/generate",
    t0: float = 0.0,
    model_cfg: Any = None,
) -> AsyncIterator[bytes]:
    """Buffer an Ollama NDJSON stream, scan assembled text, re-emit."""
    chunks: list[dict] = []
    raw_lines: list[bytes] = []
    async for line_bytes in upstream:
        raw_lines.append(line_bytes)
        try:
            chunk = json.loads(line_bytes)
            chunks.append(chunk)
        except (json.JSONDecodeError, ValueError):
            pass

    if text_key == "response":
        full_text = "".join(c.get("response", "") for c in chunks)
    else:
        full_text = "".join(
            c.get("message", {}).get("content", "") for c in chunks if isinstance(c.get("message"), dict)
        )

    if gw.scanner and full_text:
        scanned, _ = gw.scanner.apply(
            full_text, session_id=request_id,
            source=source, provider=provider, model=model,
        )
    else:
        scanned = full_text

    if scanned != full_text and chunks:
        first = chunks[0].copy()
        if text_key == "response":
            first["response"] = scanned
        else:
            first.setdefault("message", {})["content"] = scanned
        first["done"] = False
        yield (json.dumps(first) + "\n").encode("utf-8")
        final = chunks[-1].copy()
        if text_key == "response":
            final["response"] = ""
        else:
            final.setdefault("message", {})["content"] = ""
        final["done"] = True
        yield (json.dumps(final) + "\n").encode("utf-8")
    else:
        for line_bytes in raw_lines:
            yield line_bytes

    if t0:
        _record_request(
            gw, request_id=request_id, method="POST", path=path,
            source=source, provider=provider,
            model=model_cfg.model_id if model_cfg else model,
            requested_model=model, task_type="general",
            routing_reason="direct", status_code=200,
            latency_ms=round((time.monotonic() - t0) * 1000, 2),
        )


async def _passthrough_ollama_stream(
    upstream: AsyncIterator[bytes],
    gw: GatewayState,
    request_id: str,
    source: str,
    provider: str,
    model: str,
    *,
    path: str = "/api/generate",
    t0: float = 0.0,
    model_cfg: Any = None,
) -> AsyncIterator[bytes]:
    """Forward an Ollama NDJSON stream and record the request afterwards."""
    async for line_bytes in upstream:
        yield line_bytes

    if t0:
        _record_request(
            gw, request_id=request_id, method="POST", path=path,
            source=source, provider=provider,
            model=model_cfg.model_id if model_cfg else model,
            requested_model=model, task_type="general",
            routing_reason="direct", status_code=200,
            latency_ms=round((time.monotonic() - t0) * 1000, 2),
        )


def _extract_stream_usage(lines: list[str]) -> tuple[dict | None, list[str]]:
    """Parse SSE data lines and return (usage_dict, text_parts)."""
    usage: dict = {}
    text_parts: list[str] = []
    for line in lines:
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue

        # --- text extraction ---
        # OpenAI format
        for choice in event.get("choices", []):
            delta = choice.get("delta", {})
            if "content" in delta and delta["content"]:
                text_parts.append(delta["content"])
        # Anthropic format
        delta = event.get("delta", {})
        if delta.get("type") == "text_delta" and delta.get("text"):
            text_parts.append(delta["text"])

        # --- usage extraction ---
        etype = event.get("type", "")
        if etype == "message_start":
            msg_usage = (event.get("message") or {}).get("usage", {})
            if msg_usage.get("input_tokens"):
                usage["input_tokens"] = msg_usage["input_tokens"]
            for k in ("cache_creation_input_tokens", "cache_read_input_tokens"):
                if msg_usage.get(k):
                    usage[k] = msg_usage[k]
            if isinstance(msg_usage.get("cache_creation"), dict):
                usage["cache_creation"] = msg_usage["cache_creation"]
        elif etype == "message_delta":
            evt_usage = event.get("usage", {})
            if evt_usage.get("output_tokens"):
                usage["output_tokens"] = evt_usage["output_tokens"]
        # OpenAI puts usage in the final chunk
        if "usage" in event and isinstance(event["usage"], dict):
            oai = event["usage"]
            if oai.get("prompt_tokens"):
                usage.setdefault("input_tokens", oai["prompt_tokens"])
            if oai.get("completion_tokens"):
                usage.setdefault("output_tokens", oai["completion_tokens"])

    return (usage if usage else None), text_parts


_STREAM_IDLE_TIMEOUT_SECONDS = 180.0
_COMPRESSION_TIMEOUT_SECONDS = 60.0
_UPSTREAM_TIMEOUT_SECONDS = 300.0


async def _iter_with_idle_timeout(
    aiter: AsyncIterator[bytes], timeout: float, request_id: str
) -> AsyncIterator[bytes]:
    """Wrap an async byte iterator so a stalled upstream raises instead of hanging.

    httpx's own read timeout only fires when a single read waits past its
    threshold; an upstream that keeps trickling bytes (e.g. SSE keepalive
    pings) without making real progress never trips it, so this adds an
    explicit per-chunk idle ceiling.
    """
    log = get_logger("loom.gateway")
    it = aiter.__aiter__()
    while True:
        try:
            chunk = await asyncio.wait_for(it.__anext__(), timeout=timeout)
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:
            log.error(
                "stream idle timeout: no chunk from upstream in %.0fs (request_id=%s)",
                timeout, request_id,
            )
            raise ProviderError(
                f"upstream stream idle for {timeout:.0f}s — aborting",
                status_code=504,
            ) from None
        yield chunk


async def _wrapped_stream(
    state: GatewayState,
    upstream: AsyncIterator[bytes],
    meta: dict,
    t0: float,
    backend: Any = None,
    messages: list | None = None,
    model_cfg: Any = None,
    skip_reasons: dict | None = None,
) -> AsyncIterator[bytes]:
    """Forward upstream bytes, scanning for sensitive data when buffering is enabled.

    If the scanner has buffer-mode rules, accumulates the full stream, scans the
    assembled text, rebuilds the SSE events with scanned content, and re-yields.
    Otherwise passes through directly with zero overhead.
    """
    status = 200
    request_id = meta.get("request_id", "?")
    upstream = _iter_with_idle_timeout(upstream, _STREAM_IDLE_TIMEOUT_SECONDS, request_id)
    scan_enabled = (
        state.scanner is not None
        and state.scanner.enabled
        and state.scanner.has_buffer_rules()
    )
    collected_lines: list[str] | None = None

    if scan_enabled:
        chunks: list[bytes] = []
        try:
            async for chunk in upstream:
                chunks.append(chunk)
        except ProviderError as exc:
            status = exc.status_code
            chunks.append(b"data: " + json.dumps(exc.payload).encode("utf-8") + b"\n\n")
        except Exception as exc:
            status = 502
            get_logger("loom.gateway").error(
                "unhandled exception mid-stream (scan mode): exc_type=%s exc=%s "
                "(request_id=%s)",
                type(exc).__name__, exc, request_id,
            )
            payload = {"error": {"message": str(exc), "type": "provider_error"}}
            chunks.append(b"data: " + json.dumps(payload).encode("utf-8") + b"\n\n")

        full_body = b"".join(chunks)
        was_gzip = full_body[:2] == b"\x1f\x8b"
        parse_body = full_body
        if was_gzip:
            try:
                parse_body = gzip.decompress(full_body)
            except Exception:
                pass
        source = meta.get("source", "unknown")
        provider = meta.get("provider", "unknown")
        model = meta.get("model", "")

        try:
            lines = parse_body.decode("utf-8", errors="replace").split("\n")
            collected_lines = lines

            _, text_parts = _extract_stream_usage(lines)

            if text_parts:
                full_text = "".join(text_parts)
                scanned_text, matches = state.scanner.apply(
                    full_text, source=source, provider=provider, model=model,
                )
                if matches:
                    rebuilt_lines = []
                    emitted = False
                    for line in lines:
                        if not line.startswith("data: "):
                            rebuilt_lines.append(line)
                            continue
                        payload = line[6:].strip()
                        if not payload or payload == "[DONE]":
                            rebuilt_lines.append(line)
                            continue
                        try:
                            event = json.loads(payload)
                            changed = False
                            for choice in event.get("choices", []):
                                delta = choice.get("delta", {})
                                if "content" in delta and delta["content"]:
                                    delta["content"] = scanned_text if not emitted else ""
                                    emitted = True
                                    changed = True
                            delta = event.get("delta", {})
                            if delta.get("type") == "text_delta" and delta.get("text"):
                                delta["text"] = scanned_text if not emitted else ""
                                emitted = True
                                changed = True
                            if changed:
                                rebuilt_lines.append(f"data: {json.dumps(event)}")
                            else:
                                rebuilt_lines.append(line)
                        except json.JSONDecodeError:
                            rebuilt_lines.append(line)
                    full_body = "\n".join(rebuilt_lines).encode("utf-8")
                    if was_gzip:
                        full_body = gzip.compress(full_body)
        except Exception:
            pass  # scanning failure = pass through original

        yield full_body
    else:
        # Passthrough mode — buffer a copy for post-stream usage extraction
        raw_chunks: list[bytes] = []
        try:
            async for chunk in upstream:
                raw_chunks.append(chunk)
                yield chunk
        except ProviderError as exc:
            status = exc.status_code
            body = json.dumps(exc.payload).encode("utf-8")
            yield b"data: " + body + b"\n\n"
        except Exception as exc:
            # Anything unanticipated (not a ProviderError the backend already
            # classified) still degrades to a well-formed SSE error event
            # instead of a bare connection close with zero bytes sent — the
            # latter surfaces to clients as "stream ended before any complete
            # data was received" with no diagnosable detail on either side.
            status = 502
            get_logger("loom.gateway").error(
                "unhandled exception mid-stream: exc_type=%s exc=%s (request_id=%s)",
                type(exc).__name__, exc, request_id,
            )
            payload = {"error": {"message": str(exc), "type": "provider_error"}}
            yield b"data: " + json.dumps(payload).encode("utf-8") + b"\n\n"
        raw_body = b"".join(raw_chunks)
        if raw_body[:2] == b"\x1f\x8b":
            try:
                raw_body = gzip.decompress(raw_body)
            except Exception:
                pass
        collected_lines = raw_body.decode("utf-8", errors="replace").split("\n")

    # Extract usage and text from collected SSE events
    stream_usage = None
    response_text = None
    cost = 0.0
    if collected_lines:
        try:
            stream_usage, text_parts = _extract_stream_usage(collected_lines)
            if text_parts:
                response_text = "".join(text_parts)
            if stream_usage and model_cfg:
                cost = _model_cost(model_cfg, stream_usage)
        except Exception:
            pass

    rl = getattr(backend, "_last_ratelimit", None) if backend else None
    try:
        stream_stop_reason = _stream_stop_reason(collected_lines) if collected_lines else None
    except Exception:
        stream_stop_reason = None
    stream_reply = _summarize_sse(collected_lines) if collected_lines else None
    _record_request(
        state,
        stop_reason=stream_stop_reason,
        reply=stream_reply,
        status_code=status,
        latency_ms=round((time.monotonic() - t0) * 1000, 2),
        usage=stream_usage,
        cost=cost,
        ratelimit=rl,
        messages=messages,
        response_text=response_text,
        skip_reasons=skip_reasons,
        **meta,
    )


# --------------------------------------------------------------------------- #
#  Lifespan
# --------------------------------------------------------------------------- #
def _log_storage_ready(state: "GatewayState") -> None:
    """Log the storage target and auth posture after a successful connect."""
    log = get_logger("loom.gateway")
    # Split-brain guard: the live deployment once silently wrote metrics
    # to the wrong Postgres database for a month because the resolved
    # DSN was never surfaced anywhere. Log host+db (never credentials).
    if state.config.storage.backend == "postgres":
        host, db = _dsn_host_db(state.config.storage.postgres_dsn)
        log.info("storage backend: postgres host=%s db=%s", host, db)
    else:
        log.info("storage backend: sqlite path=%s", state.config.storage.database_path)

    # Auth posture at a glance. Without keys the whole API is open — that's
    # intended for first-run setup, but it must never be a silent state.
    try:
        auth_on = gateway_keys_exist(state)
    except Exception:
        auth_on = True  # can't tell; check_request_auth fails closed on errors
    if not auth_on:
        log.critical(
            "AUTH DISABLED: no gateway keys exist — every API endpoint is "
            "unauthenticated. Create a key (POST /api/config/gateway-keys or "
            "the dashboard Settings page) to enable authentication."
        )


def _attach_storage(state: "GatewayState", factory=None) -> bool:
    """Create and connect the storage backend. Returns True on success.

    On failure the gateway is marked ``storage_unavailable`` so auth fails
    closed — a storage outage must never look like "no keys provisioned".
    """
    factory = factory or create_storage
    try:
        storage = factory(state.config)
        storage.connect()
    except Exception as exc:
        first = not state.storage_unavailable
        state.storage = None
        state.storage_unavailable = True
        state.storage_error = type(exc).__name__
        if first:
            get_logger("loom.gateway").critical(
                "STORAGE UNAVAILABLE (%s): protected API endpoints return 503 "
                "until the storage backend reconnects; retrying in background.",
                type(exc).__name__,
            )
        return False
    state.storage = storage
    state.storage_unavailable = False
    state.storage_error = None
    state._gateway_keys_exist = None
    _load_classification_rules(storage)
    _load_systemone_upstreams(state, storage)
    _log_storage_ready(state)
    return True


def _load_classification_rules(storage) -> None:
    """Seed the DB rules from the shipped YAML on first run, then activate the latest revision."""
    try:
        from loom.observability import tool_actions

        latest = storage.get_classification_rules()
        if latest is None:
            latest = storage.put_classification_rules(tool_actions.load_rules(), "seed")
        tool_actions.set_active_rules(latest["rules"])
    except Exception as exc:  # classification must never block startup
        get_logger("loom.gateway").warning("classification rules not loaded: %s", type(exc).__name__)


def _load_systemone_upstreams(state: "GatewayState", storage) -> None:
    """Seed the DB upstreams from config on first run, then use the latest revision."""
    try:
        latest = storage.get_systemone_upstreams()
        if latest is None:
            latest = storage.put_systemone_upstreams(
                [u.model_dump() for u in state.config.systemone.upstreams], "seed"
            )
        state.config.systemone = SystemOneConfig(upstreams=latest["upstreams"])
    except Exception as exc:  # must never block startup
        get_logger("loom.gateway").warning("System One upstreams not loaded: %s", type(exc).__name__)


def mark_storage_failed(state: "GatewayState", exc: BaseException, factory=None) -> None:
    """Flip to degraded after a runtime storage error and start one reconnect.

    Safe to call repeatedly: only one reconnect task runs at a time.
    """
    if not state.storage_unavailable:
        get_logger("loom.gateway").critical(
            "STORAGE UNAVAILABLE (%s): protected API endpoints return 503 "
            "until the storage backend reconnects; retrying in background.",
            type(exc).__name__,
        )
        old = state.storage
        state.storage = None
        state.storage_unavailable = True
        state.storage_error = type(exc).__name__
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
    task = state.storage_reconnect_task
    if task is None or task.done():
        try:
            state.storage_reconnect_task = asyncio.get_running_loop().create_task(
                _storage_reconnect(state, factory)
            )
        except RuntimeError:
            pass  # no running loop (sync/test use); lifespan owns reconnects


async def _storage_reconnect(
    state: "GatewayState",
    factory=None,
    initial_delay: float = 2.0,
    max_delay: float = 30.0,
    sleep=asyncio.sleep,
) -> None:
    """Retry the storage connection with capped exponential backoff."""
    delay = initial_delay
    attempt = 0
    while state.storage_unavailable:
        await sleep(delay)
        attempt += 1
        if await asyncio.to_thread(_attach_storage, state, factory):
            get_logger("loom.gateway").warning(
                "storage reconnected after %d retr%s; auth enforcement restored",
                attempt, "y" if attempt == 1 else "ies",
            )
            return
        delay = min(delay * 2, max_delay)


@asynccontextmanager
async def lifespan(app: FastAPI):
    state: GatewayState = app.state.gateway
    state.config = LoomConfig.load()
    state.index_models()

    for provider in state.config.providers:
        backend = state.build_backend(provider.name, provider.api_base)
        if hasattr(backend, "set_config_models") and provider.models:
            backend.set_config_models([m.model_id for m in provider.models])
        limit = state.endpoint_limiter.register(
            provider.name, provider.api_base, provider.max_concurrency, provider.queue_timeout_seconds,
            provider.max_requests_per_minute,
        )
        state.backends[provider.name] = LimitedBackend(backend, limit) if limit else backend

    if SensitiveDataScanner is not None:
        try:
            state.scanner = SensitiveDataScanner(state.config)
        except Exception:
            try:
                state.scanner = SensitiveDataScanner()  # type: ignore[call-arg]
            except Exception:
                state.scanner = None

    # Configure scanner Postgres modules when DSN is available
    pg_dsn = state.config.storage.postgres_dsn
    if pg_dsn:
        try:
            from loom.scanner import crypto, pseudonymizer

            crypto.configure(pg_dsn)
            pseudonymizer.configure(pg_dsn)
        except ImportError:
            pass

    if not _attach_storage(state):
        # Fail closed: protected endpoints answer 503 while storage is down
        # (see auth.check_request_auth). Keep retrying in the background so a
        # gateway that started before its database recovers on its own.
        state.storage_reconnect_task = asyncio.create_task(_storage_reconnect(state))

    if ThrottleGovernor is not None:
        try:
            state.governor = ThrottleGovernor()
        except Exception:
            state.governor = None

    if AuditLogger is not None:
        try:
            state.audit = AuditLogger(
                audit_path=state.config.observability.audit_log_path,
                metrics_path=state.config.observability.metrics_log_path,
                content_path=state.config.observability.content_log_path,
                scanner=state.scanner,
                max_bytes=state.config.observability.log_max_bytes,
                backup_count=state.config.observability.log_backup_count,
                content_max_bytes=state.config.observability.content_log_max_bytes,
                content_backup_count=state.config.observability.content_log_backup_count,
            )
        except Exception:
            state.audit = None

    if _build_ratelimit_sink is not None:
        try:
            state.ratelimit_sink = _build_ratelimit_sink(
                getattr(state.config.observability, "ratelimit_sink", None)
            )
        except Exception:
            state.ratelimit_sink = None

    if RoutingEngine is not None:
        try:
            state.routing = RoutingEngine(state.config)
        except Exception:
            try:
                state.routing = RoutingEngine()  # type: ignore[call-arg]
            except Exception:
                state.routing = None

    if DetectionEngine is not None:
        try:
            state.detection = DetectionEngine(state.config)
        except Exception:
            try:
                state.detection = DetectionEngine()  # type: ignore[call-arg]
            except Exception:
                state.detection = None

    # Shadow-mode laya sidecar client: off by default. When enabled, it
    # calls the standalone laya sidecar service (services/laya-sidecar/)
    # alongside DetectionEngine on /v1/detect purely for comparison
    # logging (see loom.detection.laya_shadow) and never affects the tier
    # returned to callers. The HTTP call happens on a background thread,
    # so it can never add request latency; laya itself is never imported
    # or loaded in this process.
    if LayaShadowClient is not None and state.config.laya_shadow.enabled:
        try:
            state.laya_shadow = LayaShadowClient(
                url=state.config.laya_shadow.url,
                checkpoint=state.config.laya_shadow.checkpoint,
                timeout_seconds=state.config.laya_shadow.timeout_seconds,
                allow_private_url=state.config.laya_shadow.allow_private_url,
                sample_rate=state.config.laya_shadow.sample_rate,
                max_prompt_chars=state.config.laya_shadow.max_prompt_chars,
                cache_size=state.config.laya_shadow.cache_size,
                log_path=state.config.laya_shadow.log_path,
                sources=state.config.laya_shadow.sources,
            )
        except Exception:
            state.laya_shadow = None

    if ContentProcessor is not None:
        try:
            state.compression = ContentProcessor(state.config)
        except Exception:
            try:
                state.compression = ContentProcessor()  # type: ignore[call-arg]
            except Exception:
                state.compression = None

    try:
        from loom.compression.variants import create_variant_store

        state.variants = create_variant_store(state.config.compression)
    except Exception:
        state.variants = None

    if state.variants is not None:
        backend_name = state.config.compression.variant_store
        if backend_name == "age":
            host, db = _dsn_host_db(state.config.compression.age_dsn)
            get_logger("loom.gateway").info(
                "variant store: age host=%s db=%s", host, db,
            )
        elif backend_name == "neo4j":
            host, _ = _dsn_host_db(state.config.compression.neo4j_uri)
            db = getattr(state.config.compression, "neo4j_database", "") or "neo4j"
            get_logger("loom.gateway").info(
                "variant store: neo4j host=%s db=%s", host, db,
            )

    async def _cache_janitor() -> None:
        # Expired compression-cache rows previously accumulated forever —
        # cleanup_expired_cache existed but was never called on either backend.
        while True:
            await asyncio.sleep(3600)
            if state.storage is None:
                continue
            try:
                removed = await asyncio.to_thread(state.storage.cleanup_expired_cache)
                if removed:
                    get_logger("loom.gateway").info(
                        "cache janitor removed %d expired entries", removed
                    )
            except Exception:
                pass

    janitor = asyncio.create_task(_cache_janitor())

    try:
        yield
    finally:
        janitor.cancel()
        reconnect = state.storage_reconnect_task
        if reconnect is not None:
            reconnect.cancel()
            try:
                await reconnect
            except (asyncio.CancelledError, Exception):
                pass
        if state.variants is not None:
            try:
                state.variants.close()
            except Exception:
                pass
        for backend in state.backends.values():
            try:
                await backend.close()
            except Exception:
                pass
        if state.storage is not None:
            close = getattr(state.storage, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        if state.laya_shadow is not None:
            try:
                state.laya_shadow.close()
            except Exception:
                pass
        if state.ratelimit_sink is not None:
            try:
                state.ratelimit_sink.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
#  App factory
# --------------------------------------------------------------------------- #
class _RateLimiter:
    """Simple in-memory per-IP rate limiter. No external dependencies."""

    def __init__(self, max_requests: int = 100, window_seconds: int = 60) -> None:
        self._max = max_requests
        self._window = window_seconds
        self._buckets: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._last_sweep = time.monotonic()

    def is_allowed(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            cutoff = now - self._window
            # Evict buckets for IPs that went quiet, or the dict grows
            # unboundedly with one entry per client address ever seen.
            if now - self._last_sweep > self._window:
                self._buckets = {
                    k: v for k, v in self._buckets.items() if v and v[-1] > cutoff
                }
                self._last_sweep = now
            bucket = self._buckets.setdefault(key, [])
            bucket[:] = [t for t in bucket if t > cutoff]
            if len(bucket) >= self._max:
                return False
            bucket.append(now)
            return True


def create_app() -> FastAPI:
    _bootstrap_config = LoomConfig.load()
    configure_logging(
        level=_bootstrap_config.server.log_level,
        fmt=_bootstrap_config.server.log_format,
        destination=_bootstrap_config.server.log_destination,
        file_path=_bootstrap_config.server.log_file,
    )
    app = FastAPI(title="Loom Gateway", version=__version__, lifespan=lifespan)
    app.state.gateway = GatewayState()

    config = LoomConfig.load()
    cors_origins = config.server.cors_origins
    if cors_origins:
        # Credentials are only ever enabled alongside explicit origins —
        # never combined with a wildcard, which browsers reject anyway.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["X-Loom-Request-Id", "X-Loom-Session-Id"],
        )

    app.add_middleware(RequestTagsMiddleware, get_state=lambda: app.state.gateway)

    rate_limiter = _RateLimiter(
        max_requests=config.server.rate_limit_requests,
        window_seconds=config.server.rate_limit_window_seconds,
    )

    @app.middleware("http")
    async def rate_limit_middleware(request: Request, call_next):
        path = request.url.path
        if is_public_path(path):
            return await call_next(request)

        denial = check_request_auth(
            path,
            _gateway_key(request),
            _bearer(request),
            app.state.gateway,
            config.server.oauth_passthrough,
        )
        if denial == STORAGE_UNAVAILABLE:
            return JSONResponse(
                {"error": {"message": "storage unavailable", "type": "service_unavailable"}},
                status_code=503,
                headers={"Retry-After": "5"},
            )
        if denial is not None:
            get_logger("loom.gateway").warning(
                "gateway auth failed (path=%s, key=%s)", path, denial
            )
            return JSONResponse(
                {"error": {"message": "invalid gateway key", "type": "authentication_error"}},
                status_code=401,
            )

        client_ip = request.client.host if request.client else "unknown"
        if not rate_limiter.is_allowed(client_ip):
            return JSONResponse(
                {"error": {"message": "rate limit exceeded", "type": "rate_limit_error"}},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        gw = state()
        gw.request_count += 1
        response = await call_next(request)
        if response.status_code >= 500:
            gw.error_count += 1
        loom_session_id = getattr(request.state, "loom_session_id", None)
        if loom_session_id and loom_session_id != "unknown":
            response.headers["X-Loom-Session-Id"] = loom_session_id
        return response

    def state() -> GatewayState:
        return app.state.gateway

    # ----------------------------------------------------------- chat (OpenAI)
    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        gw = state()
        request_id = str(uuid.uuid4())
        t0 = time.monotonic()
        try:
            body = await request.json()
        except Exception:
            _audit_error(gw, request_id, "/v1/chat/completions", _source(request), 400)
            return _error_response(
                ProviderError("invalid JSON body", status_code=400), request_id, 400
            )

        messages = body.get("messages") or []
        api_key = _provider_api_key(request) or _bearer(request)
        source = _source(request)
        stream = bool(body.get("stream", False))

        # Shadow-mode observation on real traffic. Fire-and-forget, never
        # affects model selection or the response.
        _shadow_observe(gw, request_id, source, messages)

        try:
            model, task_type, routing_reason = _select_model(
                gw, body.get("model"), source, body, messages
            )
            resolved = gw.resolve_provider(model)
            if resolved is None:
                raise ProviderError(
                    f"unknown model '{model}' and provider could not be inferred",
                    status_code=400,
                )
            provider_name, model_cfg = resolved
            backend = gw.backends.get(provider_name)
            if backend is None:
                raise ProviderError(
                    f"no backend configured for provider '{provider_name}'",
                    status_code=500,
                )

            forward = {**model_cfg.extra_params, **_passthrough_params(body)}

            # Session tracking: multi-signal fingerprint, turn counter.
            signals = _extract_session_signals(
                messages, source,
                headers=dict(request.headers),
                body=body,
            )
            session_id = signals["session_id"]
            request.state.loom_session_id = session_id
            if gw.storage is not None and session_id != "unknown":
                try:
                    gw.storage.touch_session(
                        session_id, source,
                        client_type=signals["client_type"],
                        user_id=signals["user_id"],
                        api_key_suffix=signals["api_key_suffix"],
                        system_hash=signals["system_hash"],
                        session_name=signals["session_name"],
                    )
                except Exception:
                    pass

            # Inline compression: compress older messages before forwarding.
            comp_before = comp_after = 0
            tier_name = None
            comp_stats: dict = {}
            comp_by_type: dict = {}
            if gw.compression is not None and len(messages) > 2:
                tier_name = _resolve_request_tier(gw, request, source)
                # Off the event loop: compression is CPU-bound and, with
                # llm_prose enabled, makes blocking HTTP calls to the local
                # model — inline it would freeze every request incl. /health.
                messages, comp_before, comp_after, comp_by_type, _comp_loop = (
                    await asyncio.to_thread(
                        _compress_messages_inline,
                        gw.compression,
                        messages,
                        gw.storage,
                        compress_tool_results=gw.config.compression.tool_results,
                        variants=gw.variants,
                        tier_name=tier_name,
                        config=gw.config,
                        stats=comp_stats,
                    )
                )
                gw.comp_tokens_before += comp_before
                gw.comp_tokens_after += comp_after
                for k, v in comp_by_type.items():
                    _tally(gw.comp_by_type, k, v["before"], v["after"])
                _fold_skip_stats(gw.comp_skip_stats, comp_stats)

            if getattr(backend, "name", "") == "anthropic":
                forward["on_429"] = _make_429_hook(
                    gw, request_id=request_id, path="/v1/chat/completions",
                    source=source, provider=provider_name, model=model_cfg.model_id,
                    requested_model=body.get("model"), t0=t0,
                    session_id=session_id if session_id != "unknown" else None,
                    client_app=_client_identity(request.headers)[0],
                    client_job=_client_identity(request.headers)[1],
                )

            result = await backend.chat_completion(
                model=model_cfg.model_id,
                messages=messages,
                api_key=api_key,
                stream=stream,
                **forward,
            )

            meta = {
                "request_id": request_id,
                "method": "POST",
                "path": "/v1/chat/completions",
                "source": source,
                "provider": provider_name,
                "model": model_cfg.model_id,
                "requested_model": body.get("model"),
                "task_type": task_type,
                "routing_reason": routing_reason,
                "compressed": comp_after < comp_before,
                "compression_ratio": (
                    round(comp_after / comp_before, 4) if comp_before > 0 else 1.0
                ),
                "tokens_saved": max(comp_before - comp_after, 0),
                "tier": tier_name if comp_before > 0 else None,
                "session_id": session_id if session_id != "unknown" else None,
                "tokens_before": comp_before,
                "tokens_after": comp_after,
                "client_app": _client_identity(request.headers)[0],
                "client_job": _client_identity(request.headers)[1],
                "by_block_type": (
                    json.dumps(comp_by_type, separators=(",", ":")) if comp_by_type else None
                ),
                "system": body.get("system"),
                "request_params": _request_params(body),
            }

            if stream:
                return StreamingResponse(
                    _wrapped_stream(gw, result, meta, t0, backend=backend, messages=messages, model_cfg=model_cfg, skip_reasons=comp_stats),  # type: ignore[arg-type]
                    media_type="text/event-stream",
                    headers={"X-Loom-Request-Id": request_id},
                )

            rl = getattr(backend, "_last_ratelimit", None)
            usage = _extract_usage(result, provider_name)
            normalized = _normalize_response(result, provider_name, model_cfg.model_id)
            resp_text = _extract_response_text(normalized)
            _record_request(
                gw,
                status_code=200,
                latency_ms=round((time.monotonic() - t0) * 1000, 2),
                usage=usage,
                cost=_model_cost(model_cfg, usage),
                messages=messages,
                response_text=resp_text,
                ratelimit=rl,
                skip_reasons=comp_stats,
                **meta,
            )
            normalized = _scan_response(gw, normalized, provider_name, model_cfg.model_id, source)
            return JSONResponse(normalized, headers={"X-Loom-Request-Id": request_id})
        except ProviderError as exc:
            if exc.status_code == 429 and exc.ratelimit:
                try:
                    _record_upstream_429(
                        gw, request_id=request_id, path="/v1/chat/completions",
                        source=source, provider=provider_name, model=model_cfg.model_id,
                        requested_model=body.get("model"), ratelimit=exc.ratelimit,
                        latency_ms=round((time.monotonic() - t0) * 1000, 2),
                        session_id=session_id if session_id != "unknown" else None,
                        client_app=_client_identity(request.headers)[0],
                        client_job=_client_identity(request.headers)[1],
                    )
                except Exception:
                    _audit_error(gw, request_id, "/v1/chat/completions", source, exc.status_code)
            else:
                _audit_error(gw, request_id, "/v1/chat/completions", source, exc.status_code)
            return _error_response(exc, request_id)
        except Exception as exc:  # never crash
            _audit_error(gw, request_id, "/v1/chat/completions", source, 500)
            return _error_response(exc, request_id)

    # ------------------------------------------- endpoint concurrency limits
    @app.get("/v1/endpoint-limits")
    async def endpoint_limits_endpoint():
        """Live per-endpoint concurrency budgets (in flight, waiting, served, rejected)."""
        return {"endpoints": state().endpoint_limiter.snapshot()}

    # ------------------------------------------- models (Anthropic discovery)
    @app.get("/v1/models")
    async def models_endpoint(request: Request):
        gw = state()
        anthropic_provider = None
        for p in gw.config.providers:
            if p.name == "anthropic":
                anthropic_provider = p
                break
        if not anthropic_provider or not anthropic_provider.models:
            return JSONResponse(
                {"data": [], "has_more": False, "first_id": None, "last_id": None}
            )
        data = []
        for m in anthropic_provider.models:
            data.append({
                "id": m.model_id,
                "display_name": m.display_name or m.model_id,
                "type": "model",
                "created_at": "2024-01-01T00:00:00Z",
            })
        return JSONResponse({
            "data": data,
            "has_more": False,
            "first_id": data[0]["id"] if data else None,
            "last_id": data[-1]["id"] if data else None,
        })

    # ------------------------------------------- count_tokens (Anthropic passthrough)
    @app.post("/v1/messages/count_tokens")
    async def count_tokens_endpoint(request: Request):
        gw = state()
        request_id = str(uuid.uuid4())
        backend = gw.backends.get("anthropic")
        counter = getattr(backend, "count_tokens", None)
        if not callable(counter):
            return _error_response(
                ProviderError("no Anthropic backend configured", status_code=500),
                request_id,
                500,
            )
        try:
            body = await request.json()
        except Exception:
            return _error_response(
                ProviderError("invalid JSON body", status_code=400), request_id, 400
            )
        if (
            gw.config.compression
            and gw.config.compression.enabled
            and gw.compression
            and body.get("messages")
        ):
            try:
                body["messages"], _, _, _, _ = await asyncio.to_thread(
                    _compress_messages_inline,
                    gw.processor,
                    body["messages"],
                    gw.storage,
                    compress_tool_results=True,
                    variants=getattr(gw, "variants", None),
                    tier_name="medium",
                    config=gw.config,
                )
            except Exception:
                pass
        try:
            status_code, payload = await counter(body, dict(request.headers))
            return JSONResponse(
                payload,
                status_code=status_code,
                headers={"X-Loom-Request-Id": request_id},
            )
        except ProviderError as exc:
            return _error_response(exc, request_id)

    # -------------------------------------------------------- messages (Anthropic)
    @app.post("/v1/messages")
    async def messages_endpoint(request: Request):
        gw = state()
        request_id = str(uuid.uuid4())
        t0 = time.monotonic()
        try:
            body = await request.json()
        except Exception:
            _audit_error(gw, request_id, "/v1/messages", _source(request), 400)
            return _error_response(
                ProviderError("invalid JSON body", status_code=400), request_id, 400
            )

        messages = body.get("messages") or []
        api_key = _provider_api_key(request) or request.headers.get("x-api-key", "") or _bearer(request)
        source = _source(request)
        stream = bool(body.get("stream", False))
        # Turn/hop position from the client's messages, before compression.
        position = _conversation_position(messages)

        # Shadow-mode observation on real traffic. Fire-and-forget, never
        # affects model selection or the response. See _shadow_observe's
        # docstring: /v1/chat/completions and /v1/messages are the only two
        # routes real traffic uses, so both must call this for shadow mode
        # to see anything but /v1/detect's synthetic prompts.
        _shadow_observe(gw, request_id, source, messages)

        try:
            model, task_type, routing_reason = _select_model(
                gw, body.get("model"), source, body, messages
            )
            # Force Anthropic backend for the messages API; fall back to inference.
            backend = gw.backends.get("anthropic")
            provider_name = "anthropic"
            model_cfg = None
            resolved = gw.resolve_provider(model)
            if resolved is not None:
                provider_name, model_cfg = resolved
                if backend is None:
                    backend = gw.backends.get(provider_name)
            if backend is None:
                raise ProviderError(
                    "no Anthropic backend configured", status_code=500
                )

            actual_model = model_cfg.model_id if model_cfg else model

            # Session tracking: multi-signal fingerprint, turn counter.
            inbound_hdrs = dict(request.headers)
            signals = _extract_session_signals(
                messages, source, headers=inbound_hdrs, body=body,
            )
            session_id = signals["session_id"]
            request.state.loom_session_id = session_id
            if gw.storage is not None and session_id != "unknown":
                try:
                    gw.storage.touch_session(
                        session_id, source,
                        client_type=signals["client_type"],
                        user_id=signals["user_id"],
                        api_key_suffix=signals["api_key_suffix"],
                        system_hash=signals["system_hash"],
                        session_name=signals["session_name"],
                    )
                except Exception:
                    pass

            # Inline compression: compress older messages before forwarding.
            comp_before = comp_after = 0
            tier_name = None
            comp_stats: dict = {}
            comp_by_type: dict = {}
            if gw.compression is not None and len(messages) > 2:
                tier_name = _resolve_request_tier(gw, request, source)
                # Off the event loop: compression is CPU-bound and, with
                # llm_prose enabled, makes blocking HTTP calls to the local
                # model — inline it would freeze every request incl. /health.
                # Bounded with wait_for: under concurrent load this can queue
                # behind other requests' compression work on the shared thread
                # pool indefinitely, which previously showed up as a request
                # that hangs forever with no error (e.g. a large /compact).
                comp_t0 = time.monotonic()
                _log = get_logger("loom.gateway")
                try:
                    messages, comp_before, comp_after, comp_by_type, _comp_loop = (
                        await asyncio.wait_for(
                            asyncio.to_thread(
                                _compress_messages_inline,
                                gw.compression,
                                messages,
                                gw.storage,
                                compress_tool_results=gw.config.compression.tool_results,
                                variants=gw.variants,
                                tier_name=tier_name,
                                config=gw.config,
                                stats=comp_stats,
                            ),
                            timeout=_COMPRESSION_TIMEOUT_SECONDS,
                        )
                    )
                except asyncio.TimeoutError:
                    comp_stats["timeout_abort"] = True
                    _fold_skip_stats(gw.comp_skip_stats, comp_stats)
                    _log.error(
                        "compression phase exceeded %.0fs (request_id=%s, messages=%d)",
                        _COMPRESSION_TIMEOUT_SECONDS, request_id, len(messages),
                    )
                    raise ProviderError(
                        f"compression phase exceeded {_COMPRESSION_TIMEOUT_SECONDS:.0f}s timeout",
                        status_code=504,
                    ) from None
                _log.info(
                    "compression phase completed in %.1fs (request_id=%s)",
                    time.monotonic() - comp_t0, request_id,
                )
                gw.comp_tokens_before += comp_before
                gw.comp_tokens_after += comp_after
                for k, v in comp_by_type.items():
                    _tally(gw.comp_by_type, k, v["before"], v["after"])
                _fold_skip_stats(gw.comp_skip_stats, comp_stats)
            cc_extra: dict = {}
            if getattr(backend, "name", "") == "anthropic":
                cc_extra["on_429"] = _make_429_hook(
                    gw, request_id=request_id, path="/v1/messages",
                    source=source, provider=provider_name, model=actual_model,
                    requested_model=body.get("model"), t0=t0,
                    session_id=session_id if session_id != "unknown" else None,
                    client_app=_client_identity(request.headers)[0],
                    client_job=_client_identity(request.headers)[1],
                )
            try:
                result = await asyncio.wait_for(
                    backend.chat_completion(
                        model=actual_model,
                        messages=messages,
                        api_key=api_key,
                        stream=stream,
                        inbound_headers=inbound_hdrs,
                        query_string=request.url.query or "",
                        raw_body=body,
                        **cc_extra,
                    ),
                    timeout=_UPSTREAM_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                get_logger("loom.gateway").error(
                    "upstream request exceeded %.0fs (request_id=%s)",
                    _UPSTREAM_TIMEOUT_SECONDS, request_id,
                )
                raise ProviderError(
                    f"upstream request exceeded {_UPSTREAM_TIMEOUT_SECONDS:.0f}s timeout",
                    status_code=504,
                ) from None

            meta = {
                "request_id": request_id,
                "method": "POST",
                "path": "/v1/messages",
                "source": source,
                "provider": provider_name,
                "model": actual_model,
                "requested_model": body.get("model"),
                "task_type": task_type,
                "routing_reason": routing_reason,
                "compressed": comp_after < comp_before,
                "compression_ratio": (
                    round(comp_after / comp_before, 4) if comp_before > 0 else 1.0
                ),
                "tokens_saved": max(comp_before - comp_after, 0),
                "tier": tier_name if comp_before > 0 else None,
                "session_id": session_id if session_id != "unknown" else None,
                "tokens_before": comp_before,
                "tokens_after": comp_after,
                "client_app": _client_identity(request.headers)[0],
                "client_job": _client_identity(request.headers)[1],
                "by_block_type": (
                    json.dumps(comp_by_type, separators=(",", ":")) if comp_by_type else None
                ),
                "system": body.get("system"),
                "request_params": _request_params(body),
                "position": position,
            }

            if stream:
                return StreamingResponse(
                    _wrapped_stream(gw, result, meta, t0, backend=backend, messages=messages, model_cfg=model_cfg, skip_reasons=comp_stats),  # type: ignore[arg-type]
                    media_type="text/event-stream",
                    headers={"X-Loom-Request-Id": request_id},
                )

            rl = getattr(backend, "_last_ratelimit", None)
            usage = _extract_usage(result, provider_name)
            resp_text = _extract_response_text(result)
            _record_request(
                gw,
                status_code=200,
                latency_ms=round((time.monotonic() - t0) * 1000, 2),
                usage=usage,
                cost=_model_cost(model_cfg, usage),
                messages=messages,
                response_text=resp_text,
                ratelimit=rl,
                skip_reasons=comp_stats,
                stop_reason=result.get("stop_reason") if isinstance(result, dict) else None,
                reply=_summarize_message(result),
                **meta,
            )
            result = _scan_response(gw, result, provider_name, model, source)
            return JSONResponse(result, headers={"X-Loom-Request-Id": request_id})
        except ProviderError as exc:
            if exc.status_code == 429 and exc.ratelimit:
                try:
                    _record_upstream_429(
                        gw, request_id=request_id, path="/v1/messages",
                        source=source, provider=provider_name, model=actual_model,
                        requested_model=body.get("model"), ratelimit=exc.ratelimit,
                        latency_ms=round((time.monotonic() - t0) * 1000, 2),
                        session_id=session_id if session_id != "unknown" else None,
                        client_app=_client_identity(request.headers)[0],
                        client_job=_client_identity(request.headers)[1],
                    )
                except Exception:
                    _audit_error(gw, request_id, "/v1/messages", source, exc.status_code)
            else:
                _audit_error(gw, request_id, "/v1/messages", source, exc.status_code)
            return _error_response(exc, request_id)
        except Exception as exc:
            _audit_error(gw, request_id, "/v1/messages", source, 500)
            return _error_response(exc, request_id)

    # ------------------------------------------------- System One (passthrough)
    @app.post(systemone.PATH)
    async def systemone_endpoint(request: Request):
        gw = state()
        request_id = str(uuid.uuid4())
        t0 = time.monotonic()
        source = _source(request)
        headers = {"X-Loom-Request-Id": request_id}
        raw = await request.body()
        body = systemone.parse_object(raw)

        def fail(status: int, message: str) -> JSONResponse:
            return _error_response(
                ProviderError(message, status_code=status), request_id, status
            )

        if body is None:
            _audit_error(gw, request_id, systemone.PATH, source, 400)
            return fail(400, "invalid JSON body")
        model = str(body.get("model") or "")
        upstream = systemone.pick_upstream(gw.config.systemone, model)
        if upstream is None:
            _audit_error(gw, request_id, systemone.PATH, source, 400)
            return fail(400, f"no System One upstream configured for model '{model}'")

        # The caller's own provider key; never the Loom gateway key, and never
        # an Anthropic credential to a non-Anthropic upstream.
        key = _provider_api_key(request)
        if not key and not (gw.storage is not None and gateway_keys_exist(gw)):
            key = _bearer(request)
        out_headers = {"content-type": "application/json"}
        if key and not key.startswith("sk-ant-"):
            out_headers["authorization"] = f"Bearer {key}"

        client_app, client_job = _client_identity(request.headers)

        def record(status: int, used_model: str, usage: dict) -> None:
            tokens_in = _extract_tokens(usage)[0]
            override = (
                pricing.lookup_price(used_model, pricing._overrides)
                if used_model in pricing._overrides else None
            )
            _record_request(
                gw,
                request_id=request_id,
                method="POST",
                path=systemone.PATH,
                source=source,
                provider=upstream.name,
                model=used_model,
                requested_model=model,
                task_type="systemone",
                routing_reason=f"systemone:{upstream.name}",
                status_code=status,
                latency_ms=round((time.monotonic() - t0) * 1000, 2),
                usage=usage,
                cost=systemone.input_cost(upstream, tokens_in, override),
                client_app=client_app,
                client_job=client_job,
                tags={**(current_tags.get() or {}),
                      **systemone.question_tags(body.get("questions"))},
            )

        try:
            if gw.systemone_client is None:
                gw.systemone_client = httpx.AsyncClient()
            resp = await gw.systemone_client.post(
                systemone.upstream_url(upstream),
                content=raw,
                headers=out_headers,
                timeout=upstream.timeout_seconds,
            )
        except httpx.TimeoutException:
            record(504, model, {})
            return fail(504, f"System One upstream '{upstream.name}' timed out")
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            get_logger("loom.gateway").warning(
                "systemone upstream %s unreachable: %s (request_id=%s)",
                upstream.name, type(exc).__name__, request_id,
            )
            record(502, model, {})
            return fail(502, f"System One upstream '{upstream.name}' is unreachable")

        data = systemone.parse_object(resp.content)
        if resp.is_success and data is None:
            record(502, model, {})
            return fail(502, f"System One upstream '{upstream.name}' returned an empty or non-JSON body")
        data = data or {}
        usage = data.get("usage")
        record(
            resp.status_code,
            str(data.get("model") or model),
            usage if isinstance(usage, dict) else {},
        )
        for name in systemone.FORWARDED_RESPONSE_HEADERS:
            if name in resp.headers:
                headers[name] = resp.headers[name]
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
            headers=headers,
        )

    # ----------------------------------------------------------- routing decision only
    @app.post("/v1/route")
    async def route_only(request: Request):
        """Return a routing decision without executing a completion.

        Side-effect-free: no provider is called, nothing is billed. Runs the
        exact same `_select_model` used by /v1/chat/completions and
        /v1/messages, so the answer matches what a real request would get —
        including an optional `preferred_model` input (honored only if it
        passes the same eligibility policy every candidate must satisfy; see
        `RoutingEngine.recommend`). Built for callers that need "what would
        this route to" up front, e.g. Nexus's executor.sh asking for a model
        per job run (2026-09-26 routing decision).
        """
        gw = state()
        request_id = str(uuid.uuid4())
        try:
            body = await request.json()
        except Exception:
            _audit_error(gw, request_id, "/v1/route", _source(request), 400)
            return _error_response(
                ProviderError("invalid JSON body", status_code=400), request_id, 400
            )
        messages = body.get("messages") or []
        source = _source(request)
        try:
            model, task_type, routing_reason = _select_model(
                gw, body.get("model"), source, body, messages
            )
        except ProviderError as exc:
            _audit_error(gw, request_id, "/v1/route", source, exc.status_code)
            return _error_response(exc, request_id, exc.status_code)
        except Exception as exc:
            _audit_error(gw, request_id, "/v1/route", source, 500)
            return _error_response(exc, request_id, 500)
        return JSONResponse(
            {
                "model": model,
                "task_type": task_type,
                "routing_reason": routing_reason,
                "source": source,
            },
            headers={"X-Loom-Request-Id": request_id},
        )

    # ----------------------------------------------------------------- ollama-compat
    @app.post("/api/generate")
    async def ollama_generate(request: Request):
        gw = state()
        request_id = str(uuid.uuid4())
        source = _source(request)
        start = time.monotonic()
        try:
            body = await request.json()
        except Exception:
            _audit_error(gw, request_id, "/api/generate", source, 400)
            return _error_response(ValueError("invalid JSON"), request_id, 400)

        model_name = body.get("model", "")
        prompt = body.get("prompt", "")
        stream = body.get("stream", False)

        if not model_name or not prompt:
            _audit_error(gw, request_id, "/api/generate", source, 400)
            return JSONResponse(
                {"error": "model and prompt are required"},
                status_code=400,
                headers={"X-Loom-Request-Id": request_id},
            )

        # Programmatic search — skip LLM if search-shaped
        if get_search_tier is not None and gw.config.routing.programmatic_search_enabled:
            try:
                search = await get_search_tier(gw.config.routing.search_sources).search(prompt)
                if search.tier == "zero-inference" and search.hits:
                    lines = [f"{h.file}:{h.line_number}: {h.line}" for h in search.hits]
                    result_text = f"Found {len(search.hits)} results:\n" + "\n".join(lines)
                    elapsed_ms = (time.monotonic() - start) * 1000
                    _record_request(
                        gw, request_id=request_id, method="POST", path="/api/generate",
                        source=source, provider="programmatic", model="zero-inference",
                        requested_model=model_name, task_type="search",
                        routing_reason=search.reason, status_code=200,
                        latency_ms=elapsed_ms,
                    )
                    from loom.gateway.reroute import _ollama_generate_envelope
                    return JSONResponse(
                        _ollama_generate_envelope(
                            model=model_name, response_text=result_text,
                            total_duration_ns=int(elapsed_ms * 1e6),
                        ),
                        headers={"X-Loom-Request-Id": request_id},
                    )
            except Exception:
                pass

        resolved = gw.resolve_provider(model_name)
        if resolved is None:
            _audit_error(gw, request_id, "/api/generate", source, 400)
            return JSONResponse(
                {"error": f"unknown model: {model_name}"},
                status_code=400,
                headers={"X-Loom-Request-Id": request_id},
            )
        provider_name, model_cfg = resolved
        backend = gw.backends.get(provider_name)
        if backend is None:
            _audit_error(gw, request_id, "/api/generate", source, 400)
            return JSONResponse(
                {"error": f"provider {provider_name} not configured"},
                status_code=400,
                headers={"X-Loom-Request-Id": request_id},
            )

        try:
            if hasattr(backend, "generate"):
                result = await backend.generate(
                    model=model_cfg.model_id, prompt=prompt, stream=stream,
                    **{k: body["options"][k] for k in body.get("options", {}) if k in ("temperature", "top_p", "top_k", "seed", "num_predict")},
                )
            else:
                messages = [{"role": "user", "content": prompt}]
                result = await backend.chat_completion(
                    model=model_cfg.model_id, messages=messages,
                    api_key=_bearer(request), stream=stream,
                )

            if stream:
                stream_kwargs = dict(path="/api/generate", t0=start, model_cfg=model_cfg)
                if gw.scanner and gw.scanner.enabled and gw.scanner.has_buffer_rules():
                    return StreamingResponse(
                        _scan_ollama_stream(result, gw, request_id, source, provider_name, model_name, "response", **stream_kwargs),
                        media_type="application/x-ndjson",
                    )
                return StreamingResponse(
                    _passthrough_ollama_stream(result, gw, request_id, source, provider_name, model_name, **stream_kwargs),
                    media_type="application/x-ndjson",
                )

            # Scan response
            response_text = result.get("response", "")
            if gw.scanner and gw.scanner.enabled and response_text:
                scanned, _ = gw.scanner.apply(
                    response_text, session_id=request_id,
                    source=source, provider=provider_name, model=model_name,
                )
                if scanned != response_text:
                    result["response"] = scanned

            elapsed_ms = (time.monotonic() - start) * 1000
            usage = _extract_usage(result, provider_name)
            _record_request(
                gw, request_id=request_id, method="POST", path="/api/generate",
                source=source, provider=provider_name, model=model_cfg.model_id,
                requested_model=model_name, task_type="general",
                routing_reason="direct", status_code=200,
                latency_ms=elapsed_ms, usage=usage,
                cost=_model_cost(model_cfg, usage),
            )
            return JSONResponse(result, headers={"X-Loom-Request-Id": request_id})
        except ProviderError as exc:
            _audit_error(gw, request_id, "/api/generate", source, exc.status_code)
            return _error_response(exc, request_id)
        except Exception as exc:
            _audit_error(gw, request_id, "/api/generate", source, 500)
            return _error_response(exc, request_id)

    @app.post("/api/chat")
    async def ollama_chat(request: Request):
        gw = state()
        request_id = str(uuid.uuid4())
        source = _source(request)
        start = time.monotonic()
        try:
            body = await request.json()
        except Exception:
            _audit_error(gw, request_id, "/api/chat", source, 400)
            return _error_response(ValueError("invalid JSON"), request_id, 400)

        model_name = body.get("model", "")
        messages = body.get("messages", [])
        stream = body.get("stream", False)

        if not model_name or not messages:
            _audit_error(gw, request_id, "/api/chat", source, 400)
            return JSONResponse(
                {"error": "model and messages are required"},
                status_code=400,
                headers={"X-Loom-Request-Id": request_id},
            )

        resolved = gw.resolve_provider(model_name)
        if resolved is None:
            _audit_error(gw, request_id, "/api/chat", source, 400)
            return JSONResponse(
                {"error": f"unknown model: {model_name}"},
                status_code=400,
                headers={"X-Loom-Request-Id": request_id},
            )
        provider_name, model_cfg = resolved
        backend = gw.backends.get(provider_name)
        if backend is None:
            _audit_error(gw, request_id, "/api/chat", source, 400)
            return JSONResponse(
                {"error": f"provider {provider_name} not configured"},
                status_code=400,
                headers={"X-Loom-Request-Id": request_id},
            )

        try:
            result = await backend.chat_completion(
                model=model_cfg.model_id, messages=messages,
                api_key=_bearer(request), stream=stream,
                **{k: body["options"][k] for k in body.get("options", {}) if k in ("temperature", "top_p", "top_k", "seed", "num_predict", "max_tokens")},
            )

            if stream:
                stream_kwargs = dict(path="/api/chat", t0=start, model_cfg=model_cfg)
                if gw.scanner and gw.scanner.enabled and gw.scanner.has_buffer_rules():
                    return StreamingResponse(
                        _scan_ollama_stream(result, gw, request_id, source, provider_name, model_name, "message.content", **stream_kwargs),
                        media_type="application/x-ndjson",
                    )
                return StreamingResponse(
                    _passthrough_ollama_stream(result, gw, request_id, source, provider_name, model_name, **stream_kwargs),
                    media_type="application/x-ndjson",
                )

            # Scan response
            msg = result.get("message", {})
            response_text = msg.get("content", "") if isinstance(msg, dict) else ""
            if gw.scanner and gw.scanner.enabled and response_text:
                scanned, _ = gw.scanner.apply(
                    response_text, session_id=request_id,
                    source=source, provider=provider_name, model=model_name,
                )
                if scanned != response_text and isinstance(msg, dict):
                    result["message"]["content"] = scanned

            elapsed_ms = (time.monotonic() - start) * 1000
            usage = _extract_usage(result, provider_name)
            _record_request(
                gw, request_id=request_id, method="POST", path="/api/chat",
                source=source, provider=provider_name, model=model_cfg.model_id,
                requested_model=model_name, task_type="general",
                routing_reason="direct", status_code=200,
                latency_ms=elapsed_ms, usage=usage,
                cost=_model_cost(model_cfg, usage), messages=messages,
            )
            return JSONResponse(result, headers={"X-Loom-Request-Id": request_id})
        except ProviderError as exc:
            _audit_error(gw, request_id, "/api/chat", source, exc.status_code)
            return _error_response(exc, request_id)
        except Exception as exc:
            _audit_error(gw, request_id, "/api/chat", source, 500)
            return _error_response(exc, request_id)

    @app.get("/api/tags")
    async def ollama_tags(request: Request):
        gw = state()
        models = []
        for provider in gw.config.providers:
            for model in provider.models:
                models.append({
                    "name": model.display_name or model.model_id,
                    "model": model.model_id,
                    "size": 0,
                    "details": {
                        "provider": provider.name,
                        "tier": model.tier,
                        "supports_tools": model.supports_tools,
                    },
                })
        # Also fetch live Ollama models if available
        ollama_backend = gw.backends.get("ollama")
        if ollama_backend and hasattr(ollama_backend, "list_models_full"):
            try:
                live = await ollama_backend.list_models_full()
                seen = {m["model"] for m in models}
                for m in live.get("models", []):
                    if m.get("name") not in seen and m.get("model") not in seen:
                        models.append(m)
            except Exception:
                pass
        return JSONResponse({"models": models})

    @app.post("/api/show")
    async def ollama_show(request: Request):
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        name = body.get("name", "")
        if not name:
            return JSONResponse({"error": "name is required"}, status_code=400)
        gw = state()
        ollama_backend = gw.backends.get("ollama")
        if ollama_backend and hasattr(ollama_backend, "show_model"):
            try:
                result = await ollama_backend.show_model(name)
                if result:
                    return JSONResponse(result)
            except Exception:
                pass
        resolved = gw.resolve_provider(name)
        if resolved:
            _, model_cfg = resolved
            return JSONResponse({
                "modelfile": "",
                "parameters": "",
                "template": "",
                "details": {
                    "model_id": model_cfg.model_id,
                    "tier": model_cfg.tier,
                    "max_context_tokens": model_cfg.max_context_tokens,
                },
            })
        return JSONResponse({"error": f"model not found: {name}"}, status_code=404)

    # ----------------------------------------------------------------- compress
    @app.post("/v1/compress")
    async def compress(request: Request):
        gw = state()
        request_id = str(uuid.uuid4())
        try:
            body = await request.json()
        except Exception:
            return _error_response(
                ProviderError("invalid JSON body", status_code=400), request_id, 400
            )

        messages = body.get("messages") or []
        mode = body.get("mode", "audit")
        if gw.compression is None:
            return JSONResponse(
                {
                    "messages": messages,
                    "stats": {"enabled": False, "reason": "compression unavailable"},
                    "request_id": request_id,
                }
            )

        n = len(messages)

        # Mirror the head protection _compress_messages_inline applies to live
        # traffic (compression.head_protect_window, default 1) so a preview
        # call reports the same outcome the gateway actually produces for the
        # founding message, instead of showing it evicted to a status stub.
        comp_cfg = getattr(gw.config, "compression", None)
        head_protect = getattr(comp_cfg, "head_protect_window", 1)

        def _compress_all() -> tuple[list[dict], int, int]:
            out_msgs: list[dict] = []
            chars_in = 0
            chars_out = 0
            for idx, msg in enumerate(messages):
                content = msg.get("content", "")
                text = content if isinstance(content, str) else json.dumps(content)
                chars_in += len(text)
                age_ratio = 1 - idx / max(n - 1, 1) if n > 1 else 0.0
                if mode == "audit" or idx < head_protect:
                    new_text = text
                else:
                    new_text, _tier = _run_compress_graduated(gw.compression, text, age_ratio)
                chars_out += len(new_text)
                out = dict(msg)
                out["content"] = new_text
                out_msgs.append(out)
            return out_msgs, chars_in, chars_out

        try:
            # Off the event loop: graduated compression is CPU-bound and may
            # call the prose LLM synchronously.
            compressed, original_chars, compressed_chars = await asyncio.to_thread(
                _compress_all
            )
        except Exception as exc:
            return _error_response(exc, request_id)

        ratio = (compressed_chars / original_chars) if original_chars else 1.0
        return JSONResponse(
            {
                "messages": compressed,
                "stats": {
                    "mode": mode,
                    "original_chars": original_chars,
                    "compressed_chars": compressed_chars,
                    "compression_ratio": round(ratio, 4),
                    "chars_saved": original_chars - compressed_chars,
                },
                "request_id": request_id,
            }
        )

    # ------------------------------------------------------------------- detect
    @app.post("/v1/detect")
    async def detect(request: Request):
        gw = state()
        request_id = str(uuid.uuid4())
        try:
            body = await request.json()
        except Exception:
            return _error_response(
                ProviderError("invalid JSON body", status_code=400), request_id, 400
            )

        source = body.get("source", "default")
        prompt = body.get("prompt", "")
        if gw.detection is None:
            return JSONResponse(
                {
                    "tier": None,
                    "detail": "detection engine unavailable",
                    "request_id": request_id,
                }
            )
        try:
            result = _run_detect(gw.detection, source, prompt)
        except Exception as exc:
            return _error_response(exc, request_id)
        payload = _jsonable(result)

        # Shadow mode: fire-and-forget laya comparison, never on the
        # response path and never able to affect what's returned above.
        if gw.laya_shadow is not None:
            try:
                gw.laya_shadow.shadow(
                    request_id,
                    source,
                    prompt,
                    rule_tier=payload.get("recommended_tier"),
                    rule_confidence=payload.get("confidence"),
                )
            except Exception:
                pass

        return JSONResponse({"request_id": request_id, **payload})

    # ------------------------------------------------------------------- health
    @app.get(
        "/health",
        response_model=HealthResponse,
        tags=["observability"],
        summary="Gateway health check",
    )
    async def health():
        gw = state()
        storage_down = getattr(gw, "storage_unavailable", False)
        try:
            auth_enabled = gw.storage is not None and gateway_keys_exist(gw)
        except Exception:
            auth_enabled = False
            storage_down = gw.storage is not None or storage_down
        return {
            # Still HTTP 200: a degraded gateway keeps serving public paths
            # and reconnects itself, so container healthchecks shouldn't
            # restart-loop it. Monitors should alert on "degraded".
            "status": "degraded" if storage_down else "healthy",
            "version": __version__,
            # While storage is down, protected paths fail closed (503).
            "auth_enabled": True if storage_down else auth_enabled,
            "storage": "unavailable" if storage_down else "ok",
            "uptime_seconds": round(time.time() - gw.started_at, 1),
            "requests": gw.request_count,
            "errors": gw.error_count,
            "providers": [p.name for p in gw.config.providers],
            "routing_table_loaded": gw.routing is not None,
            "detection_enabled": gw.detection is not None,
            "laya_shadow_enabled": gw.laya_shadow is not None,
            "scanner_enabled": gw.scanner is not None and gw.scanner.enabled,
            # Observability contract blocks (docs/observability-api.md).
            # Compression rollup covers this process lifetime (estimated
            # tokens over compression-eligible messages).
            "compression": {
                "enabled": gw.compression is not None,
                "default_tier": gw.config.compression.default_tier,
                "tokens_before": gw.comp_tokens_before,
                "tokens_after": gw.comp_tokens_after,
                "tokens_saved": gw.comp_tokens_before - gw.comp_tokens_after,
                "compression_ratio": (
                    round(1.0 - gw.comp_tokens_after / gw.comp_tokens_before, 3)
                    if gw.comp_tokens_before > 0
                    else 0.0
                ),
                "by_block_type": {
                    k: {
                        "tokens_before": v["before"],
                        "tokens_after": v["after"],
                        "tokens_saved": v["before"] - v["after"],
                    }
                    for k, v in sorted(gw.comp_by_type.items())
                },
                "skip_stats": gw.comp_skip_stats,
            },
            "sessions": _session_stats_block(gw),
        }

    # ------------------------------------------------------- costs (contract)
    def _input_rate_per_1k(gw: GatewayState, model: str) -> float:
        entry = gw.model_index.get(model)
        return entry[1].cost_per_1k_input if entry else 0.0

    @app.get(
        "/api/costs",
        response_model=CostSummaryResponse,
        tags=["observability"],
        summary="Cost summary (window totals + breakdowns by model/source/day)",
    )
    async def api_costs(days: int = 30):
        gw = state()
        empty = {
            "window_days": days,
            "totals": {
                "requests": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "cost_usd": 0.0,
                "tokens_saved": 0,
                "savings_usd": 0.0,
            },
            "by_model": [],
            "by_source": [],
            "by_tier": [],
            "by_day": [],
            "by_hour": [],
        }
        if gw.storage is None:
            return empty
        try:
            summary = _jsonable(gw.storage.get_cost_summary(days))
        except Exception:
            return empty

        total_savings = 0.0
        for bucket in summary["by_model"]:
            rate = _input_rate_per_1k(gw, bucket["model"])
            bucket["savings_usd"] = round(bucket["tokens_saved"] / 1000 * rate, 4)
            total_savings += bucket["savings_usd"]
        for bucket in summary["by_source"] + summary["by_day"]:
            bucket.setdefault("savings_usd", 0.0)
        for bucket in summary["by_hour"]:
            bucket.setdefault("savings_usd", 0.0)
        summary["totals"]["savings_usd"] = round(total_savings, 4)
        return summary

    # ------------------------------------------- compression analytics
    @app.get(
        "/api/metrics/compression",
        response_model=CompressionSummaryResponse,
        tags=["observability"],
        summary="Compression performance: savings totals, ratio distribution, breakdowns",
    )
    async def api_compression_metrics(days: int = 30, hours: int | None = None):
        # ``hours`` lets the dashboard ask for sub-day windows exactly; when
        # set it wins over ``days`` (which is kept for existing callers).
        if hours is not None:
            hours = max(1, min(hours, 8760))
            days = max(1, -(-hours // 24))
        gw = state()
        if gw.storage is None:
            return {"available": False, "window_days": days, "window_hours": hours}
        try:
            summary = _jsonable(gw.storage.get_compression_summary(days=days, hours=hours))
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

        # USD estimation happens here, not in storage: token→dollar rates come
        # from live provider config (model_index), which storage can't see.
        total_usd = 0.0
        for bucket in summary["by_model"]:
            rate = _input_rate_per_1k(gw, bucket["model"])
            bucket["est_savings_usd"] = round(bucket["tokens_saved"] / 1000 * rate, 4)
            total_usd += bucket["est_savings_usd"]
        summary["totals"]["est_savings_usd"] = round(total_usd, 4)
        summary["available"] = True
        return summary

    # ---------------------------------------------------- sessions (contract)
    def _session_stats_block(gw: GatewayState, hours: int | None = None) -> dict:
        if gw.storage is None:
            return {"supported": False, "sessions": 0, "total_turns": 0}
        try:
            stats = gw.storage.get_session_stats(hours=hours)
            return {"supported": True, **stats}
        except Exception:
            return {"supported": False, "sessions": 0, "total_turns": 0}

    @app.get(
        "/api/sessions",
        response_model=SessionListResponse,
        tags=["observability"],
        summary="List recent sessions (paginated)",
    )
    async def api_sessions(hours: int = 24):
        gw = state()
        block = _session_stats_block(gw, hours=hours)
        entries: list[dict] = []
        if block["supported"]:
            try:
                entries = _jsonable(gw.storage.list_sessions(hours=hours))
            except Exception:
                pass
        return {**block, "hours": hours, "entries": entries}

    @app.get(
        "/api/sessions/{session_id}/stats",
        response_model=SessionDetailResponse,
        tags=["observability"],
        summary="Live stats for one session (status line / job runs)",
    )
    async def api_session_stats(session_id: str):
        gw = state()
        if gw.storage is None or not hasattr(gw.storage, "get_session_detail"):
            return JSONResponse({"available": False, "session_id": session_id}, status_code=503)
        sid = _clean_session_id(session_id)
        if not sid:
            return JSONResponse({"error": "invalid session id"}, status_code=400)
        try:
            stats = gw.storage.get_session_detail(sid)
        except Exception:
            return JSONResponse({"available": False, "session_id": sid}, status_code=503)
        if stats is None:
            return JSONResponse({"available": True, "found": False, "session_id": sid}, status_code=404)
        return {"available": True, "found": True, **_jsonable(stats)}

    # -------------------------------------------------------------- routing log
    @app.get(
        "/api/routing",
        response_model=RoutingStatsResponse,
        tags=["observability"],
        summary="Routing decision stats and tier breakdown",
    )
    async def api_routing(hours: int = 24, limit: int = 200):
        gw = state()
        if gw.storage is None:
            return {"available": False, "hours": hours, "total": 0, "entries": [], "by_reason": {}, "overrides": 0}
        try:
            return {"available": True, **_jsonable(gw.storage.get_routing_decisions(hours=hours, limit=limit))}
        except Exception:
            return {"available": False, "hours": hours, "total": 0, "entries": [], "by_reason": {}, "overrides": 0}

    # ------------------------------------------------------------ routing table
    @app.get(
        "/api/routing/table",
        response_model=RoutingTableResponse,
        tags=["observability"],
        summary="Empirical routing table entries with EQRT scores",
    )
    async def api_routing_table():
        gw = state()
        table = gw.routing.table if gw.routing is not None else None
        if table is None:
            return {"available": False, "entries": []}
        return {
            "available": True,
            "version": table.version,
            "generated_at": table.generated_at,
            "generated_from": table.generated_from,
            "entries": [dataclasses.asdict(e) for e in table.entries],
        }

    # ------------------------------------------------------------------- models
    @app.get(
        "/api/models",
        response_model=ModelListResponse,
        tags=["observability"],
        summary="List models known to the router with tier/cost metadata",
    )
    async def api_models():
        gw = state()
        return _models_list_payload(gw.config)

    # ------------------------------------------------------------------ metrics
    @app.get(
        "/api/metrics",
        response_model=MetricsResponse,
        tags=["observability"],
        summary="Point-in-time gateway metrics snapshot",
    )
    async def api_metrics(hours: int = 24):
        gw = state()
        if gw.storage is None:
            return {"available": False, "metrics": {}}
        try:
            return {"available": True, "metrics": _jsonable(gw.storage.get_routing_stats(hours))}
        except Exception:
            return {"available": False, "metrics": {}}

    # ------------------------------------------------------ metric builder
    @app.get(
        "/api/metrics/fields",
        response_model=dict,
        tags=["observability"],
        summary="Whitelisted fields for the metric builder",
    )
    async def api_metrics_fields():
        from loom.observability.metric_builder import field_catalog

        return field_catalog()

    @app.post(
        "/api/metrics/query",
        response_model=dict,
        tags=["observability"],
        summary="Metric builder query: measure + filters + split-by + time bucket",
    )
    async def api_metrics_query(request: Request):
        from loom.observability.metric_builder import MetricQueryError, validate_spec

        try:
            spec = await request.json()
            validate_spec(spec)
        except MetricQueryError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception:
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        try:
            return _jsonable(gw.storage.query_metric_builder(spec))
        except Exception:
            get_logger("loom.gateway").exception("metric builder query failed")
            return JSONResponse({"error": "query failed"}, status_code=500)

    # -------------------------------------------------------- metrics timeseries
    @app.get(
        "/api/metrics/timeseries",
        response_model=MetricsTimeseriesResponse,
        tags=["observability"],
        summary="Gateway metrics as a time-bucketed series",
    )
    async def api_metrics_timeseries(hours: int = 24, bucket: str = "1h"):
        gw = state()
        bucket_secs = _bucket_seconds(bucket)
        empty = {
            "window_hours": hours,
            "interval_minutes": bucket_secs // 60,
            "buckets": [],
            "by_model": {},
            "by_source": {},
            "by_task_type": {},
            "by_tag": {},
        }
        if gw.storage is None:
            return empty
        try:
            return _jsonable(
                gw.storage.get_metrics_timeseries(hours, bucket_secs)
            )
        except Exception:
            get_logger("loom.gateway").exception("metrics timeseries query failed")
            return empty

    # ------------------------------------------------------------------- audit
    @app.get(
        "/api/audit",
        response_model=AuditPageResponse,
        tags=["observability"],
        summary="List audit log entries (paginated)",
    )
    async def api_audit(
        limit: int = 50,
        offset: int = 0,
        model: Optional[str] = None,
        source: Optional[str] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
        skill: Optional[str] = None,
        tag: Optional[str] = None,
        provider: Optional[str] = None,
    ):
        gw = state()
        if gw.storage is None:
            return {"total": 0, "offset": offset, "limit": limit, "entries": []}
        try:
            page = _jsonable(
                gw.storage.get_audit_entries(
                    limit=limit,
                    offset=offset,
                    model=model,
                    source=source,
                    status=status,
                    search=search,
                    skill=skill,
                    tag=tag,
                    provider=provider,
                )
            )
            # Contract aliases (docs/observability-api.md) alongside the
            # storage-native names so both consumer generations work.
            for entry in page.get("entries", []):
                entry.setdefault("model", entry.get("model_used"))
                entry.setdefault("cost_usd", entry.get("cost_estimate"))
            return page
        except Exception:
            return {"total": 0, "offset": offset, "limit": limit, "entries": []}

    @app.get("/api/audit/facets", tags=["observability"], response_model=dict,
             summary="Providers and models present in the request log")
    async def api_audit_facets():
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        return JSONResponse(gw.storage.get_audit_facets())

    @app.get(
        "/api/audit/{request_id}/content",
        response_model=AuditContentResponse,
        tags=["observability"],
        summary="Fetch the full logged prompt/response content for one audit entry",
    )
    async def api_audit_content(request_id: str):
        gw = state()
        if gw.audit is None:
            return JSONResponse({"error": "content logging not enabled"}, status_code=404)
        content_paths = gw.audit.content_paths()
        if not content_paths:
            return JSONResponse({"error": "no content logged"}, status_code=404)
        match = None
        # Newest file first; the first file holding the id has its latest write.
        for content_path in content_paths:
            try:
                with open(content_path, "r") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if record.get("request_id") == request_id:
                            match = record  # keep scanning — last match in this file wins
            except OSError:
                continue  # rotated away between listing and open
            if match is not None:
                break
        if match is None:
            return JSONResponse({"error": "no content logged for this request"}, status_code=404)
        return match

    # ------------------------------------------------------------------- config
    @app.get(
        "/api/config",
        response_model=ConfigResponse,
        tags=["observability"],
        summary="Secret-scrubbed view of the active gateway config",
    )
    async def api_config():
        gw = state()
        return _sanitized_config(gw.config)

    @app.patch(
        "/api/config/server",
        response_model=ConfigResponse,
        tags=["observability"],
        summary="Update server-level config fields (returns full sanitized config)",
    )
    async def api_update_server_config(request: Request):
        gw = state()
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        allowed = {"display_timezone", "log_level", "log_format", "log_destination", "log_file"}
        updates = {k: v for k, v in body.items() if k in allowed}
        if not updates:
            return JSONResponse({"error": "no valid fields"}, status_code=400)
        for k, v in updates.items():
            setattr(gw.config.server, k, v)
        if allowed & updates.keys() - {"display_timezone"}:
            configure_logging(
                level=gw.config.server.log_level,
                fmt=gw.config.server.log_format,
                destination=gw.config.server.log_destination,
                file_path=gw.config.server.log_file,
            )
        return _sanitized_config(gw.config)

    @app.patch(
        "/api/config/compression",
        response_model=ConfigResponse,
        tags=["observability"],
    )
    async def update_compression_config(request: Request):
        gw = state()
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        ALLOWED = {
            "enabled": bool,
            "default_tier": str,
            "tool_results": bool,
            "tool_result_protect_window": int,
            "loop_detected_protect_multiplier": int,
            "llm_prose": bool,
            "llm_url": str,
            "llm_model": str,
            "llm_timeout_seconds": float,
            "allow_private_llm_url": bool,
            "variant_store": str,
            "image_offload_budget_bytes": int,
            "protect_user_turns": int,
            "protect_turn_max_messages": int,
        }
        VALID_TIERS = {"light", "medium", "heavy", "extreme"}
        VALID_STORES = {"", "age", "neo4j"}
        updates = {}
        for key, val in body.items():
            if key not in ALLOWED:
                continue
            expected = ALLOWED[key]
            if not isinstance(val, expected):
                if expected is float and isinstance(val, int):
                    val = float(val)
                else:
                    continue
            if key == "default_tier" and val not in VALID_TIERS:
                continue
            if key == "variant_store" and val not in VALID_STORES:
                continue
            if key == "tool_result_protect_window":
                val = max(0, min(val, 50))
            if key == "loop_detected_protect_multiplier":
                val = max(1, min(val, 10))
            if key == "protect_user_turns":
                val = max(0, min(val, 10))
            if key == "protect_turn_max_messages":
                val = max(0, min(val, 200))
            if key == "llm_timeout_seconds":
                val = max(1.0, min(val, 120.0))
            if key == "image_offload_budget_bytes":
                val = max(0, min(val, 100_000_000))
            updates[key] = val
        if not updates:
            return JSONResponse({"error": "no valid fields"}, status_code=400)
        if "llm_url" in updates:
            allow_private = updates.get(
                "allow_private_llm_url", gw.config.compression.allow_private_llm_url
            )
            try:
                validate_outbound_url(updates["llm_url"], allow_private=allow_private)
            except UnsafeURLError as exc:
                return JSONResponse({"error": f"llm_url rejected: {exc}"}, status_code=400)
        for key, val in updates.items():
            setattr(gw.config.compression, key, val)
        return _sanitized_config(gw.config)

    @app.patch(
        "/api/config/sources/{source_name}",
        response_model=ConfigResponse,
        tags=["observability"],
        summary="Update a source policy (returns full sanitized config)",
    )
    async def api_update_source_policy(source_name: str, request: Request):
        gw = state()
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        allowed = {
            "minimum_tier", "requires_tools", "allowed_providers",
            "budget_tier", "pinned_model", "compression_tier",
            "per_turn_routing", "eligible_models",
        }
        updates = {k: v for k, v in body.items() if k in allowed}
        if not updates:
            return JSONResponse({"error": "no valid fields"}, status_code=400)
        if source_name not in gw.config.sources:
            gw.config.sources[source_name] = SourcePolicy()
        policy = gw.config.sources[source_name]
        for k, v in updates.items():
            setattr(policy, k, v)
        return _sanitized_config(gw.config)

    @app.put(
        "/api/config/sources/{source_name}",
        response_model=ConfigResponse,
        tags=["observability"],
        summary="Create a source policy (returns full sanitized config)",
    )
    async def api_create_source_policy(source_name: str, request: Request):
        gw = state()
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        allowed = {
            "minimum_tier", "requires_tools", "allowed_providers",
            "budget_tier", "pinned_model", "compression_tier",
            "per_turn_routing", "eligible_models",
        }
        fields = {k: v for k, v in body.items() if k in allowed}
        gw.config.sources[source_name] = SourcePolicy(**fields)
        return _sanitized_config(gw.config)

    @app.delete(
        "/api/config/sources/{source_name}",
        response_model=ConfigResponse,
        tags=["observability"],
        summary="Delete a source policy (returns full sanitized config)",
    )
    async def api_delete_source_policy(source_name: str):
        gw = state()
        if source_name not in gw.config.sources:
            return JSONResponse({"error": "source not found"}, status_code=404)
        del gw.config.sources[source_name]
        return _sanitized_config(gw.config)

    # --------------------------------------------------------------- models
    MODEL_ALLOWED_FIELDS = {
        "display_name", "tier", "supports_tools", "supports_json_mode",
        "max_context_tokens", "cost_per_1k_input", "cost_per_1k_output",
    }
    MODEL_VALID_TIERS = {"economy", "standard", "premium"}

    def _find_provider(gw, provider_name: str):
        for p in gw.config.providers:
            if p.name == provider_name:
                return p
        return None

    @app.post(
        "/api/config/providers/{provider}/models/{model_id}",
        response_model=ModelListResponse,
        tags=["observability"],
        summary="Add a model to a provider (returns full model list)",
    )
    async def api_create_model(provider: str, model_id: str, request: Request):
        gw = state()
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        prov = _find_provider(gw, provider)
        if prov is None:
            return JSONResponse({"error": f"provider '{provider}' not found"}, status_code=404)
        if prov.get_model(model_id) is not None:
            return JSONResponse({"error": f"model '{model_id}' already exists"}, status_code=409)
        fields = {k: v for k, v in body.items() if k in MODEL_ALLOWED_FIELDS}
        if "tier" in fields and fields["tier"] not in MODEL_VALID_TIERS:
            return JSONResponse({"error": f"invalid tier '{fields['tier']}'"}, status_code=400)
        try:
            model = ModelConfig(model_id=model_id, **fields)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        prov.models.append(model)
        gw.index_models()
        return _models_list_payload(gw.config)

    @app.put(
        "/api/config/providers/{provider}/models/{model_id}",
        response_model=ModelListResponse,
        tags=["observability"],
        summary="Update a model's capabilities/pricing (returns full model list)",
    )
    async def api_update_model(provider: str, model_id: str, request: Request):
        gw = state()
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        prov = _find_provider(gw, provider)
        if prov is None:
            return JSONResponse({"error": f"provider '{provider}' not found"}, status_code=404)
        model = prov.get_model(model_id)
        if model is None:
            return JSONResponse({"error": f"model '{model_id}' not found"}, status_code=404)
        updates = {k: v for k, v in body.items() if k in MODEL_ALLOWED_FIELDS}
        if not updates:
            return JSONResponse({"error": "no valid fields"}, status_code=400)
        if "tier" in updates and updates["tier"] not in MODEL_VALID_TIERS:
            return JSONResponse({"error": f"invalid tier '{updates['tier']}'"}, status_code=400)
        for k, v in updates.items():
            setattr(model, k, v)
        gw.index_models()
        return _models_list_payload(gw.config)

    @app.delete(
        "/api/config/providers/{provider}/models/{model_id}",
        response_model=ModelListResponse,
        tags=["observability"],
        summary="Delete a model from a provider (returns full model list)",
    )
    async def api_delete_model(provider: str, model_id: str):
        gw = state()
        prov = _find_provider(gw, provider)
        if prov is None:
            return JSONResponse({"error": f"provider '{provider}' not found"}, status_code=404)
        model = prov.get_model(model_id)
        if model is None:
            return JSONResponse({"error": f"model '{model_id}' not found"}, status_code=404)
        prov.models.remove(model)
        gw.index_models()
        return _models_list_payload(gw.config)

    # ------------------------------- runtime-editable local-box protections
    # Like the compression PATCH, these change live in-memory state; they are
    # not written back to loom.yaml. Put the same values in the YAML to keep
    # them across a restart.
    def _provider_limits_payload(gw, prov) -> dict:
        lim = gw.endpoint_limiter.get(prov.api_base)
        return {
            "provider": prov.name,
            "max_concurrency": prov.max_concurrency,
            "queue_timeout_seconds": prov.queue_timeout_seconds,
            "max_requests_per_minute": prov.max_requests_per_minute,
            "endpoint": lim.snapshot() if lim else None,
        }

    @app.get("/api/config/providers/{provider}", tags=["observability"],
             summary="Provider endpoint limits (concurrency, queue timeout, rate budget)")
    async def api_get_provider_limits(provider: str):
        gw = state()
        prov = _find_provider(gw, provider)
        if prov is None:
            return JSONResponse({"error": f"provider '{provider}' not found"}, status_code=404)
        return _provider_limits_payload(gw, prov)

    @app.patch("/api/config/providers/{provider}", tags=["observability"],
               summary="Update a provider's endpoint limits live (no restart)")
    async def api_update_provider_limits(provider: str, request: Request):
        gw = state()
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        prov = _find_provider(gw, provider)
        if prov is None:
            return JSONResponse({"error": f"provider '{provider}' not found"}, status_code=404)
        updates: dict = {}
        for key in ("max_concurrency", "max_requests_per_minute"):
            if key in body:
                val = body[key]
                if val is None or (isinstance(val, int) and not isinstance(val, bool) and val >= 0):
                    updates[key] = val or None  # null / 0 = unlimited
                else:
                    return JSONResponse({"error": f"{key} must be a non-negative integer or null"},
                                        status_code=400)
        if "queue_timeout_seconds" in body:
            val = body["queue_timeout_seconds"]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val <= 0:
                return JSONResponse({"error": "queue_timeout_seconds must be a positive number"},
                                    status_code=400)
            updates["queue_timeout_seconds"] = float(min(val, 600.0))
        if not updates:
            return JSONResponse({"error": "no valid fields"}, status_code=400)
        for k, v in updates.items():
            setattr(prov, k, v)
        lim = gw.endpoint_limiter.get(prov.api_base)
        restart_required = False
        if lim is not None:
            # Recompute the shared budget: strictest value across providers on this box.
            from loom.gateway.endpoint_limits import endpoint_key
            key = endpoint_key(prov.api_base)
            peers = [p for p in gw.config.providers if endpoint_key(p.api_base) == key]
            conc = [p.max_concurrency for p in peers if p.max_concurrency]
            rate = [p.max_requests_per_minute for p in peers if p.max_requests_per_minute]
            lim.reconfigure(min(conc) if conc else None,
                            min(p.queue_timeout_seconds for p in peers),
                            min(rate) if rate else None)
        elif prov.max_concurrency or prov.max_requests_per_minute:
            # This endpoint had no limiter at startup; backends are wrapped at boot.
            restart_required = True
        out = _provider_limits_payload(gw, prov)
        out["restart_required"] = restart_required
        if restart_required:
            out["note"] = ("config updated, but this provider had no limit at startup; "
                           "restart the gateway to start enforcing it")
        return out

    def _laya_payload(gw) -> dict:
        cfg = gw.config.laya_shadow
        return {"enabled": cfg.enabled, "running": gw.laya_shadow is not None,
                "sample_rate": cfg.sample_rate, "sources": cfg.sources}

    @app.get("/api/config/laya-shadow", tags=["observability"],
             summary="laya shadow-mode scoping (enabled, sample_rate, sources)")
    async def api_get_laya_shadow():
        return _laya_payload(state())

    @app.patch("/api/config/laya-shadow", tags=["observability"],
               summary="Update laya shadow scoping live (sample_rate, sources)")
    async def api_update_laya_shadow(request: Request):
        gw = state()
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        updates: dict = {}
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                return JSONResponse({"error": "enabled must be a boolean"}, status_code=400)
            updates["enabled"] = body["enabled"]
        if "sample_rate" in body:
            val = body["sample_rate"]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or not 0 <= val <= 1:
                return JSONResponse({"error": "sample_rate must be a number between 0 and 1"},
                                    status_code=400)
            updates["sample_rate"] = float(val)
        if "sources" in body:
            val = body["sources"]
            if val is not None and not (isinstance(val, list) and all(isinstance(x, str) for x in val)):
                return JSONResponse({"error": "sources must be a list of strings or null"},
                                    status_code=400)
            updates["sources"] = val
        if not updates:
            return JSONResponse({"error": "no valid fields"}, status_code=400)
        cfg = gw.config.laya_shadow
        for k, v in updates.items():
            setattr(cfg, k, v)
        client = gw.laya_shadow
        if client is not None:
            client.sample_rate = cfg.sample_rate
            client.sources = list(cfg.sources) if cfg.sources is not None else None
        out = _laya_payload(gw)
        out["restart_required"] = bool(cfg.enabled and client is None)
        if out["restart_required"]:
            out["note"] = ("laya shadow was not started at boot; restart the gateway "
                           "to create the client (sample_rate/sources are saved)")
        elif client is not None and not cfg.enabled:
            out["note"] = ("enabled=false is recorded but the running client keeps shadowing "
                           "until restart; set sample_rate to 0 to stop it now")
        return out

    # -------------------------------------------------------- gateway key management
    @app.post(
        "/api/config/gateway-keys",
        tags=["config"],
        summary="Create a new gateway API key (full key returned ONCE)",
    )
    async def api_create_gateway_key(request: Request):
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        body = await request.json()
        name = body.get("name", "Unnamed Key")
        result = gw.storage.create_gateway_key(name)
        gw._gateway_keys_exist = True
        return JSONResponse(result, status_code=201)

    @app.get(
        "/api/config/gateway-keys",
        tags=["config"],
        summary="List gateway keys (masked — prefix only)",
    )
    async def api_list_gateway_keys():
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        return JSONResponse(gw.storage.list_gateway_keys())

    @app.patch(
        "/api/config/gateway-keys/{key_id}",
        tags=["config"],
        summary="Enable or disable a gateway key",
    )
    async def api_toggle_gateway_key(key_id: int, request: Request):
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        body = await request.json()
        enabled = body.get("enabled", True)
        if gw.storage.toggle_gateway_key(key_id, enabled):
            return JSONResponse({"ok": True})
        return JSONResponse({"error": "key not found"}, status_code=404)

    @app.delete(
        "/api/config/gateway-keys/{key_id}",
        tags=["config"],
        summary="Delete a gateway key",
    )
    async def api_delete_gateway_key(key_id: int):
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        if gw.storage.delete_gateway_key(key_id):
            gw._gateway_keys_exist = None
            return JSONResponse({"ok": True})
        return JSONResponse({"error": "key not found"}, status_code=404)

    # ------------------------------------------------------- System One upstreams
    @app.get("/api/v1/systemone/upstreams", tags=["config"],
             summary="Current System One upstreams and revision")
    async def api_get_systemone_upstreams():
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        latest = gw.storage.get_systemone_upstreams()
        if latest is None:
            return JSONResponse({"error": "no upstreams seeded"}, status_code=404)
        return JSONResponse(latest)

    @app.put("/api/v1/systemone/upstreams", tags=["config"],
             summary="Replace the System One upstreams (new revision, applied live)")
    async def api_put_systemone_upstreams(request: Request):
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        items = body.get("upstreams") if isinstance(body, dict) else None
        upstreams, errors = systemone.validate_upstreams(items)
        if errors:
            return JSONResponse({"error": "invalid upstreams", "details": errors}, status_code=422)
        actor = str(body.get("actor") or "api")[:64]
        saved = gw.storage.put_systemone_upstreams(upstreams, actor)
        gw.config.systemone = SystemOneConfig(upstreams=upstreams)
        return JSONResponse(saved)

    # -------------------------------------------------------- classification rules
    @app.get(
        "/api/v1/classification/rules",
        tags=["config"],
        summary="Current tool-action classification rules and revision",
    )
    async def api_get_classification_rules():
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        latest = gw.storage.get_classification_rules()
        if latest is None:
            return JSONResponse({"error": "no rules seeded"}, status_code=404)
        return JSONResponse(latest)

    @app.put(
        "/api/v1/classification/rules",
        tags=["config"],
        summary="Replace the classification rules (validated, new revision, hot-reloaded)",
    )
    async def api_put_classification_rules(request: Request):
        from loom.observability import tool_actions

        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        rules = body.get("rules") if isinstance(body, dict) else None
        errors = tool_actions.validate_rules(rules)
        if errors:
            return JSONResponse({"error": "invalid rules", "details": errors}, status_code=422)
        actor = str(body.get("actor") or "api")[:64]
        saved = gw.storage.put_classification_rules(rules, actor)
        tool_actions.set_active_rules(rules)
        return JSONResponse(saved)

    @app.get(
        "/api/v1/classification/shadow",
        tags=["config"],
        summary="Shadow-rule hit and overlap counts",
    )
    async def api_classification_shadow():
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        return JSONResponse(gw.storage.get_shadow_stats())

    @app.post(
        "/api/v1/classification/promotion-check",
        tags=["config"],
        summary="Run the shadow-rule promotion gate (daily; idempotent)",
    )
    async def api_classification_promotion_check():
        from loom.observability import promotion_gate

        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        return JSONResponse(promotion_gate.run_gate(gw.storage))

    @app.get(
        "/api/v1/classification/signatures",
        tags=["config"],
        summary="Unmatched (*.other) action signatures by frequency",
    )
    async def api_classification_signatures(limit: int = 100):
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage unavailable"}, status_code=503)
        return JSONResponse(gw.storage.get_action_signatures(limit=max(1, min(limit, 1000))))

    # -------------------------------------------------------- scanner management
    @app.get(
        "/api/scanner/rules",
        response_model=ScannerRulesResponse,
        tags=["observability"],
        summary="List prompt-scanner rules and skip config",
    )
    async def api_scanner_rules():
        gw = state()
        if gw.scanner is None:
            return {"enabled": False, "rules": [], "skip_config": {}}
        return {
            "enabled": gw.scanner.enabled,
            "rules": gw.scanner.rules_summary(),
            "skip_config": gw.scanner.skip_config(),
        }

    @app.put(
        "/api/scanner/rules/{name}",
        response_model=ScannerRuleUpdateResponse,
        tags=["observability"],
        summary="Update a single prompt-scanner rule",
    )
    async def api_scanner_update_rule(name: str, request: Request):
        gw = state()
        if gw.scanner is None:
            return JSONResponse({"error": "scanner not available"}, status_code=503)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        allowed = {"enabled", "action", "mask_format", "streaming_mode"}
        updates = {k: v for k, v in body.items() if k in allowed}
        if not updates:
            return JSONResponse({"error": "no valid fields"}, status_code=400)
        if gw.scanner.update_rule(name, updates):
            return {"status": "updated", "rule": name, "updates": updates}
        return JSONResponse({"error": f"rule '{name}' not found"}, status_code=404)

    @app.get(
        "/api/scanner/stats",
        response_model=ScannerStatsResponse,
        tags=["observability"],
        summary="Prompt-scanner hit/detection counters",
    )
    async def api_scanner_stats():
        gw = state()
        if gw.scanner is None:
            return {"enabled": False, "total_scans": 0, "total_detections": 0, "by_rule": {}}
        return {"enabled": gw.scanner.enabled, **gw.scanner.stats()}

    # ----------------------------------------------------------- governor
    @app.get(
        "/api/governor/status",
        response_model=GovernorStatusResponse,
        tags=["observability"],
        summary="Throttle governor tier/state snapshot",
    )
    async def api_governor_status():
        gw = state()
        if gw.governor is None:
            return JSONResponse({"error": "governor not available"}, status_code=503)
        return gw.governor.status()

    @app.get(
        "/api/governor",
        response_model=GovernorSettingsResponse,
        tags=["observability"],
        summary="Get throttle governor settings",
    )
    async def api_governor_get():
        gw = state()
        if gw.governor is None:
            return JSONResponse({"error": "governor not available"}, status_code=503)
        return gw.governor.get_settings()

    @app.patch(
        "/api/governor",
        response_model=GovernorSettingsResponse,
        tags=["observability"],
        summary="Update throttle governor settings",
    )
    async def api_governor_update(request: Request):
        gw = state()
        if gw.governor is None:
            return JSONResponse({"error": "governor not available"}, status_code=503)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        allowed = {"enabled", "tier_thresholds", "class_overrides"}
        updates = {k: v for k, v in body.items() if k in allowed}
        if not updates:
            return JSONResponse({"error": "no valid fields"}, status_code=400)
        try:
            return gw.governor.update(updates, actor="dashboard")
        except GovernorValidationError as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    @app.delete(
        "/api/governor/class-overrides/{job}",
        response_model=GovernorOverrideDeleteResponse,
        tags=["observability"],
        summary="Remove a per-job-class governor override",
    )
    async def api_governor_delete_override(job: str):
        gw = state()
        if gw.governor is None:
            return JSONResponse({"error": "governor not available"}, status_code=503)
        return gw.governor.delete_class_override(job, actor="dashboard")

    # ----------------------------------------------------------- rate limits
    @app.get(
        "/api/rate-limits",
        response_model=RateLimitResponse,
        tags=["observability"],
        summary="Unified provider rate-limit headers (current + trend)",
    )
    async def api_rate_limits(hours: int = 48, provider: str = "anthropic"):
        gw = state()
        if gw.storage is None:
            return JSONResponse({"error": "storage not available"}, status_code=503)
        try:
            current = gw.storage.get_rate_limit_current(provider)
            trend = gw.storage.get_rate_limit_trend(hours, provider)
            # Split by credential type: "oauth" carries the 5h/7d subscription
            # windows, "api_key" the per-minute request/token limits.
            by_auth_type = {}
            for kind in ("oauth", "api_key"):
                by_auth_type[kind] = {
                    "current": gw.storage.get_rate_limit_current(provider, kind),
                    "trend": gw.storage.get_rate_limit_trend(hours, provider, kind),
                }
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        return {
            "current": current,
            "trend": trend,
            "provider": provider,
            "by_auth_type": by_auth_type,
        }

    # ----------------------------------------------------------- request tags
    @app.get(
        "/api/request-tags",
        response_model=RequestTagsResponse,
        tags=["observability"],
        summary="Request-tag configuration and recently seen header names",
    )
    async def api_request_tags(hours: int = 24):
        """Configured tags plus header *names* (never values) seen recently,
        so an operator can choose which headers to turn into tags. Credential
        headers are never listed."""
        from loom.observability.request_tags import build_header_map

        gw = state()
        cfg = gw.config.request_tags
        observer = gw.header_observer
        seen = observer.snapshot(hours) if (cfg.enabled and observer) else []
        configured = build_header_map(cfg.headers)
        return {
            "enabled": cfg.enabled,
            "configured": [
                {"header": h, "tag": t} for h, t in sorted(configured.items())
            ],
            "max_value_length": cfg.max_value_length,
            "max_tags": cfg.max_tags,
            "window_hours": hours,
            "seen_headers": [
                {**row, "tag": configured.get(row["name"])} for row in seen
            ],
        }

    # ----------------------------------------------------------- dashboard (SPA)
    # Mounted LAST so API routes always take priority over the static catch-all.
    dashboard_dir = (
        pathlib.Path(__file__).parent.parent / "dashboard" / "static"
    )
    if dashboard_dir.exists():
        app.mount(
            "/assets",
            StaticFiles(directory=str(dashboard_dir / "assets")),
            name="dashboard-assets",
        )

        spa_index = dashboard_dir / "index.html"

        @app.get("/", include_in_schema=False)
        async def dashboard_root():
            return FileResponse(spa_index)

        @app.exception_handler(StarletteHTTPException)
        async def spa_fallback(request: Request, exc: StarletteHTTPException):
            if exc.status_code == 404 and not request.url.path.startswith(
                ("/api/", "/v1/", "/docs", "/redoc", "/openapi.json")
            ):
                return FileResponse(spa_index)
            return JSONResponse(
                {"detail": exc.detail}, status_code=exc.status_code
            )

    return app


# --------------------------------------------------------------------------- #
#  Small helpers
# --------------------------------------------------------------------------- #
_OPENAI_PASSTHROUGH = (
    "temperature", "top_p", "n", "stop", "max_tokens", "max_completion_tokens",
    "presence_penalty", "frequency_penalty", "logit_bias", "user", "seed",
    "response_format", "tools", "tool_choice", "functions", "function_call",
    "parallel_tool_calls", "logprobs", "top_logprobs", "chat_template_kwargs",
)
_ANTHROPIC_PASSTHROUGH = (
    "temperature", "top_p", "top_k", "max_tokens", "stop_sequences", "system",
    "tools", "tool_choice", "metadata", "thinking",
)


def _passthrough_params(body: dict, anthropic: bool = False) -> dict:
    keys = _ANTHROPIC_PASSTHROUGH if anthropic else _OPENAI_PASSTHROUGH
    return {k: body[k] for k in keys if k in body and body[k] is not None}


_BUCKET_SIZES = {"5m": 300, "15m": 900, "1h": 3600, "6h": 21600, "1d": 86400}


def _bucket_seconds(bucket: str) -> int:
    return _BUCKET_SIZES.get((bucket or "1h").lower(), 3600)


# Tag appended to compressed messages so the gateway skips re-compression on
# subsequent turns of the same conversation: <!--loom:compressed:TIER:HASH-->
_LOOM_TAG_RE = re.compile(r"<!--loom:compressed:(\w+):([a-f0-9]{8,16})-->\s*$")


def _strip_loom_tag(text: str) -> tuple[str, Optional[str]]:
    """Return (text, tier) — tier is None when the text carries no tag."""
    m = _LOOM_TAG_RE.search(text)
    if m:
        return text, m.group(1)
    return text, None


def _extract_session_signals(
    messages: list[dict],
    source: str,
    headers: dict[str, str] | None = None,
    body: dict | None = None,
) -> dict:
    """Extract all available session signals from the request.

    Returns a dict with keys: session_id, client_type, user_id,
    api_key_suffix, system_hash.  The session_id is a stable hash
    built from multiple signals so concurrent sessions are distinguished
    even when the first user message is similar.
    """
    headers = headers or {}
    body = body or {}

    # --- signal extraction ---
    # 1. metadata.user_id (most reliable when present)
    metadata = body.get("metadata") or {}
    user_id = metadata.get("user_id", "") or ""

    # 2. API key suffix (last 8 chars, safe to store)
    raw_key = headers.get("x-api-key", "") or ""
    api_key_suffix = raw_key[-8:] if len(raw_key) >= 8 else ""

    # 3. Client type from headers
    loom_client = headers.get("x-loom-client", "").strip().lower()
    user_agent = headers.get("user-agent", "")
    stainless_runtime = headers.get("x-stainless-runtime", "")
    stainless_os = headers.get("x-stainless-os", "")
    stainless_arch = headers.get("x-stainless-arch", "")
    beta_flags = headers.get("anthropic-beta", "")

    if loom_client:
        client_type = loom_client
    elif "claude-code" in user_agent.lower() or "prompt-caching" in beta_flags:
        client_type = "claude-code"
    elif stainless_runtime:
        client_type = f"sdk-{stainless_runtime}"
    elif "python" in user_agent.lower():
        client_type = "sdk-python"
    elif "node" in user_agent.lower() or "typescript" in user_agent.lower():
        client_type = "sdk-node"
    else:
        client_type = "api"

    # 4. System prompt hash (varies per session in Claude Code)
    system_raw = body.get("system", "")
    if isinstance(system_raw, list):
        system_text = " ".join(
            b.get("text", "") for b in system_raw if isinstance(b, dict)
        )
    else:
        system_text = str(system_raw)
    system_hash = hashlib.sha256(system_text.encode()).hexdigest()[:12] if system_text else ""

    # 5. First user message prefix (legacy signal, still useful)
    first_user = next((m for m in messages if m.get("role") == "user"), None)
    if first_user is None:
        msg_prefix = ""
    else:
        msg_content = first_user.get("content", "")
        if isinstance(msg_content, list):
            for block in msg_content:
                if isinstance(block, dict) and block.get("type") == "text":
                    msg_prefix = block.get("text", "")[:256]
                    break
            else:
                msg_prefix = json.dumps(msg_content)[:256]
        else:
            msg_prefix = str(msg_content)[:256]

    # 6. Client fingerprint (OS + arch for machine distinction)
    client_fp = f"{stainless_os}:{stainless_arch}" if stainless_os else ""

    # --- build composite session ID ---
    # Priority: user_id + api_key_suffix + system_hash gives the best
    # discrimination.  Fall back to source + msg_prefix for legacy clients.
    parts = [source]
    if user_id:
        parts.append(user_id)
    if api_key_suffix:
        parts.append(api_key_suffix)
    if system_hash:
        parts.append(system_hash)
    if client_fp:
        parts.append(client_fp)
    if not (user_id or system_hash):
        # Legacy fallback: include message prefix when we lack better signals
        parts.append(msg_prefix)

    seed = ":".join(parts)
    session_id = "gw-" + hashlib.sha256(seed.encode()).hexdigest()[:16]

    # A client that names its own session wins over the composite hash, so
    # the client can look its session up (status line, job runs) and the
    # two ids join. Explicit X-Loom-Session-Id first, then Claude Code's
    # session_id inside its JSON metadata.user_id.
    client_session_id = _clean_session_id(headers.get("x-loom-session-id", ""))
    if client_session_id:
        session_id = client_session_id
    else:
        cc_session = _claude_code_session_id(user_id)
        if cc_session:
            client_session_id = cc_session
            session_id = "cc-" + cc_session

    return {
        "session_id": session_id if first_user is not None else "unknown",
        "client_type": client_type,
        "user_id": user_id,
        "api_key_suffix": api_key_suffix,
        "system_hash": system_hash,
        "session_name": msg_prefix.strip()[:80] if msg_prefix else "",
        "client_session_id": client_session_id,
    }


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _clean_session_id(raw: str) -> str:
    """A client-supplied session id, or "" if absent or malformed."""
    raw = (raw or "").strip()
    return raw if _SESSION_ID_RE.match(raw) else ""


def _claude_code_session_id(user_id: str) -> str:
    """Claude Code sends metadata.user_id as JSON carrying its session_id."""
    if not user_id or not user_id.lstrip().startswith("{"):
        return ""
    try:
        parsed = json.loads(user_id)
    except (TypeError, ValueError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    return _clean_session_id(str(parsed.get("session_id", "")))


def derive_session_id(messages: list[dict], source: str) -> str:
    """Legacy API — returns just the session_id string.

    Callers that need the full signal dict should use
    :func:`_extract_session_signals` directly.
    """
    return _extract_session_signals(messages, source)["session_id"]


def _estimate_tokens_safe(text: str) -> int:
    try:
        from loom.compression.processor import _estimate_tokens

        return _estimate_tokens(text)
    except Exception:
        return max(1, len(text) // 4)


# Text payloads shorter than this aren't worth compressing (the loom tag
# alone is ~20 chars, and tiny tool results are usually high-signal).
_MIN_BLOCK_COMPRESS_CHARS = 200


def _tier_age_ratio(age_ratio: float, tier_name: str) -> float:
    """Map natural age to effective age for the active tier.

    Matches internal proxy semantics (_apply_tier_compression): light and
    medium keep the natural curve (light additionally restricts treatment
    to filler removal), heavy shifts +0.35 so medium-age content gets heavy
    treatment, extreme forces maximum age for everything eligible.
    """
    if tier_name == "heavy":
        return min(1.0, age_ratio + 0.35)
    if tier_name == "extreme":
        return 1.0
    return age_ratio


def _compress_text_payload(
    processor: Any,
    text: str,
    age_ratio: float,
    storage: Any = None,
    mode_b: Any = None,
    source_hint: str = "",
    variants: Any = None,
    tier_name: str = "medium",
    stats: dict | None = None,
) -> tuple[str, int, int]:
    """Compress a single text payload (message string or block text).

    Applies the loom-tag recompression guard, consults the storage cache,
    optionally runs a ModeB segment pre-pass (summary+pointer for logs,
    error stacks, JSON arrays, repeated patterns), then graduated
    compression with tier tagging. When a variant store is configured, the
    pre-compression original is preserved there keyed by the pointer hash.

    ``tier_name`` applies the resolved compression tier: light restricts to
    filler removal, heavy/extreme shift the effective age upward.

    Returns (new_text, tokens_before, tokens_after).
    """
    tb = _estimate_tokens_safe(text)

    _, existing_tier = _strip_loom_tag(text)
    if existing_tier is not None:
        # Compressed on a previous turn — don't recompress (originals are
        # gone); counts as already-saved.
        if stats is not None:
            stats["already_compressed"] = stats.get("already_compressed", 0) + 1
        return text, tb, tb

    age_ratio = _tier_age_ratio(age_ratio, tier_name)

    if tier_name == "light":
        # Light tier: filler/whitespace removal only, no graduated pass.
        try:
            light = processor.compress_light(text)
        except Exception:
            light = text
        if light != text and len(light) < len(text):
            h = hashlib.sha256(text.encode()).hexdigest()[:16]
            light = f"{light}\n<!--loom:compressed:light:{h}-->"
            _bump_tier_outcome(stats, "light")
            return light, tb, _estimate_tokens_safe(light)
        _bump_tier_outcome(stats, "full")
        return text, tb, tb

    content_hash = hashlib.sha256(text.encode()).hexdigest()[:16]
    if storage is not None:
        try:
            hit = storage.get_compression_cached(content_hash, age_ratio)
            if hit:
                cached = hit["compressed_text"]
                if stats is not None:
                    stats["cache_hit"] = stats.get("cache_hit", 0) + 1
                return cached, tb, _estimate_tokens_safe(cached)
        except Exception:
            pass

    working = text
    if mode_b is not None and age_ratio >= 0.3:
        try:
            working, _metrics = mode_b.compress(text, source_hint)
        except Exception:
            working = text

    new_text, tier = _run_compress_graduated(processor, working, age_ratio)
    if tier == "full" and len(working) < len(text):
        # Graduated pass declined but the ModeB pre-pass still saved tokens.
        new_text, tier = working, "medium"
    if new_text != text and len(new_text) < len(text):
        _bump_tier_outcome(stats, tier)
        new_text = f"{new_text}\n<!--loom:compressed:{tier}:{content_hash}-->"
        ta = _estimate_tokens_safe(new_text)
        if storage is not None:
            try:
                storage.put_compression_cached(
                    content_hash=content_hash,
                    age_ratio=age_ratio,
                    compressed=new_text,
                    tier=tier,
                    tokens_before=tb,
                    tokens_after=ta,
                )
            except Exception:
                pass
        if variants is not None and getattr(variants, "enabled", False):
            try:
                variants.put_variant(
                    content_hash=content_hash,
                    original_text=text,
                    compressed_text=new_text,
                    tier=tier,
                    tokens_before=tb,
                    tokens_after=ta,
                    source_hint=source_hint,
                )
            except Exception:
                pass
    else:
        _bump_tier_outcome(stats, "full")
        new_text = text

    return new_text, tb, _estimate_tokens_safe(new_text)


def _bump_tier_outcome(stats: dict | None, tier: str) -> None:
    if stats is None:
        return
    key = "unchanged" if tier == "full" else f"applied_{tier}"
    stats[key] = stats.get(key, 0) + 1


def _block_tokens(block: Any) -> int:
    try:
        return _estimate_tokens_safe(
            block if isinstance(block, str) else json.dumps(block)
        )
    except Exception:
        return 1


def _tally(by_type: dict, key: str, before: int, after: int) -> None:
    slot = by_type.setdefault(key, {"before": 0, "after": 0})
    slot["before"] += before
    slot["after"] += after


def _image_block_bytes(block: dict) -> int:
    """Estimate the decoded byte size of a top-level image content block.

    Handles the Anthropic shape (``source.data``, base64) and the OpenAI
    shape (``image_url.url``, a ``data:`` URI). Returns 0 for anything else
    (e.g. a remote ``https://`` URL, which carries no local byte cost and
    can't blow a provider's *inline* image budget the way embedded base64
    can).
    """
    b64 = None
    if block.get("type") == "image":
        source = block.get("source")
        if isinstance(source, dict) and source.get("type") == "base64":
            b64 = source.get("data")
    elif block.get("type") == "image_url":
        image_url = block.get("image_url")
        url = image_url.get("url") if isinstance(image_url, dict) else None
        if isinstance(url, str) and ";base64," in url:
            b64 = url.split(";base64,", 1)[1]
    if not isinstance(b64, str):
        return 0
    return (len(b64) * 3) // 4


def _image_offload_placeholder(actual_bytes: int, budget_bytes: int) -> dict:
    """Text block standing in for an image dropped by budget overflow."""
    return {
        "type": "text",
        "text": (
            f"[image omitted by Loom compression: {actual_bytes / 1_000_000:.1f}MB "
            f"exceeds the {budget_bytes / 1_000_000:.1f}MB image-offload budget for "
            "aged content; the original was not retained]"
        ),
    }


def _dsn_host_db(dsn: str | None) -> tuple[str, str]:
    """Parse ``host`` and ``db`` out of a DSN/URI for logging, never
    including credentials. Best-effort — returns ("unknown", "unknown")
    for anything unparseable or empty."""
    if not dsn:
        return "unknown", "unknown"
    try:
        parsed = urllib.parse.urlparse(dsn)
        host = parsed.hostname or "unknown"
        if parsed.port:
            host = f"{host}:{parsed.port}"
        db = parsed.path.lstrip("/") or "unknown"
        return host, db
    except Exception:
        return "unknown", "unknown"


def _fold_skip_stats(cumulative: dict[str, int], stats: dict) -> None:
    """Fold one request's compression skip/apply stats into the cumulative
    rollup used by /health. Booleans (e.g. loop_detected, timeout_abort)
    count as +1 per request where True; numeric counters sum."""
    for key, value in stats.items():
        if isinstance(value, bool):
            if value:
                cumulative[key] = cumulative.get(key, 0) + 1
        elif isinstance(value, (int, float)):
            cumulative[key] = cumulative.get(key, 0) + value


def _compress_tool_result_block(
    processor: Any,
    block: dict,
    age_ratio: float,
    storage: Any,
    mode_b: Any,
    variants: Any = None,
    tier_name: str = "medium",
    stats: dict | None = None,
) -> tuple[dict, int, int]:
    """Compress the text inside a tool_result block, preserving structure.

    The block keeps its type/tool_use_id/is_error keys and its content shape
    (string stays string, block list stays a block list; non-text sub-blocks
    like images pass through verbatim).

    In the extreme tier, tool_result content is replaced with a fingerprint
    summary regardless of age (internal T1 semantics) — the block envelope
    (type/tool_use_id) is still preserved for API validity.

    Returns (block, tokens_before, tokens_after) — the original block object
    when nothing changed.
    """
    inner = block.get("content")

    if tier_name == "extreme":
        raw = inner if isinstance(inner, str) else json.dumps(inner)
        tb = _block_tokens(block)
        if len(raw) < _MIN_BLOCK_COMPRESS_CHARS:
            if stats is not None:
                stats["below_min_size"] = stats.get("below_min_size", 0) + 1
            return block, tb, tb
        _, existing_tier = _strip_loom_tag(raw)
        if existing_tier is not None:
            if stats is not None:
                stats["already_compressed"] = stats.get("already_compressed", 0) + 1
            return block, tb, tb
        raw_tokens = _estimate_tokens_safe(raw)
        h = hashlib.sha256(raw.encode()).hexdigest()[:16]
        fingerprint = (
            f"[tool_result fingerprint: {raw_tokens} tokens — hash={h[:8]}]"
            f"\n<!--loom:compressed:extreme:{h}-->"
        )
        if variants is not None and getattr(variants, "enabled", False):
            try:
                variants.put_variant(
                    content_hash=h,
                    original_text=raw,
                    compressed_text=fingerprint,
                    tier="extreme",
                    tokens_before=raw_tokens,
                    tokens_after=_estimate_tokens_safe(fingerprint),
                    source_hint="tool_result",
                )
            except Exception:
                pass
        out = dict(block)
        out["content"] = fingerprint
        return out, tb, _block_tokens(out)

    if isinstance(inner, str):
        tb = _block_tokens(block)
        if len(inner) < _MIN_BLOCK_COMPRESS_CHARS:
            if stats is not None:
                stats["below_min_size"] = stats.get("below_min_size", 0) + 1
            return block, tb, tb
        new_text, _, _ = _compress_text_payload(
            processor, inner, age_ratio, storage, mode_b, "tool_result",
            variants, tier_name, stats,
        )
        if new_text == inner:
            return block, tb, tb
        out = dict(block)
        out["content"] = new_text
        return out, tb, _block_tokens(out)

    if isinstance(inner, list):
        tb = _block_tokens(block)
        new_inner: list = []
        changed = False
        for sub in inner:
            if (
                isinstance(sub, dict)
                and sub.get("type") == "text"
                and isinstance(sub.get("text"), str)
            ):
                if len(sub["text"]) < _MIN_BLOCK_COMPRESS_CHARS:
                    if stats is not None:
                        stats["below_min_size"] = stats.get("below_min_size", 0) + 1
                    new_inner.append(sub)
                    continue
                new_text, _, _ = _compress_text_payload(
                    processor, sub["text"], age_ratio, storage, mode_b,
                    "tool_result", variants, tier_name, stats,
                )
                if new_text != sub["text"]:
                    new_sub = dict(sub)
                    new_sub["text"] = new_text
                    new_inner.append(new_sub)
                    changed = True
                    continue
            new_inner.append(sub)
        if not changed:
            return block, tb, tb
        out = dict(block)
        out["content"] = new_inner
        return out, tb, _block_tokens(out)

    tb = _block_tokens(block)
    return block, tb, tb


def _compress_content_blocks(
    processor: Any,
    blocks: list,
    age_ratio: float,
    storage: Any,
    mode_b: Any,
    compress_tool_results: bool,
    by_type: dict,
    variants: Any = None,
    tier_name: str = "medium",
    stats: dict | None = None,
    image_offload_budget_bytes: int = 0,
) -> tuple[list, int, int]:
    """Compress text within a content-block list, never changing its shape.

    tool_use blocks (structured inputs the model needs verbatim) and unknown
    block types pass through untouched; text and tool_result blocks get their
    text compressed in place. Top-level image blocks pass through untouched
    too, unless ``image_offload_budget_bytes`` is set and the image exceeds
    it, in which case the image is replaced with a text placeholder (see
    docs/compression.md#image-offload).
    """
    out_blocks: list = []
    tokens_before = 0
    tokens_after = 0
    for block in blocks:
        if not isinstance(block, dict):
            tb = _block_tokens(block)
            tokens_before += tb
            tokens_after += tb
            out_blocks.append(block)
            continue

        if "cache_control" in block:
            tb = _block_tokens(block)
            tokens_before += tb
            tokens_after += tb
            out_blocks.append(block)
            continue

        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            text = block["text"]
            tb = _block_tokens(block)
            if len(text) >= _MIN_BLOCK_COMPRESS_CHARS:
                new_text, _, _ = _compress_text_payload(
                    processor, text, age_ratio, storage, None, "text",
                    variants, tier_name, stats,
                )
                if new_text != text:
                    out = dict(block)
                    out["text"] = new_text
                    ta = _block_tokens(out)
                    tokens_before += tb
                    tokens_after += ta
                    _tally(by_type, "text", tb, ta)
                    out_blocks.append(out)
                    continue
            elif stats is not None:
                stats["below_min_size"] = stats.get("below_min_size", 0) + 1
            tokens_before += tb
            tokens_after += tb
            _tally(by_type, "text", tb, tb)
            out_blocks.append(block)
        elif btype == "tool_result" and compress_tool_results:
            new_block, tb, ta = _compress_tool_result_block(
                processor, block, age_ratio, storage, mode_b, variants,
                tier_name, stats,
            )
            tokens_before += tb
            tokens_after += ta
            _tally(by_type, "tool_result", tb, ta)
            out_blocks.append(new_block)
        elif (
            image_offload_budget_bytes > 0
            and btype in ("image", "image_url")
            and (img_bytes := _image_block_bytes(block)) > image_offload_budget_bytes
        ):
            tb = _block_tokens(block)
            out = _image_offload_placeholder(img_bytes, image_offload_budget_bytes)
            ta = _block_tokens(out)
            tokens_before += tb
            tokens_after += ta
            _tally(by_type, "image_offload", tb, ta)
            if stats is not None:
                stats["image_offloaded"] = stats.get("image_offloaded", 0) + 1
            out_blocks.append(out)
        else:
            # tool_use inputs and unknown block types stay verbatim.
            tb = _block_tokens(block)
            tokens_before += tb
            tokens_after += tb
            _tally(
                by_type,
                "tool_use" if btype == "tool_use" else "other",
                tb,
                tb,
            )
            out_blocks.append(block)
    return out_blocks, tokens_before, tokens_after


def _relevance_text(content: Any) -> str:
    """Flatten message content to the text used for relevance hashing."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _score_messages_by_relevance(
    messages: list[dict], variants: Any
) -> dict[int, float]:
    """Per-message relevance scores from the variant store's content index.

    Content that exists as curated graph content (indexed by a context
    engine, not written by the gateway) is high-signal — the compression
    loop lowers its effective age so it is compressed less aggressively.
    Ported from the internal proxy's Neo4j/embeddings scoring; returns an
    empty dict (pure age-ratio mode) when no store is configured.

    Uses a single batched ``is_indexed_batch()`` call instead of one
    ``is_indexed()`` round trip per message — the latter was the N+1 query
    pattern behind the 6-8s compression stalls (see
    docs/investigations/compression-relevance-nplus1.md).
    """
    if variants is None or not getattr(variants, "enabled", False):
        return {}
    hashes_by_idx: dict[int, str] = {}
    for idx, msg in enumerate(messages):
        text = _relevance_text(msg.get("content", ""))
        if not text:
            continue
        hashes_by_idx[idx] = hashlib.sha256(text[:512].encode()).hexdigest()[:16]
    if not hashes_by_idx:
        return {}
    try:
        indexed = variants.is_indexed_batch(list(hashes_by_idx.values()))
    except Exception:
        return {}
    return {
        idx: 0.85  # curated Loom content — preserve
        for idx, h in hashes_by_idx.items()
        if h in indexed
    }


# High-relevance content gets its effective age reduced by this much
# (an age_ratio below the 0.3 graduated threshold means "don't compress").
_RELEVANCE_AGE_DISCOUNT = 0.25


def _detect_compression_loop(messages: list[dict]) -> bool:
    """Detect repeated identical tool calls — a sign compression is eating
    results faster than the model can consume them."""
    from collections import Counter

    hashes: list[int] = []
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            h = hash((block.get("name", ""), json.dumps(block.get("input", {}), sort_keys=True)))
            hashes.append(h)
    recent = hashes[-16:]
    if not recent:
        return False
    dupes = {h: c for h, c in Counter(recent).items() if c >= 3}
    return len(dupes) > 0


# Turn counting lives in observability.reply_summary (one definition shared
# by compression and request logging); these names stay for callers/tests.
_is_user_prompt = _reply_is_user_prompt
_turn_shape = _reply_turn_shape


def _has_cache_control(msg: dict) -> bool:
    """Return True if any content block in *msg* carries a cache_control key."""
    content = msg.get("content")
    if isinstance(content, list):
        return any(
            isinstance(block, dict) and "cache_control" in block
            for block in content
        )
    return False


def _compress_messages_inline(
    processor: Any,
    messages: list[dict],
    storage: Any = None,
    compress_tool_results: bool = True,
    variants: Any = None,
    tier_name: str = "medium",
    config: Any = None,
    stats: dict | None = None,
) -> tuple[list[dict], int, int, dict, bool]:
    """Compress older messages before forwarding to the provider.

    Skips the last ``protect_window`` messages (active context) and applies
    graduated compression to everything else.  The default protect window
    is 6 when config is provided (configurable via
    ``compression.tool_result_protect_window``), or 2 for backward compat
    when called without config.  When repeated identical tool calls are
    detected the window is widened further to break the loop.  The first
    ``head_protect`` messages (default 1, ``compression.head_protect_window``)
    are also left verbatim so the founding task is never evicted.

    When *stats* is a dict, per-stage skip/apply counters are recorded into
    it for observability (see ``/api/metrics/compression``); leaving it
    ``None`` is a no-op and preserves prior behavior exactly.

    Returns (messages, tokens_before, tokens_after, by_type, is_looping).
    """
    n = len(messages)
    by_type: dict[str, dict[str, int]] = {}
    if n <= 2:
        return messages, 0, 0, by_type, False

    protect_window = 2
    loop_multiplier = 3
    image_offload_budget_bytes = 0
    head_protect = 1
    protect_turns = 0
    turn_max_messages = 40
    if config is not None:
        comp = getattr(config, "compression", None)
        if comp is not None:
            protect_window = getattr(comp, "tool_result_protect_window", 6)
            loop_multiplier = getattr(comp, "loop_detected_protect_multiplier", loop_multiplier)
            image_offload_budget_bytes = getattr(comp, "image_offload_budget_bytes", 0)
            head_protect = getattr(comp, "head_protect_window", head_protect)
            protect_turns = getattr(comp, "protect_user_turns", 0)
            turn_max_messages = getattr(comp, "protect_turn_max_messages", 40)

    is_looping = _detect_compression_loop(messages)
    if is_looping:
        protect_window *= loop_multiplier
        get_logger("loom.gateway").warning(
            "compression-loop detected: widening protect window to %d messages",
            protect_window,
        )

    protect_cutoff = max(n - protect_window, 0)

    # Turn-aware protection: a message window counts API messages, but one
    # user prompt can be followed by dozens of tool calls (two messages
    # each), so also shield everything since the Nth-latest prompt, bounded
    # by turn_max_messages.
    shape = _turn_shape(messages)
    turn_protected = 0
    if protect_turns > 0 and shape["prompt_indices"]:
        prompts = shape["prompt_indices"]
        turn_start = prompts[-min(protect_turns, len(prompts))]
        turn_cutoff = max(turn_start, n - turn_max_messages, 0)
        if turn_cutoff < protect_cutoff:
            turn_protected = protect_cutoff - turn_cutoff
            protect_cutoff = turn_cutoff

    if stats is not None:
        stats["msgs_total"] = n
        stats["protected_recency"] = n - protect_cutoff
        stats["loop_detected"] = is_looping
        if turn_protected:
            stats["protected_turn"] = turn_protected
        # Nested dict: _summarize_compression's skip totals ignore it; the
        # calls-per-prompt summary reads it.
        stats["turn"] = {
            "user_prompts": shape["user_prompts"],
            "tool_calls": shape["tool_calls"],
            "tool_calls_this_turn": shape["tool_calls_this_turn"],
            "hops_this_turn": shape["hops_this_turn"],
        }

    mode_b = None
    if compress_tool_results:
        try:
            from loom.compression.segment import ModeBProcessor

            mode_b = ModeBProcessor()
        except Exception:
            mode_b = None

    relevance = _score_messages_by_relevance(messages[:protect_cutoff], variants)

    compressed: list[dict] = []
    tokens_before = 0
    tokens_after = 0
    for idx, msg in enumerate(messages):
        if idx >= protect_cutoff:
            compressed.append(msg)
            continue

        # The leading message(s) carry the founding task framing; being the
        # oldest they'd otherwise always sit at age_ratio=1.0 (heavy tier)
        # and be evicted to a status line in any long session.
        if idx < head_protect:
            if stats is not None:
                stats["protected_head"] = stats.get("protected_head", 0) + 1
            compressed.append(msg)
            continue

        if _has_cache_control(msg):
            if stats is not None:
                stats["protected_cache_control"] = stats.get("protected_cache_control", 0) + 1
            compressed.append(msg)
            continue

        content = msg.get("content", "")
        age_ratio = 1 - idx / max(n - 1, 1)
        if relevance.get(idx, 0.0) >= 0.7:
            age_ratio = max(0.0, age_ratio - _RELEVANCE_AGE_DISCOUNT)
            if stats is not None:
                stats["relevance_discounted"] = stats.get("relevance_discounted", 0) + 1

        # Message 0 only reaches here when head_protect_window is 0 (or a
        # future change narrows head protection below idx 0). If it still
        # gets compressed to heavy/extreme, that's the founding-message
        # eviction failure mode #112 fixed for the default config — count
        # it so a misconfigured head_protect_window is visible on the
        # dashboard instead of only surfacing as a failed run.
        heavy_before = None
        if stats is not None and idx == 0:
            heavy_before = stats.get("applied_heavy", 0) + stats.get("applied_extreme", 0)

        if isinstance(content, list):
            new_blocks, tb, ta = _compress_content_blocks(
                processor,
                content,
                age_ratio,
                storage,
                mode_b,
                compress_tool_results,
                by_type,
                variants,
                tier_name,
                stats,
                image_offload_budget_bytes,
            )
            tokens_before += tb
            tokens_after += ta
            if heavy_before is not None:
                heavy_after = stats.get("applied_heavy", 0) + stats.get("applied_extreme", 0)
                if heavy_after > heavy_before:
                    stats["heavy_on_head"] = stats.get("heavy_on_head", 0) + 1
            if ta < tb:
                out = dict(msg)
                out["content"] = new_blocks
                compressed.append(out)
            else:
                compressed.append(msg)
            continue

        text = content if isinstance(content, str) else json.dumps(content)
        new_text, tb, ta = _compress_text_payload(
            processor, text, age_ratio, storage, None, "message", variants,
            tier_name, stats,
        )
        tokens_before += tb
        tokens_after += ta
        _tally(by_type, "message", tb, ta)
        if heavy_before is not None:
            heavy_after = stats.get("applied_heavy", 0) + stats.get("applied_extreme", 0)
            if heavy_after > heavy_before:
                stats["heavy_on_head"] = stats.get("heavy_on_head", 0) + 1
        if new_text != text:
            out = dict(msg)
            out["content"] = new_text
            compressed.append(out)
        else:
            compressed.append(msg)
    return compressed, tokens_before, tokens_after, by_type, is_looping


def _run_compress_graduated(
    processor: Any, text: str, age_ratio: float
) -> tuple[str, str]:
    """Returns (compressed_text, tier_name)."""
    fn = getattr(processor, "compress_graduated", None)
    if callable(fn):
        try:
            result = fn(text, age_ratio)
            if isinstance(result, tuple):
                return result[0], str(result[1])
            if isinstance(result, str):
                return result, "medium"
        except Exception:
            pass
    return text, "full"


def _run_detect(engine: Any, source: str, prompt: str) -> Any:
    fn = getattr(engine, "detect", None)
    if not callable(fn):
        return {"tier": None}
    try:
        return fn(source=source, prompt=prompt)
    except TypeError:
        try:
            return fn(source, prompt)
        except TypeError:
            return fn(prompt)


def _jsonable(obj: Any) -> Any:
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    for method in ("to_dict", "model_dump", "dict"):
        fn = getattr(obj, method, None)
        if callable(fn):
            try:
                return _jsonable(fn())
            except Exception:
                pass
    if hasattr(obj, "__dict__"):
        return {k: _jsonable(v) for k, v in vars(obj).items() if not k.startswith("_")}
    return str(obj)


def _model_payload(provider_name: str, model: ModelConfig) -> dict:
    return {
        "id": model.model_id,
        "display_name": model.display_name,
        "provider": provider_name,
        "tier": model.tier,
        "supports_tools": model.supports_tools,
        "supports_json_mode": model.supports_json_mode,
        "max_context_tokens": model.max_context_tokens,
        "cost_per_1k_input": model.cost_per_1k_input,
        "cost_per_1k_output": model.cost_per_1k_output,
    }


def _models_list_payload(config: LoomConfig) -> dict:
    models = []
    for provider in config.providers:
        for model in provider.models:
            models.append(_model_payload(provider.name, model))
    return {"object": "list", "data": models}


def _sanitized_config(config: LoomConfig) -> dict:
    return {
        "server": {
            "host": config.server.host,
            "port": config.server.port,
            "log_level": config.server.log_level,
            "log_format": config.server.log_format,
            "log_destination": config.server.log_destination,
            "log_file": config.server.log_file,
            "display_timezone": config.server.display_timezone,
        },
        "providers": [
            {
                "name": p.name,
                "api_base": p.api_base,
                "models": [m.model_id for m in p.models],
            }
            for p in config.providers
        ],
        "sources": {
            name: {
                "minimum_tier": s.minimum_tier,
                "requires_tools": s.requires_tools,
                "allowed_providers": s.allowed_providers,
                "budget_tier": s.budget_tier,
                "pinned_model": s.pinned_model,
                "compression_tier": s.compression_tier,
                "per_turn_routing": s.per_turn_routing,
                "eligible_models": s.eligible_models,
            }
            for name, s in config.sources.items()
        },
        "routing": {
            "default_determinism_target": config.routing.default_determinism_target,
            "min_empirical_runs": config.routing.min_empirical_runs,
        },
        "compression": {
            "enabled": config.compression.enabled,
            "default_tier": config.compression.default_tier,
            "tool_results": config.compression.tool_results,
            "tool_result_protect_window": config.compression.tool_result_protect_window,
            "loop_detected_protect_multiplier": config.compression.loop_detected_protect_multiplier,
            "image_offload_budget_bytes": config.compression.image_offload_budget_bytes,
            "llm_prose": config.compression.llm_prose,
            "llm_url": config.compression.llm_url,
            "llm_model": config.compression.llm_model,
            "llm_timeout_seconds": config.compression.llm_timeout_seconds,
            "variant_store": config.compression.variant_store,
        },
    }


# Module-level ASGI app for ``uvicorn loom.gateway.app:app``.
app = create_app()
