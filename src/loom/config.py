"""Configuration models and loader for Loom.

Config is read from a YAML file (``loom.yaml`` by default) into a tree of Pydantic
models. The resolution order for :meth:`LoomConfig.load` is:

1. ``$LOOM_CONFIG`` if set
2. ``./loom.yaml``
3. ``/etc/loom/loom.yaml``

If no file is found, a default :class:`LoomConfig` is returned so the gateway can still
start (with an empty provider list).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import BaseModel, Field

from loom.pricing import ModelPrice


class ModelConfig(BaseModel):
    model_id: str
    display_name: str = ""
    tier: str = "economy"
    supports_tools: bool = False
    supports_json_mode: bool = False
    max_context_tokens: int = 8192
    cost_per_1k_input: float = 0.0
    cost_per_1k_output: float = 0.0
    # Default OpenAI-passthrough params merged into every request for this
    # model (e.g. chat_template_kwargs). Request-supplied values win.
    extra_params: dict[str, Any] = Field(default_factory=dict)


class ProviderConfig(BaseModel):
    name: str
    api_base: str
    models: list[ModelConfig] = Field(default_factory=list)
    # Concurrency budget for this provider's upstream endpoint (host:port).
    # None = unlimited (cloud APIs). Providers on the same box share one budget;
    # each separate box is limited separately. See loom/gateway/endpoint_limits.py.
    max_concurrency: Optional[int] = None
    queue_timeout_seconds: float = 30.0
    # Requests-per-minute budget (sliding 60 s window) for the same endpoint.
    # None = no rate limit. Shared like max_concurrency; lowest non-null wins.
    max_requests_per_minute: Optional[int] = None

    def get_model(self, model_id: str) -> Optional[ModelConfig]:
        for model in self.models:
            if model.model_id == model_id or model.display_name == model_id:
                return model
        return None


class SourcePolicy(BaseModel):
    minimum_tier: str = "economy"
    requires_tools: bool = False
    allowed_providers: list[str] = Field(
        default_factory=lambda: ["anthropic", "openai"]
    )
    budget_tier: Optional[str] = None
    pinned_model: Optional[str] = None
    compression_tier: Optional[str] = None
    per_turn_routing: bool = False
    # Explicit allow-list of model_ids this source may route to. Empty list
    # (the default) means no restriction — all tier/provider-eligible models
    # remain candidates, matching pre-existing behavior.
    eligible_models: list[str] = Field(default_factory=list)


class RoutingConfig(BaseModel):
    default_determinism_target: float = 0.7
    min_empirical_runs: int = 10
    routing_table_path: str = ""
    reroute_enabled: bool = True
    programmatic_search_enabled: bool = True
    search_sources: dict[str, str] = Field(default_factory=dict)
    # Feed DetectionEngine's tier estimate into routing as a minimum_tier
    # floor (never overrides an explicit client model or a source pin —
    # both short-circuit before the routing engine runs). Off by default:
    # detection has been diagnostic-only in production until now, and
    # enabling this changes real model spend.
    detection_routing_enabled: bool = False
    # Only raise the floor when the detector clears this confidence — a
    # shaky tier bump is not worth its extra cost.
    detection_routing_min_confidence: float = 0.5


class CompressionConfig(BaseModel):
    enabled: bool = True
    default_tier: str = "medium"
    # Compress text inside tool_result blocks (block structure is always
    # preserved; tool_use inputs are never touched).
    tool_results: bool = True
    # Optional LLM prose compression (OFF by default — the default pipeline
    # is fully local/extractive with no model calls). When enabled, prose
    # content is summarized via a local Ollama (or OpenAI-compatible)
    # endpoint, falling back to extractive compression on any error.
    llm_prose: bool = False
    llm_url: str = "http://localhost:11434"
    llm_model: str = "qwen2.5:7b"
    llm_timeout_seconds: float = 30.0
    # Loopback llm_url targets are always allowed. Non-loopback private/LAN
    # addresses (e.g. an Ollama box on 192.168.x) require this opt-in so a
    # runtime config change can't turn the gateway into an SSRF proxy for
    # internal networks or cloud metadata services.
    allow_private_llm_url: bool = False
    # Optional compressed-variant store: preserves pre-compression originals
    # for pointer resolution and enables relevance-aware compression.
    # "" (off) | "age" (Postgres AGE extension) | "neo4j" (standalone Neo4j)
    variant_store: str = ""
    # AGE backend: reuses the Postgres instance from storage.postgres_dsn.
    # Override with age_dsn or env LOOM_AGE_DSN if different.
    age_dsn: str = ""
    neo4j_uri: str = ""
    neo4j_user: str = ""
    neo4j_password: str = ""
    neo4j_database: str = "neo4j"
    tool_result_protect_window: int = 6
    loop_detected_protect_multiplier: int = 3
    # Top-level image blocks (outside the protect window) larger than this
    # many decoded bytes are replaced with a text placeholder instead of
    # being forwarded — 0 (default) disables offload and preserves prior
    # behavior (images always pass through untouched).
    image_offload_budget_bytes: int = 0
    # Leading messages (founding task framing) never compressed.
    head_protect_window: int = 1
    # Turn-aware recency protection: everything from the Nth-most-recent
    # genuine user prompt (a user message with text and no tool_result) on is
    # never compressed, so one prompt followed by many tool calls keeps all of
    # its results. 0 disables it (only tool_result_protect_window applies).
    protect_user_turns: int = 0
    # Cap on how many trailing messages turn protection may shield, so one
    # very long agentic turn can't switch compression off entirely.
    protect_turn_max_messages: int = 40
    # Heavy tier (age_ratio >= 0.7) normally replaces content with a status
    # stub. Below this token estimate the stub saves little and destroys
    # small-but-load-bearing content, so compress_light is used instead.
    min_tokens_to_evict: int = 250


class StorageConfig(BaseModel):
    backend: str = "sqlite"
    database_path: str = "loom.db"
    postgres_dsn: str = ""


class RateLimitSinkConfig(BaseModel):
    """Optional Postgres sink for upstream Anthropic rate-limit headers.

    Off by default. The DSN is never stored in config: ``dsn_env`` names the
    environment variable that holds it.
    """

    enabled: bool = False
    dsn_env: str = "LOOM_RATELIMIT_SINK_DSN"
    table: str = "api_headers"
    source: str = "loom-oss"
    queue_size: int = 1000
    # Also write the credential type to a dedicated ``auth_type`` column. Off by
    # default: the live table has no such column, so the type rides inside
    # ``raw_headers`` ("x-loom-auth-type") instead. Needs
    # ALTER TABLE <table> ADD COLUMN auth_type text;
    auth_type_column: bool = False
    # Also write the reply summary (turn/hop index, block types, tool names,
    # thinking size, prefix-mismatch fields) to dedicated columns. Off by
    # default: without it they ride inside ``raw_headers`` ("x-loom-reply").
    # Columns are listed in docs/homelab-deploy.md.
    reply_columns: bool = False


class RequestTagsConfig(BaseModel):
    """Capture selected request headers as per-request tags (off by default).

    ``headers`` maps an incoming header name to the tag name it becomes.
    Credential-bearing headers (authorization, x-api-key, cookie, anything
    whose name contains key/token/secret/auth) are never captured, even if
    listed here. Tag names: lowercase letters, digits, ``_ . -``, max 32 chars.
    """

    enabled: bool = False
    headers: dict[str, str] = Field(default_factory=dict)
    max_value_length: int = 128
    max_tags: int = 8


class ObservabilityConfig(BaseModel):
    audit_log_path: str = "logs/audit.jsonl"
    metrics_log_path: str = "logs/metrics.jsonl"
    content_log_path: str = "logs/content.jsonl"
    # Size-based rotation for the JSONL logs; 0 disables. audit/metrics share
    # log_*; content.jsonl (full prompt bodies, GBs/day) has its own limits.
    log_max_bytes: int = 100_000_000
    log_backup_count: int = 5
    content_log_max_bytes: int = 10_000_000_000
    content_log_backup_count: int = 3
    ratelimit_sink: RateLimitSinkConfig = Field(default_factory=RateLimitSinkConfig)


class LayaShadowConfig(BaseModel):
    """Optional shadow-mode ML classifier, compared against DetectionEngine.

    Off by default. When enabled, every ``/v1/detect`` call (and, passively,
    real ``/v1/chat/completions`` traffic) fires a non-blocking HTTP call to
    a standalone laya sidecar service (``services/laya-sidecar/`` in this
    repo) running the convaiinnovations/laya prompt classifier. laya itself
    is never imported or loaded in the gateway process — a multi-GB
    torch/CUDA model has no business being tied to every gateway restart.
    The sidecar's prediction is logged next to the rule-based one for
    comparison but never changes the tier returned to the caller. See
    ``src/loom/detection/laya_shadow.py``.
    """

    enabled: bool = False
    url: str = "http://localhost:8091"
    # Which sidecar-resident checkpoint to request. "base" is the one
    # benchmarked for tier classification (0.929 vs 0.714 for
    # typed-decisions); see the implementation plan.
    checkpoint: str = "base"
    timeout_seconds: float = 2.0
    # Loopback url targets are always allowed. Non-loopback private/LAN
    # addresses (e.g. a sidecar on 192.168.x) require this opt-in so a
    # config change can't turn the gateway into an SSRF proxy for internal
    # networks — mirrors compression.allow_private_llm_url.
    allow_private_url: bool = False
    # Fraction of eligible calls to also shadow through laya (cost control).
    sample_rate: float = 1.0
    # Only shadow requests whose source is listed. None = all sources.
    sources: Optional[list[str]] = None
    # Prompts longer than this (chars) are skipped: the rule engine's
    # length-based escalation is already reliable there, and laya's
    # benchmarked value is specifically on short prompts.
    max_prompt_chars: int = 4000
    # In-memory cache of prompt-hash -> laya result, so a repeated prompt
    # only calls the sidecar once. 0 disables caching.
    cache_size: int = 512
    log_path: str = "logs/laya_shadow.jsonl"


class ScannerConfig(BaseModel):
    enabled: bool = False
    sanitize_logs: bool = True
    content_logging: str = "off"
    streaming_mode: str = "buffer"
    log_detections: bool = True
    rules_path: str = ""
    skip_providers: list[str] = Field(default_factory=list)
    skip_models: list[str] = Field(default_factory=list)
    model_tags: dict[str, list[str]] = Field(default_factory=dict)
    trusted_tags: list[str] = Field(default_factory=list)


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 4000
    log_level: str = "info"
    log_format: str = "plain"
    log_destination: str = "stderr"
    log_file: str = "logs/loom.log"
    display_timezone: str = "UTC"
    # CORS is same-origin only by default (empty list) since the dashboard is
    # served by the gateway itself. Credentials are only ever sent when
    # explicit origins are configured — never combined with a wildcard.
    cors_origins: list[str] = Field(default_factory=list)
    rate_limit_requests: int = 200
    rate_limit_window_seconds: int = 60
    # When enabled, requests bearing an Anthropic OAuth token (sk-ant-oat*)
    # bypass gateway key auth; the token is forwarded and validated upstream.
    oauth_passthrough: bool = False


class SystemOneUpstream(BaseModel):
    name: str
    api_base: str
    # Shell-style patterns matched against the request's ``model``.
    models: list[str] = Field(default_factory=list)
    # USD per million input tokens. Output is free.
    input_price_per_1m: float = 0.0
    timeout_seconds: float = 60.0


class SystemOneConfig(BaseModel):
    """Upstreams for ``POST /v1/systemone``. Loom stores no keys for them."""

    upstreams: list[SystemOneUpstream] = Field(
        default_factory=lambda: [
            SystemOneUpstream(
                name="typesafe",
                api_base="https://api.typesafe.ai",
                models=["jev-*"],
                input_price_per_1m=0.042,
            )
        ]
    )


class LoomConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    providers: list[ProviderConfig] = Field(default_factory=list)
    sources: dict[str, SourcePolicy] = Field(default_factory=dict)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    compression: CompressionConfig = Field(default_factory=CompressionConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    observability: ObservabilityConfig = Field(default_factory=ObservabilityConfig)
    scanner: ScannerConfig = Field(default_factory=ScannerConfig)
    laya_shadow: LayaShadowConfig = Field(default_factory=LayaShadowConfig)
    request_tags: RequestTagsConfig = Field(default_factory=RequestTagsConfig)
    # Cost-estimate prices (USD per 1K tokens) by model id. Adds to or
    # overrides the built-in table in loom/pricing.py. Not used for routing.
    pricing: dict[str, ModelPrice] = Field(default_factory=dict)
    systemone: SystemOneConfig = Field(default_factory=SystemOneConfig)

    # ------------------------------------------------------------------ loaders
    @classmethod
    def from_yaml(cls, path: str | os.PathLike[str]) -> "LoomConfig":
        with open(path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        config = cls.model_validate(data)
        config._apply_env_overrides()
        from loom import pricing

        pricing.set_overrides(config.pricing)
        return config

    @classmethod
    def load(cls) -> "LoomConfig":
        candidates: list[Path] = []
        env_path = os.environ.get("LOOM_CONFIG")
        if env_path:
            candidates.append(Path(env_path))
        candidates.append(Path("loom.yaml"))
        candidates.append(Path("/etc/loom/loom.yaml"))

        for candidate in candidates:
            if candidate.is_file():
                return cls.from_yaml(candidate)

        config = cls()
        config._apply_env_overrides()
        return config

    def _apply_env_overrides(self) -> None:
        """Apply a small set of LOOM_* environment overrides for server settings."""
        host = os.environ.get("LOOM_SERVER_HOST")
        if host:
            self.server.host = host
        port = os.environ.get("LOOM_SERVER_PORT")
        if port:
            try:
                self.server.port = int(port)
            except ValueError:
                pass
        log_level = os.environ.get("LOOM_SERVER_LOG_LEVEL")
        if log_level:
            self.server.log_level = log_level
        oauth_passthrough = os.environ.get("LOOM_OAUTH_PASSTHROUGH")
        if oauth_passthrough:
            self.server.oauth_passthrough = oauth_passthrough.lower() in (
                "1", "true", "yes", "on",
            )
        db_path = os.environ.get("LOOM_STORAGE_DATABASE_PATH")
        if db_path:
            self.storage.database_path = db_path
        backend = os.environ.get("LOOM_STORAGE_BACKEND")
        if backend:
            self.storage.backend = backend
        pg_dsn = os.environ.get("LOOM_POSTGRES_DSN")
        if pg_dsn:
            self.storage.postgres_dsn = pg_dsn
        age_dsn = os.environ.get("LOOM_AGE_DSN")
        if age_dsn:
            self.compression.age_dsn = age_dsn
            if not self.compression.variant_store:
                self.compression.variant_store = "age"
        elif (
            not self.compression.age_dsn
            and self.compression.variant_store == "age"
        ):
            self.compression.age_dsn = self.storage.postgres_dsn
        neo4j_uri = os.environ.get("LOOM_NEO4J_URI")
        if neo4j_uri:
            self.compression.neo4j_uri = neo4j_uri
            if not self.compression.variant_store:
                self.compression.variant_store = "neo4j"
        neo4j_user = os.environ.get("LOOM_NEO4J_USER")
        if neo4j_user:
            self.compression.neo4j_user = neo4j_user
        neo4j_password = os.environ.get("LOOM_NEO4J_PASSWORD")
        if neo4j_password:
            self.compression.neo4j_password = neo4j_password

    # ------------------------------------------------------------------ accessors
    def get_provider(self, name: str) -> Optional[ProviderConfig]:
        for provider in self.providers:
            if provider.name == name:
                return provider
        return None

    def get_source_policy(self, source: str) -> SourcePolicy:
        if source in self.sources:
            return self.sources[source]
        if "default" in self.sources:
            return self.sources["default"]
        return SourcePolicy()
