"""Postgres storage backend for Loom.

Drop-in replacement for the SQLite :class:`LoomStorage` backend. Uses
``psycopg`` (v3) with ``autocommit=True`` and thread-safe connection management.
Tables are created on first use and migrate idempotently.

Requires ``psycopg[binary]`` (not included in core dependencies).
"""

from __future__ import annotations

import json
from loom.logging_setup import get_logger
import threading
import time
from typing import Any, Optional

logger = get_logger("loom.storage.postgres")

import hashlib
import secrets

from loom.observability.request_tags import (
    aggregate_by_tag,
    parse_tag_filter,
    parse_tags_json,
    tag_like_pattern,
)

SCHEMA_VERSION = 23


class PostgresStorage:
    """Postgres storage backend implementing the same interface as LoomStorage."""

    def __init__(self, dsn: str = "postgresql://localhost:5432/loom") -> None:
        self.dsn = dsn
        self._conn = None
        self._conn_lock = threading.Lock()
        self._table_created = False

    # ------------------------------------------------------------------ lifecycle
    def _get_conn(self):
        with self._conn_lock:
            if self._conn is None or self._conn.closed:
                import psycopg

                self._conn = psycopg.connect(self.dsn, autocommit=True)
            return self._conn

    def connect(self) -> None:
        self._get_conn()
        self._create_tables()
        self.migrate()

    def close(self) -> None:
        with self._conn_lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @property
    def conn(self):
        c = self._get_conn()
        if not self._table_created:
            self._create_tables()
            self.migrate()
        return c

    # ------------------------------------------------------------------ schema
    def _create_tables(self) -> None:
        conn = self._get_conn()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS routing_decisions (
                id SERIAL PRIMARY KEY,
                timestamp DOUBLE PRECISION NOT NULL,
                request_id TEXT,
                source TEXT,
                task_type TEXT,
                model_recommended TEXT,
                model_used TEXT,
                routing_reason TEXT,
                determinism_score DOUBLE PRECISION,
                alternatives_json TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS metrics (
                id SERIAL PRIMARY KEY,
                timestamp DOUBLE PRECISION NOT NULL,
                request_id TEXT,
                model TEXT,
                requested_model TEXT,
                provider TEXT,
                task_type TEXT,
                tokens_in INTEGER,
                tokens_out INTEGER,
                latency_ms DOUBLE PRECISION,
                cost_estimate DOUBLE PRECISION,
                compressed INTEGER,
                compression_ratio DOUBLE PRECISION,
                message_count INTEGER DEFAULT 0,
                source TEXT,
                status_code INTEGER DEFAULT 200
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                id SERIAL PRIMARY KEY,
                session_id TEXT UNIQUE,
                started_at DOUBLE PRECISION,
                ended_at DOUBLE PRECISION,
                request_count INTEGER DEFAULT 0,
                total_tokens INTEGER DEFAULT 0,
                total_cost DOUBLE PRECISION DEFAULT 0.0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS compression_cache (
                id SERIAL PRIMARY KEY,
                content_hash TEXT,
                age_ratio DOUBLE PRECISION,
                compressed_text TEXT,
                tier TEXT,
                tokens_before INTEGER,
                tokens_after INTEGER,
                created_at DOUBLE PRECISION,
                hits INTEGER DEFAULT 0,
                expires_at TIMESTAMPTZ DEFAULT NOW() + INTERVAL '7 days'
            )
        """)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_compression_hash ON compression_cache (content_hash)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS content_importance (
                content_hash TEXT PRIMARY KEY,
                source TEXT,
                hit_count INTEGER DEFAULT 1,
                last_seen DOUBLE PRECISION NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_metrics_timestamp ON metrics (timestamp)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_routing_timestamp ON routing_decisions (timestamp)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_metrics_request_id ON metrics (request_id)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rate_limits (
                id SERIAL PRIMARY KEY,
                timestamp DOUBLE PRECISION NOT NULL,
                request_id TEXT,
                provider TEXT NOT NULL,
                model TEXT,
                requests_limit INTEGER,
                requests_remaining INTEGER,
                tokens_limit INTEGER,
                tokens_remaining INTEGER,
                input_tokens_limit INTEGER,
                input_tokens_remaining INTEGER,
                output_tokens_limit INTEGER,
                output_tokens_remaining INTEGER,
                tokens_utilization DOUBLE PRECISION,
                input_tokens_utilization DOUBLE PRECISION,
                output_tokens_utilization DOUBLE PRECISION
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_rate_limits_timestamp ON rate_limits (timestamp)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_rate_limits_provider ON rate_limits (provider, timestamp)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_version (
                version INTEGER PRIMARY KEY,
                applied_at DOUBLE PRECISION
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gateway_keys (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                key_hash TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL,
                last_used_at DOUBLE PRECISION,
                enabled BOOLEAN DEFAULT TRUE
            )
        """)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_gateway_keys_hash "
            "ON gateway_keys (key_hash)"
        )
        self._table_created = True

    def migrate(self) -> None:
        conn = self.conn
        row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        current = row[0] if row and row[0] is not None else 0

        if current < 2:
            for col, typ in [
                ("requested_model", "TEXT"),
                ("task_type", "TEXT"),
                ("message_count", "INTEGER DEFAULT 0"),
                ("source", "TEXT"),
            ]:
                try:
                    conn.execute(f"ALTER TABLE metrics ADD COLUMN IF NOT EXISTS {col} {typ}")
                except Exception:
                    pass

        if current < 3:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS content_importance (
                    content_hash TEXT PRIMARY KEY,
                    source TEXT,
                    hit_count INTEGER DEFAULT 1,
                    last_seen DOUBLE PRECISION NOT NULL,
                    created_at DOUBLE PRECISION NOT NULL
                )
            """)

        if current < 4:
            conn.execute(
                "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS source TEXT"
            )

        if current < 5:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS rate_limits (
                    id SERIAL PRIMARY KEY,
                    timestamp DOUBLE PRECISION NOT NULL,
                    request_id TEXT,
                    provider TEXT NOT NULL,
                    model TEXT,
                    requests_limit INTEGER,
                    requests_remaining INTEGER,
                    tokens_limit INTEGER,
                    tokens_remaining INTEGER,
                    input_tokens_limit INTEGER,
                    input_tokens_remaining INTEGER,
                    output_tokens_limit INTEGER,
                    output_tokens_remaining INTEGER,
                    tokens_utilization DOUBLE PRECISION,
                    input_tokens_utilization DOUBLE PRECISION,
                    output_tokens_utilization DOUBLE PRECISION
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rate_limits_timestamp "
                "ON rate_limits (timestamp)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rate_limits_provider "
                "ON rate_limits (provider, timestamp)"
            )

        if current < 6:
            # Multi-signal session fingerprinting: add metadata columns to sessions.
            for col in ['client_type', 'user_id', 'api_key_suffix', 'system_hash']:
                try:
                    conn.execute(f"ALTER TABLE sessions ADD COLUMN IF NOT EXISTS {col} TEXT")
                except Exception:
                    pass

        if current < 7:
            conn.execute(
                "ALTER TABLE metrics ADD COLUMN IF NOT EXISTS "
                "tokens_saved INTEGER DEFAULT 0"
            )

        if current < 8:
            conn.execute("ALTER TABLE metrics ADD COLUMN IF NOT EXISTS session_id TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_metrics_session_id ON metrics (session_id)")

        if current < 9:
            conn.execute(
                "ALTER TABLE metrics ADD COLUMN IF NOT EXISTS "
                "status_code INTEGER DEFAULT 200"
            )

        if current < 10:
            # Cache-aware cost analytics: prompt-cache split + Claude Code skill tag.
            conn.execute(
                "ALTER TABLE metrics ADD COLUMN IF NOT EXISTS "
                "cache_read_tokens BIGINT DEFAULT 0"
            )
            conn.execute(
                "ALTER TABLE metrics ADD COLUMN IF NOT EXISTS "
                "cache_creation_tokens BIGINT DEFAULT 0"
            )
            conn.execute("ALTER TABLE metrics ADD COLUMN IF NOT EXISTS skill TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_metrics_skill ON metrics (skill)")

        if current < 11:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS gateway_keys (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    key_hash TEXT NOT NULL,
                    key_prefix TEXT NOT NULL,
                    created_at DOUBLE PRECISION NOT NULL,
                    last_used_at DOUBLE PRECISION,
                    enabled BOOLEAN DEFAULT TRUE
                )
            """)
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_gateway_keys_hash "
                "ON gateway_keys (key_hash)"
            )

        if current < 13:
            # Compression analytics: persist the resolved compression tier.
            # (v12 was SQLite-only cache-column parity; skipped here.)
            conn.execute("ALTER TABLE metrics ADD COLUMN IF NOT EXISTS tier TEXT")

        if current < 14:
            # Compression observability: per-stage skip/apply reason counters
            # (JSON text), attributed per request.
            conn.execute("ALTER TABLE metrics ADD COLUMN IF NOT EXISTS skip_reasons TEXT")

        if current < 15:
            # Compression analytics: persist per-request token counts and a
            # per-block-type breakdown so windowed analytics (/api/metrics/
            # compression) can reproduce what the in-process health rollup
            # shows, instead of that data only existing for the gateway's
            # current process lifetime.
            conn.execute("ALTER TABLE metrics ADD COLUMN IF NOT EXISTS tokens_before INTEGER DEFAULT 0")
            conn.execute("ALTER TABLE metrics ADD COLUMN IF NOT EXISTS tokens_after INTEGER DEFAULT 0")
            conn.execute("ALTER TABLE metrics ADD COLUMN IF NOT EXISTS by_block_type TEXT")

        if current < 16:
            # Human-readable session name, derived from the first user message.
            # Set once at session creation and never overwritten (see touch_session).
            conn.execute("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS session_name TEXT")

        if current < 17:
            # Request tags (JSON text on metrics) and rate-limit split by
            # credential type: auth_type plus the unified 5h/7d windows.
            conn.execute("ALTER TABLE metrics ADD COLUMN IF NOT EXISTS tags TEXT")
            for col, typ in (
                ("auth_type", "TEXT"),
                ("util_5h", "DOUBLE PRECISION"),
                ("util_7d", "DOUBLE PRECISION"),
                ("status_5h", "TEXT"),
                ("status_7d", "TEXT"),
                ("unified_status", "TEXT"),
                ("retry_after", "TEXT"),
            ):
                conn.execute(f"ALTER TABLE rate_limits ADD COLUMN IF NOT EXISTS {col} {typ}")

        if current < 18:
            # Conversation position + reply summary per request (issue #168):
            # turn_index = human prompts so far, hop_index = model replies since
            # the last prompt. Same counting compression uses (turn_shape).
            for col, typ in (
                ("turn_index", "INTEGER"),
                ("hop_index", "INTEGER"),
                ("tool_calls_this_turn", "INTEGER"),
                ("stop_reason", "TEXT"),
                ("tool_names", "TEXT"),
            ):
                conn.execute(f"ALTER TABLE metrics ADD COLUMN IF NOT EXISTS {col} {typ}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_metrics_session_turn "
                "ON metrics (session_id, turn_index, hop_index)"
            )

        if current < 19:
            # Content-free action label per tool call (comma list parallel to
            # tool_names) plus a table of unmatched command signatures, so rules
            # can be written from what the labels miss.
            conn.execute("ALTER TABLE metrics ADD COLUMN IF NOT EXISTS tool_actions TEXT")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS action_signatures ("
                "signature TEXT NOT NULL, tool TEXT NOT NULL, "
                "count INTEGER NOT NULL DEFAULT 0, "
                "first_seen DOUBLE PRECISION NOT NULL, last_seen DOUBLE PRECISION NOT NULL, "
                "sample_label TEXT, PRIMARY KEY (signature, tool))"
            )

        if current < 20:
            # Revisioned classification rules (API-first; seeded from default_actions.yaml).
            conn.execute(
                "CREATE TABLE IF NOT EXISTS classification_rules ("
                "revision INTEGER PRIMARY KEY, rules_json TEXT NOT NULL, "
                "actor TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL)"
            )

        if current < 21:
            # Shadow-rule evaluation counters (promotion gate input).
            conn.execute(
                "CREATE TABLE IF NOT EXISTS shadow_rule_stats ("
                "rule_id TEXT PRIMARY KEY, hits BIGINT NOT NULL DEFAULT 0, "
                "overlap_hits BIGINT NOT NULL DEFAULT 0, "
                "first_seen DOUBLE PRECISION NOT NULL, last_seen DOUBLE PRECISION NOT NULL)"
            )

        if current < 22:
            # Credential type per request (oauth / api_key) for the metric builder.
            conn.execute("ALTER TABLE metrics ADD COLUMN IF NOT EXISTS auth_type TEXT")

        if current < 23:
            # Revisioned System One upstreams (seeded from loom.yaml).
            conn.execute(
                "CREATE TABLE IF NOT EXISTS systemone_upstreams ("
                "revision INTEGER PRIMARY KEY, upstreams_json TEXT NOT NULL, "
                "actor TEXT NOT NULL, created_at DOUBLE PRECISION NOT NULL)"
            )

        if current < SCHEMA_VERSION:
            conn.execute(
                "INSERT INTO schema_version (version, applied_at) VALUES (%s, %s) "
                "ON CONFLICT (version) DO UPDATE SET applied_at = EXCLUDED.applied_at",
                (SCHEMA_VERSION, time.time()),
            )

    # ------------------------------------------------------------------ writes
    def record_routing_decision(
        self,
        request_id: str,
        source: str,
        task_type: str,
        model: str,
        reason: str,
        model_recommended: Optional[str] = None,
        determinism_score: Optional[float] = None,
        alternatives: Optional[list[Any]] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO routing_decisions (
                timestamp, request_id, source, task_type,
                model_recommended, model_used, routing_reason,
                determinism_score, alternatives_json
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                time.time(),
                request_id,
                source,
                task_type,
                model_recommended if model_recommended is not None else model,
                model,
                reason,
                determinism_score,
                json.dumps(alternatives) if alternatives is not None else None,
            ),
        )

    def record_action_signatures(self, signatures: list) -> None:
        """Upsert (tool, label, signature) triples whose label ends in ``.other``."""
        now = time.time()
        for tool, label, sig in signatures or []:
            if not str(label).endswith(".other") or not sig:
                continue
            self.conn.execute(
                "INSERT INTO action_signatures "
                "(signature, tool, count, first_seen, last_seen, sample_label) "
                "VALUES (%s, %s, 1, %s, %s, %s) "
                "ON CONFLICT (signature, tool) DO UPDATE SET "
                "count = action_signatures.count + 1, last_seen = EXCLUDED.last_seen",
                (sig, tool, now, now, label),
            )

    def record_shadow_hits(self, hits: list) -> None:
        """Upsert shadow-rule hit counters from ``(rule_id, overlaps_active)`` pairs."""
        now = time.time()
        for rule_id, overlap in hits or []:
            self.conn.execute(
                "INSERT INTO shadow_rule_stats (rule_id, hits, overlap_hits, first_seen, last_seen) "
                "VALUES (%s, 1, %s, %s, %s) "
                "ON CONFLICT (rule_id) DO UPDATE SET "
                "hits = shadow_rule_stats.hits + 1, "
                "overlap_hits = shadow_rule_stats.overlap_hits + EXCLUDED.overlap_hits, "
                "last_seen = EXCLUDED.last_seen",
                (str(rule_id), 1 if overlap else 0, now, now),
            )

    def get_shadow_stats(self) -> dict:
        rows = self.conn.execute(
            "SELECT rule_id, hits, overlap_hits, first_seen, last_seen FROM shadow_rule_stats"
        ).fetchall()
        return {
            r[0]: {"hits": r[1], "overlaps": r[2], "first_seen": r[3], "last_seen": r[4]}
            for r in rows
        }

    def get_classification_rules(self) -> Optional[dict]:
        """Latest rule revision, or None when the table is empty."""
        row = self.conn.execute(
            "SELECT revision, rules_json, actor, created_at FROM classification_rules "
            "ORDER BY revision DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return {"revision": row[0], "rules": json.loads(row[1]), "actor": row[2], "created_at": row[3]}

    def put_classification_rules(self, rules: list, actor: str) -> dict:
        """Append a new revision (previous revisions are kept as history)."""
        now = time.time()
        row = self.conn.execute(
            "INSERT INTO classification_rules (revision, rules_json, actor, created_at) "
            "VALUES ((SELECT COALESCE(MAX(revision), 0) + 1 FROM classification_rules), %s, %s, %s) "
            "RETURNING revision",
            (json.dumps(rules), actor, now),
        ).fetchone()
        return {"revision": row[0], "rules": rules, "actor": actor, "created_at": now}

    def get_systemone_upstreams(self) -> Optional[dict]:
        """Latest upstream revision, or None when the table is empty."""
        row = self.conn.execute(
            "SELECT revision, upstreams_json, actor, created_at FROM systemone_upstreams "
            "ORDER BY revision DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return {"revision": row[0], "upstreams": json.loads(row[1]), "actor": row[2],
                "created_at": row[3]}

    def get_audit_facets(self) -> dict:
        """Distinct providers and models in the request log, for filter menus."""
        out = {}
        for key, column in (("providers", "provider"), ("models", "model")):
            rows = self.conn.execute(
                f"SELECT DISTINCT {column} FROM metrics WHERE {column} IS NOT NULL "
                f"AND {column} != '' ORDER BY {column} LIMIT 500"
            ).fetchall()
            out[key] = [r[0] for r in rows]
        return out

    def put_systemone_upstreams(self, upstreams: list, actor: str) -> dict:
        """Append a new revision (previous revisions are kept as history)."""
        now = time.time()
        row = self.conn.execute(
            "INSERT INTO systemone_upstreams (revision, upstreams_json, actor, created_at) "
            "VALUES ((SELECT COALESCE(MAX(revision), 0) + 1 FROM systemone_upstreams), %s, %s, %s) "
            "RETURNING revision",
            (json.dumps(upstreams), actor, now),
        ).fetchone()
        return {"revision": row[0], "upstreams": upstreams, "actor": actor, "created_at": now}

    def get_action_signatures(self, limit: int = 100) -> list[dict]:
        """Unmatched (``*.other``) signatures, most frequent first."""
        rows = self.conn.execute(
            "SELECT signature, tool, count, first_seen, last_seen FROM action_signatures "
            "ORDER BY count DESC, last_seen DESC LIMIT %s",
            (int(limit),),
        ).fetchall()
        return [
            {"signature": r[0], "tool": r[1], "count": r[2], "first_seen": r[3], "last_seen": r[4]}
            for r in rows
        ]

    def record_metrics(
        self,
        request_id: str,
        model: str,
        provider: str,
        tokens_in: int,
        tokens_out: int,
        latency_ms: float,
        cost: float,
        compressed: bool = False,
        compression_ratio: float = 1.0,
        requested_model: Optional[str] = None,
        task_type: Optional[str] = None,
        message_count: int = 0,
        source: Optional[str] = None,
        tokens_saved: int = 0,
        session_id: Optional[str] = None,
        status_code: int = 200,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        skill: Optional[str] = None,
        tier: Optional[str] = None,
        skip_reasons: Optional[str] = None,
        tokens_before: int = 0,
        tokens_after: int = 0,
        by_block_type: Optional[str] = None,
        tags: Optional[str] = None,
        turn_index: Optional[int] = None,
        hop_index: Optional[int] = None,
        tool_calls_this_turn: Optional[int] = None,
        stop_reason: Optional[str] = None,
        tool_names: Optional[str] = None,
        tool_actions: Optional[str] = None,
        auth_type: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO metrics (
                timestamp, request_id, model, requested_model, provider,
                task_type, tokens_in, tokens_out,
                latency_ms, cost_estimate, compressed, compression_ratio,
                message_count, source, tokens_saved, session_id,
                status_code, cache_read_tokens, cache_creation_tokens, skill,
                tier, skip_reasons, tokens_before, tokens_after, by_block_type, tags,
                turn_index, hop_index, tool_calls_this_turn, stop_reason, tool_names, tool_actions, auth_type
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                time.time(),
                request_id,
                model,
                requested_model,
                provider,
                task_type,
                tokens_in,
                tokens_out,
                latency_ms,
                cost,
                1 if compressed else 0,
                compression_ratio,
                message_count,
                source,
                tokens_saved,
                session_id,
                status_code,
                cache_read_tokens,
                cache_creation_tokens,
                skill,
                tier,
                skip_reasons,
                tokens_before,
                tokens_after,
                by_block_type,
                tags,
                turn_index,
                hop_index,
                tool_calls_this_turn,
                stop_reason,
                tool_names,
                tool_actions,
                auth_type,
            ),
        )

    def record_rate_limits(
        self,
        request_id: str,
        provider: str,
        model: Optional[str] = None,
        ratelimit: Optional[dict] = None,
        auth_type: Optional[str] = None,
    ) -> None:
        if not ratelimit:
            return
        self.conn.execute(
            """
            INSERT INTO rate_limits (
                timestamp, request_id, provider, model,
                requests_limit, requests_remaining,
                tokens_limit, tokens_remaining,
                input_tokens_limit, input_tokens_remaining,
                output_tokens_limit, output_tokens_remaining,
                tokens_utilization, input_tokens_utilization,
                output_tokens_utilization,
                auth_type, util_5h, util_7d, status_5h, status_7d,
                unified_status, retry_after
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                time.time(),
                request_id,
                provider,
                model,
                ratelimit.get("ratelimit_requests_limit"),
                ratelimit.get("ratelimit_requests_remaining"),
                ratelimit.get("ratelimit_tokens_limit"),
                ratelimit.get("ratelimit_tokens_remaining"),
                ratelimit.get("ratelimit_input_tokens_limit"),
                ratelimit.get("ratelimit_input_tokens_remaining"),
                ratelimit.get("ratelimit_output_tokens_limit"),
                ratelimit.get("ratelimit_output_tokens_remaining"),
                ratelimit.get("ratelimit_tokens_utilization"),
                ratelimit.get("ratelimit_input_tokens_utilization"),
                ratelimit.get("ratelimit_output_tokens_utilization"),
                auth_type,
                ratelimit.get("ratelimit_unified_5h_utilization"),
                ratelimit.get("ratelimit_unified_7d_utilization"),
                ratelimit.get("ratelimit_unified_5h_status"),
                ratelimit.get("ratelimit_unified_7d_status"),
                ratelimit.get("ratelimit_unified_status"),
                ratelimit.get("ratelimit_retry_after"),
            ),
        )

    # ------------------------------------------------------ content importance
    def record_content_importance(self, content_hash: str, source: str = "request") -> None:
        now = time.time()
        self.conn.execute(
            """
            INSERT INTO content_importance (content_hash, source, hit_count, last_seen, created_at)
            VALUES (%s, %s, 1, %s, %s)
            ON CONFLICT (content_hash) DO UPDATE SET
                hit_count = content_importance.hit_count + 1,
                last_seen = %s
            """,
            (content_hash, source, now, now, now),
        )

    def get_content_importance(self, content_hashes: list[str]) -> dict[str, float]:
        if not content_hashes:
            return {}
        placeholders = ",".join("%s" for _ in content_hashes)
        rows = self.conn.execute(
            f"""
            SELECT content_hash, hit_count, last_seen, created_at
            FROM content_importance
            WHERE content_hash IN ({placeholders})
            """,
            content_hashes,
        ).fetchall()
        scores: dict[str, float] = {}
        now = time.time()
        for row in rows:
            age_hours = (now - row[2]) / 3600
            hits = row[1]
            if age_hours > 168:
                score = 0.3
            elif hits >= 3:
                score = 0.9
            elif hits >= 2:
                score = 0.75
            else:
                score = 0.6
            scores[row[0]] = score
        return scores

    def cleanup_stale_importance(self, max_age_hours: int = 168) -> int:
        cutoff = time.time() - max_age_hours * 3600
        result = self.conn.execute(
            "DELETE FROM content_importance WHERE last_seen < %s", (cutoff,)
        )
        return result.rowcount

    # ------------------------------------------------------------------ reads
    def get_compression_summary(self, days: int = 30, hours: int | None = None) -> dict:
        """Compression-performance aggregates for /api/metrics/compression.

        Mirrors the SQLite backend: fetch the window's per-request rows and
        delegate to the shared _summarize_compression helper.
        """
        from loom.storage.base import _summarize_compression

        # ``hours`` (when given) wins over ``days`` so sub-day windows are
        # exact instead of rounding up to a whole day.
        since = time.time() - (hours * 3600 if hours else days * 86400)
        rows = self.conn.execute(
            """
            SELECT compressed, compression_ratio, tokens_saved, tier,
                   model, source, timestamp, skip_reasons,
                   tokens_before, tokens_after, by_block_type, session_id
            FROM metrics WHERE timestamp >= %s
            """,
            (since,),
        ).fetchall()
        records = [
            {
                "compressed": bool(r[0]),
                "compression_ratio": r[1],
                "tokens_saved": r[2] or 0,
                "tier": r[3],
                "model": r[4] or "unknown",
                "source": r[5] or "unknown",
                "timestamp": r[6],
                "skip_reasons": r[7],
                "tokens_before": r[8] or 0,
                "tokens_after": r[9] or 0,
                "by_block_type": r[10],
                "session_id": r[11],
            }
            for r in rows
        ]
        return _summarize_compression(records, days, hours)

    def get_routing_decisions(self, hours: int = 24, limit: int = 200) -> dict:
        since = time.time() - hours * 3600
        rows = self.conn.execute(
            """
            SELECT timestamp, request_id, source, task_type,
                   model_recommended, model_used, routing_reason,
                   determinism_score, alternatives_json
            FROM routing_decisions
            WHERE timestamp >= %s
            ORDER BY timestamp DESC LIMIT %s
            """,
            (since, limit),
        ).fetchall()
        cols = (
            "timestamp", "request_id", "source", "task_type",
            "model_recommended", "model_used", "routing_reason",
            "determinism_score", "alternatives_json",
        )
        entries = []
        for r in rows:
            entry = dict(zip(cols, r))
            raw = entry.pop("alternatives_json", None)
            if raw:
                try:
                    entry["alternatives"] = (
                        raw if isinstance(raw, list) else json.loads(raw)
                    )
                except Exception:
                    entry["alternatives"] = []
            else:
                entry["alternatives"] = []
            entries.append(entry)

        reason_rows = self.conn.execute(
            """
            SELECT routing_reason, COUNT(*) AS n
            FROM routing_decisions
            WHERE timestamp >= %s
            GROUP BY routing_reason
            ORDER BY n DESC
            """,
            (since,),
        ).fetchall()
        by_reason = {r[0]: r[1] for r in reason_rows}

        override_row = self.conn.execute(
            """
            SELECT COUNT(*) AS n
            FROM routing_decisions
            WHERE timestamp >= %s AND model_recommended != model_used
            """,
            (since,),
        ).fetchone()

        return {
            "hours": hours,
            "total": len(entries),
            "entries": entries,
            "by_reason": by_reason,
            "overrides": override_row[0] if override_row else 0,
        }

    def get_routing_stats(self, hours: int = 24) -> dict:
        since = time.time() - hours * 3600
        rows = self.conn.execute(
            """
            SELECT model_used, COUNT(*) AS n
            FROM routing_decisions
            WHERE timestamp >= %s
            GROUP BY model_used
            ORDER BY n DESC
            """,
            (since,),
        ).fetchall()
        by_model = {r[0]: r[1] for r in rows}
        total = sum(by_model.values())

        metric_row = self.conn.execute(
            """
            SELECT
                COUNT(*) AS n,
                COALESCE(SUM(tokens_in), 0) AS tokens_in,
                COALESCE(SUM(tokens_out), 0) AS tokens_out,
                COALESCE(SUM(cost_estimate), 0.0) AS cost,
                COALESCE(AVG(latency_ms), 0.0) AS avg_latency,
                COUNT(*) FILTER (
                    WHERE COALESCE(cost_estimate, 0) = 0
                      AND provider IN ('anthropic', 'openai', 'gemini', 'xai')
                      AND COALESCE(status_code, 200) < 400
                ) AS unpriced
            FROM metrics
            WHERE timestamp >= %s
            """,
            (since,),
        ).fetchone()

        return {
            "hours": hours,
            "total_decisions": total,
            "by_model": by_model,
            "request_count": metric_row[0] if metric_row else 0,
            "tokens_in": metric_row[1] if metric_row else 0,
            "tokens_out": metric_row[2] if metric_row else 0,
            "total_cost": metric_row[3] if metric_row else 0.0,
            "avg_latency_ms": metric_row[4] if metric_row else 0.0,
            "unpriced_requests": metric_row[5] if metric_row else 0,
        }

    # ------------------------------------------------------------ sessions
    def touch_session(
        self,
        session_id: str,
        source: str = "",
        tokens: int = 0,
        cost: float = 0.0,
        *,
        client_type: str = "",
        user_id: str = "",
        api_key_suffix: str = "",
        system_hash: str = "",
        session_name: str = "",
    ) -> int:
        """Upsert a session row and increment its turn counter.

        Returns the turn number after the update (1 for a new session).
        ended_at doubles as last_seen; request_count is the turn counter.
        Optional keyword args store session metadata for dashboard display.
        session_name is set once from the first request and never overwritten,
        so later turns (which may lack the original first-message context)
        can't clobber it.
        """
        now = time.time()
        row = self.conn.execute(
            """
            INSERT INTO sessions
                (session_id, source, started_at, ended_at,
                 request_count, total_tokens, total_cost,
                 client_type, user_id, api_key_suffix, system_hash, session_name)
            VALUES (%s, %s, %s, %s, 1, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (session_id) DO UPDATE SET
                ended_at = EXCLUDED.ended_at,
                source = COALESCE(EXCLUDED.source, sessions.source),
                request_count = sessions.request_count + 1,
                total_tokens = sessions.total_tokens + EXCLUDED.total_tokens,
                total_cost = sessions.total_cost + EXCLUDED.total_cost,
                client_type = COALESCE(EXCLUDED.client_type, sessions.client_type),
                user_id = COALESCE(EXCLUDED.user_id, sessions.user_id),
                api_key_suffix = COALESCE(EXCLUDED.api_key_suffix, sessions.api_key_suffix),
                system_hash = COALESCE(EXCLUDED.system_hash, sessions.system_hash),
                session_name = COALESCE(sessions.session_name, EXCLUDED.session_name)
            RETURNING request_count
            """,
            (session_id, source, now, now, tokens, cost,
             client_type or None, user_id or None,
             api_key_suffix or None, system_hash or None, session_name or None),
        ).fetchone()
        return int(row[0]) if row else 1

    def get_session_stats(self, hours: int | None = None) -> dict:
        sql = "SELECT COUNT(*), COALESCE(SUM(request_count), 0) FROM sessions"
        params: tuple = ()
        if hours is not None:
            sql += " WHERE ended_at >= %s"
            params = (time.time() - hours * 3600,)
        row = self.conn.execute(sql, params).fetchone()
        return {"sessions": row[0], "total_turns": int(row[1])}

    def get_session_detail(self, session_id: str) -> Optional[dict]:
        from loom.storage.base import _summarize_session

        rows = self.conn.execute(
            """
            SELECT tokens_in, tokens_out, cost_estimate AS cost, tokens_saved, compressed, cache_read_tokens, skip_reasons, timestamp, model, tokens_before
            FROM metrics WHERE session_id = %s
            ORDER BY timestamp ASC
            """,
            (session_id,),
        ).fetchall()
        return _summarize_session(session_id, [dict(zip(['tokens_in', 'tokens_out', 'cost', 'tokens_saved', 'compressed', 'cache_read_tokens', 'skip_reasons', 'timestamp', 'model', 'tokens_before'], r)) for r in rows])

    def list_sessions(self, hours: int = 24, limit: int = 200) -> list[dict]:
        cutoff = time.time() - hours * 3600
        rows = self.conn.execute(
            """
            SELECT session_id, COALESCE(source, 'unknown'),
                   request_count, ended_at,
                   client_type, user_id, api_key_suffix, system_hash, session_name
            FROM sessions WHERE ended_at >= %s
            ORDER BY ended_at DESC LIMIT %s
            """,
            (cutoff, limit),
        ).fetchall()
        return [
            {
                "session_id": r[0],
                "source": r[1],
                "turns": r[2],
                "last_seen": float(r[3]),
                "client_type": r[4],
                "user_id": r[5],
                "api_key_suffix": r[6],
                "system_hash": r[7],
                "session_name": r[8],
            }
            for r in rows
        ]

    # Measured savings recorded at compression time. (The old derivation
    # tokens_in * (1/ratio - 1) was wrong — tokens_in is the provider-reported
    # POST-compression count.)
    _TOKENS_SAVED_SQL = "COALESCE(SUM(COALESCE(tokens_saved, 0)), 0)"

    def get_cost_summary(self, days: int = 30) -> dict:
        """Aggregates for the observability /api/costs contract.

        tokens_saved sums the per-request measured savings recorded by the
        gateway at compression time.
        """
        since = time.time() - days * 86400
        hour_since = time.time() - 24 * 3600
        saved = self._TOKENS_SAVED_SQL

        agg = (
            "COUNT(*) AS requests, "
            "COALESCE(SUM(tokens_in), 0) AS tokens_in, "
            "COALESCE(SUM(tokens_out), 0) AS tokens_out, "
            "COALESCE(SUM(cost_estimate), 0.0) AS cost_usd, "
            f"{saved} AS tokens_saved"
        )

        def _bucket(row) -> dict:
            return {
                "requests": row[-5],
                "tokens_in": int(row[-4]),
                "tokens_out": int(row[-3]),
                "cost_usd": float(row[-2]),
                "tokens_saved": int(row[-1]),
            }

        t = self.conn.execute(
            f"SELECT {agg} FROM metrics WHERE timestamp >= %s", (since,)
        ).fetchone()
        totals = _bucket(t)

        by_model = [
            {"model": r[0], **_bucket(r)}
            for r in self.conn.execute(
                f"""
                SELECT COALESCE(model, 'unknown') AS model, {agg}
                FROM metrics WHERE timestamp >= %s
                GROUP BY model ORDER BY cost_usd DESC
                """,
                (since,),
            ).fetchall()
        ]
        by_source = [
            {"source": r[0], **_bucket(r)}
            for r in self.conn.execute(
                f"""
                SELECT COALESCE(source, 'unknown') AS source, {agg}
                FROM metrics WHERE timestamp >= %s
                GROUP BY source ORDER BY cost_usd DESC
                """,
                (since,),
            ).fetchall()
        ]
        by_day = [
            {"date": r[0], **_bucket(r)}
            for r in self.conn.execute(
                f"""
                SELECT to_char(to_timestamp(timestamp), 'YYYY-MM-DD') AS date, {agg}
                FROM metrics WHERE timestamp >= %s
                GROUP BY date ORDER BY date ASC
                """,
                (since,),
            ).fetchall()
        ]
        by_hour = [
            {"hour": r[0], "requests": r[1], "tokens_saved": int(r[2])}
            for r in self.conn.execute(
                f"""
                SELECT to_char(date_trunc('hour', to_timestamp(timestamp)),
                               'YYYY-MM-DD"T"HH24:00:00"Z"') AS hour,
                       COUNT(*) AS requests, {saved} AS tokens_saved
                FROM metrics WHERE timestamp >= %s
                GROUP BY hour ORDER BY hour ASC
                """,
                (hour_since,),
            ).fetchall()
        ]

        return {
            "window_days": days,
            "totals": totals,
            "by_model": by_model,
            "by_source": by_source,
            "by_tier": [],
            "by_day": by_day,
            "by_hour": by_hour,
        }

    def get_metrics_timeseries(
        self, hours: int = 24, bucket_seconds: int = 3600
    ) -> dict:
        bucket_seconds = max(int(bucket_seconds), 1)
        since = time.time() - hours * 3600

        bucket_rows = self.conn.execute(
            """
            SELECT
                CAST(timestamp / %s AS INTEGER) * %s AS bucket,
                COUNT(*) AS requests,
                COALESCE(SUM(tokens_in), 0) AS tokens_in,
                COALESCE(SUM(tokens_out), 0) AS tokens_out,
                COALESCE(SUM(cost_estimate), 0.0) AS cost,
                COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                COALESCE(SUM(tokens_after), 0) AS tokens_compressed
            FROM metrics
            WHERE timestamp >= %s
            GROUP BY bucket
            ORDER BY bucket ASC
            """,
            (bucket_seconds, bucket_seconds, since),
        ).fetchall()
        buckets = [
            {
                "ts": int(r[0]),
                "requests": r[1],
                "tokens_in": r[2],
                "tokens_out": r[3],
                "cost": round(r[4], 6),
                "avg_latency_ms": round(r[5], 2),
                # Post-compression size — see the matching comment in
                # sqlite.py's get_metrics_timeseries for what this means
                # for requests compression skipped.
                "tokens_compressed": r[6],
            }
            for r in bucket_rows
        ]

        model_rows = self.conn.execute(
            """
            SELECT model,
                   COUNT(*) AS requests,
                   COALESCE(SUM(tokens_in), 0) AS tokens_in,
                   COALESCE(SUM(tokens_out), 0) AS tokens_out,
                   COALESCE(SUM(cost_estimate), 0.0) AS cost,
                   COALESCE(SUM(CASE WHEN cache_read_tokens > 0 THEN 1 ELSE 0 END), 0)
                       AS cache_hit_requests,
                   COALESCE(SUM(CASE WHEN cache_read_tokens > 0 THEN 0 ELSE 1 END), 0)
                       AS cache_miss_requests,
                   COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                   COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens
            FROM metrics
            WHERE timestamp >= %s
            GROUP BY model
            ORDER BY requests DESC
            """,
            (since,),
        ).fetchall()
        by_model = {
            (r[0] or "unknown"): {
                "requests": r[1],
                "tokens_in": r[2],
                "tokens_out": r[3],
                "cost": round(r[4], 6),
                "cache_hit_requests": r[5],
                "cache_miss_requests": r[6],
                "cache_read_tokens": r[7],
                "cache_creation_tokens": r[8],
            }
            for r in model_rows
        }

        source_rows = self.conn.execute(
            """
            SELECT COALESCE(source, 'default') AS source,
                   COUNT(*) AS requests,
                   COALESCE(SUM(cost_estimate), 0.0) AS cost
            FROM metrics
            WHERE timestamp >= %s
            GROUP BY source
            ORDER BY requests DESC
            """,
            (since,),
        ).fetchall()
        by_source = {
            r[0]: {"requests": r[1], "cost": round(r[2], 6)}
            for r in source_rows
        }

        task_rows = self.conn.execute(
            """
            SELECT COALESCE(task_type, 'general') AS task_type, COUNT(*) AS n
            FROM metrics
            WHERE timestamp >= %s
            GROUP BY task_type
            ORDER BY n DESC
            """,
            (since,),
        ).fetchall()
        by_task_type = {r[0]: r[1] for r in task_rows}

        tag_rows = self.conn.execute(
            "SELECT tags, cost_estimate, tokens_in, tokens_out FROM metrics "
            "WHERE timestamp >= %s AND tags IS NOT NULL",
            (since,),
        ).fetchall()
        by_tag = aggregate_by_tag(tag_rows)

        return {
            "window_hours": hours,
            "interval_minutes": bucket_seconds // 60,
            "buckets": buckets,
            "by_model": by_model,
            "by_source": by_source,
            "by_task_type": by_task_type,
            "by_tag": by_tag,
        }

    def query_metric_builder(self, spec: dict) -> dict:
        """Whitelisted metric-builder query (see observability/metric_builder.py)."""
        from loom.observability.metric_builder import run_query

        return run_query(
            lambda sql, params: [tuple(r) for r in self.conn.execute(sql, params).fetchall()],
            "%s",
            spec,
        )

    def get_audit_entries(
        self,
        limit: int = 50,
        offset: int = 0,
        model: Optional[str] = None,
        source: Optional[str] = None,
        status: Optional[str] = None,
        search: Optional[str] = None,
        skill: Optional[str] = None,
        tag: Optional[str] = None,
        provider: Optional[str] = None,
    ) -> dict:
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))

        where: list[str] = []
        params: list[Any] = []
        if model:
            where.append("m.model = %s")
            params.append(model)
        if provider:
            where.append("m.provider = %s")
            params.append(provider)
        if skill:
            where.append("m.skill = %s")
            params.append(skill)
        parsed_tag = parse_tag_filter(tag)
        if parsed_tag:
            where.append("m.tags LIKE %s ESCAPE '!'")
            params.append(tag_like_pattern(*parsed_tag))
        if source:
            where.append("COALESCE(m.source, 'default') = %s")
            params.append(source)
        if status:
            if status.lower() == "error":
                where.append("m.status_code >= 400")
            elif status.lower() == "success":
                where.append("(m.status_code < 400 OR m.status_code IS NULL)")
        if search:
            like = f"%{search}%"
            where.append(
                "(m.request_id LIKE %s OR m.model LIKE %s OR m.requested_model LIKE %s "
                "OR r.routing_reason LIKE %s OR m.task_type LIKE %s OR m.session_id LIKE %s)"
            )
            params.extend([like, like, like, like, like, like])

        clause = (" WHERE " + " AND ".join(where)) if where else ""

        total = self.conn.execute(
            f"""
            SELECT COUNT(*) AS n
            FROM metrics m
            LEFT JOIN routing_decisions r ON m.request_id = r.request_id
            {clause}
            """,
            params,
        ).fetchone()[0]

        rows = self.conn.execute(
            f"""
            SELECT
                m.timestamp,
                m.request_id,
                COALESCE(m.source, 'default') AS source,
                m.requested_model,
                m.model AS model_used,
                m.provider,
                m.task_type,
                m.tokens_in,
                m.tokens_out,
                m.latency_ms,
                m.cost_estimate,
                m.compressed,
                m.compression_ratio,
                r.routing_reason,
                m.session_id,
                m.status_code,
                m.cache_read_tokens,
                m.cache_creation_tokens,
                m.skill,
                s.session_name,
                m.tags
            FROM metrics m
            LEFT JOIN routing_decisions r ON m.request_id = r.request_id
            LEFT JOIN sessions s ON m.session_id = s.session_id
            {clause}
            ORDER BY m.timestamp DESC
            LIMIT %s OFFSET %s
            """,
            params + [limit, offset],
        ).fetchall()

        entries = [
            {
                "timestamp": r[0],
                "request_id": r[1],
                "source": r[2],
                "requested_model": r[3] or "auto",
                "model_used": r[4],
                "provider": r[5],
                "task_type": r[6] or "general",
                "tokens_in": r[7] or 0,
                "tokens_out": r[8] or 0,
                "latency_ms": r[9] or 0.0,
                "cost_estimate": r[10] or 0.0,
                "routing_reason": r[13] or "",
                "compressed": bool(r[11]),
                "compression_ratio": r[12] if r[12] is not None else 1.0,
                "status": "error" if (r[15] or 200) >= 400 else "success",
                "session_id": r[14] if r[14] else None,
                "cache_read_tokens": r[16] or 0,
                "cache_creation_tokens": r[17] or 0,
                "skill": r[18] if r[18] else None,
                "session_name": r[19] if r[19] else None,
                "tags": parse_tags_json(r[20]),
            }
            for r in rows
        ]

        return {"total": total, "offset": offset, "limit": limit, "entries": entries}

    # ------------------------------------------------------------------ rate limits
    def get_rate_limit_current(
        self, provider: str = "anthropic", auth_type: Optional[str] = None
    ) -> Optional[dict]:
        """Latest rate-limit snapshot. ``auth_type`` ("oauth" / "api_key")
        restricts to one credential type; None means the latest of any."""
        clause = " AND auth_type = %s" if auth_type else ""
        params: tuple = (provider, auth_type) if auth_type else (provider,)
        row = self.conn.execute(
            f"""
            SELECT timestamp, request_id, provider, model,
                   requests_limit, requests_remaining,
                   tokens_limit, tokens_remaining,
                   input_tokens_limit, input_tokens_remaining,
                   output_tokens_limit, output_tokens_remaining,
                   tokens_utilization, input_tokens_utilization,
                   output_tokens_utilization,
                   auth_type, util_5h, util_7d, status_5h, status_7d,
                   unified_status, retry_after
            FROM rate_limits
            WHERE provider = %s{clause}
            ORDER BY timestamp DESC LIMIT 1
            """,
            params,
        ).fetchone()
        if row is None:
            return None
        cols = [
            "timestamp", "request_id", "provider", "model",
            "requests_limit", "requests_remaining",
            "tokens_limit", "tokens_remaining",
            "input_tokens_limit", "input_tokens_remaining",
            "output_tokens_limit", "output_tokens_remaining",
            "tokens_utilization", "input_tokens_utilization",
            "output_tokens_utilization",
            "auth_type",
            "util_5h",
            "util_7d",
            "status_5h",
            "status_7d",
            "unified_status",
            "retry_after",
        ]
        return dict(zip(cols, row))

    def get_rate_limit_trend(
        self, hours: int = 48, provider: str = "anthropic",
        auth_type: Optional[str] = None,
    ) -> list[dict]:
        since = time.time() - hours * 3600
        clause = " AND auth_type = %s" if auth_type else ""
        params: tuple = (since, provider, auth_type) if auth_type else (since, provider)
        rows = self.conn.execute(
            f"""
            SELECT
                to_char(date_trunc('hour', to_timestamp(timestamp)),
                        'YYYY-MM-DD"T"HH24:00:00"Z"') AS hour,
                AVG(tokens_utilization) AS avg_tokens_util,
                AVG(input_tokens_utilization) AS avg_input_util,
                AVG(output_tokens_utilization) AS avg_output_util,
                MAX(tokens_utilization) AS max_tokens_util,
                MIN(tokens_remaining) AS min_tokens_remaining,
                COUNT(*) AS samples,
                AVG(util_5h) AS avg_5h,
                AVG(util_7d) AS avg_7d,
                MAX(util_5h) AS max_5h
            FROM rate_limits
            WHERE timestamp >= %s AND provider = %s{clause}
            GROUP BY hour
            ORDER BY hour ASC
            """,
            params,
        ).fetchall()
        return [
            {
                "hour": r[0],
                "avg_tokens_util": float(r[1]) if r[1] is not None else None,
                "avg_input_util": float(r[2]) if r[2] is not None else None,
                "avg_output_util": float(r[3]) if r[3] is not None else None,
                "max_tokens_util": float(r[4]) if r[4] is not None else None,
                "min_tokens_remaining": int(r[5]) if r[5] is not None else None,
                "samples": r[6],
                "avg_5h": float(r[7]) if r[7] is not None else None,
                "avg_7d": float(r[8]) if r[8] is not None else None,
                "max_5h": float(r[9]) if r[9] is not None else None,
            }
            for r in rows
        ]

    # ------------------------------------------------------------------ compression cache
    def get_compression_cached(
        self, content_hash: str, age_ratio: float
    ) -> Optional[dict]:
        row = self.conn.execute(
            """
            UPDATE compression_cache SET hits = hits + 1
            WHERE content_hash = %s AND expires_at > NOW()
            RETURNING content_hash, age_ratio, compressed_text, tier,
                      tokens_before, tokens_after, created_at
            """,
            (content_hash,),
        ).fetchone()
        if row is None:
            return None
        return {
            "content_hash": row[0],
            "age_ratio": row[1],
            "compressed_text": row[2],
            "tier": row[3],
            "tokens_before": row[4],
            "tokens_after": row[5],
            "created_at": row[6],
        }

    def put_compression_cached(
        self,
        content_hash: str,
        age_ratio: float,
        compressed: str,
        tier: str,
        tokens_before: int,
        tokens_after: int,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO compression_cache
                (content_hash, age_ratio, compressed_text, tier,
                 tokens_before, tokens_after, created_at, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW() + INTERVAL '7 days')
            ON CONFLICT (content_hash) DO UPDATE SET
                compressed_text = EXCLUDED.compressed_text,
                tier = EXCLUDED.tier,
                tokens_before = EXCLUDED.tokens_before,
                tokens_after = EXCLUDED.tokens_after,
                age_ratio = EXCLUDED.age_ratio,
                expires_at = EXCLUDED.expires_at,
                hits = 0
            """,
            (content_hash, age_ratio, compressed, tier, tokens_before, tokens_after, time.time()),
        )

    def cleanup_expired_cache(self) -> int:
        result = self.conn.execute(
            "DELETE FROM compression_cache WHERE expires_at < NOW()"
        )
        return result.rowcount

    def cache_stats(self) -> dict:
        row = self.conn.execute(
            "SELECT count(*), coalesce(sum(hits), 0), "
            "coalesce(sum(tokens_before - tokens_after), 0) "
            "FROM compression_cache WHERE expires_at > NOW()"
        ).fetchone()
        return {
            "entries": row[0],
            "total_hits": row[1],
            "total_tokens_saved": row[2],
        }

    # ---- gateway key management ----

    @staticmethod
    def _hash_key(raw_key: str) -> str:
        return hashlib.sha256(raw_key.encode()).hexdigest()

    def create_gateway_key(self, name: str) -> dict:
        """Create a new gateway key. Returns the full key ONCE."""
        raw_key = f"loom-{secrets.token_urlsafe(32)}"
        key_hash = self._hash_key(raw_key)
        prefix = raw_key[:12]
        now = time.time()
        row = self.conn.execute(
            "INSERT INTO gateway_keys (name, key_hash, key_prefix, created_at) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            (name, key_hash, prefix, now),
        ).fetchone()
        return {
            "id": row[0],
            "name": name,
            "key": raw_key,
            "key_prefix": prefix,
            "created_at": now,
        }

    def validate_gateway_key(self, raw_key: str) -> Optional[dict]:
        """Validate a key. Returns key info if valid, None if not."""
        key_hash = self._hash_key(raw_key)
        row = self.conn.execute(
            "SELECT id, name, key_prefix, enabled FROM gateway_keys "
            "WHERE key_hash = %s",
            (key_hash,),
        ).fetchone()
        if not row or not row[3]:
            return None
        self.conn.execute(
            "UPDATE gateway_keys SET last_used_at = %s WHERE id = %s",
            (time.time(), row[0]),
        )
        return {"id": row[0], "name": row[1], "key_prefix": row[2]}

    def list_gateway_keys(self) -> list[dict]:
        """List all keys (masked — prefix only, no full key)."""
        rows = self.conn.execute(
            "SELECT id, name, key_prefix, created_at, last_used_at, enabled "
            "FROM gateway_keys ORDER BY created_at DESC"
        ).fetchall()
        return [
            {
                "id": r[0],
                "name": r[1],
                "key_preview": f"{r[2]}...",
                "created_at": r[3],
                "last_used_at": r[4],
                "enabled": r[5],
            }
            for r in rows
        ]

    def toggle_gateway_key(self, key_id: int, enabled: bool) -> bool:
        cur = self.conn.execute(
            "UPDATE gateway_keys SET enabled = %s WHERE id = %s RETURNING id",
            (enabled, key_id),
        )
        return cur.fetchone() is not None

    def delete_gateway_key(self, key_id: int) -> bool:
        cur = self.conn.execute(
            "DELETE FROM gateway_keys WHERE id = %s RETURNING id",
            (key_id,),
        )
        return cur.fetchone() is not None
