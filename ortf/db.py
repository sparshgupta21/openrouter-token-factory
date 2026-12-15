"""Async SQLite persistence manager (`aiosqlite` with WAL mode)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import aiosqlite

from ortf.config import get_ortf_home
from ortf.models import ClientTokenRecord, PIIAction, RoutingMode

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS client_tokens (
    token_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    salt TEXT NOT NULL,
    allowed_modes TEXT NOT NULL DEFAULT 'auto,free-only,paid,secure-zdr,fast',
    daily_budget_usd REAL NOT NULL DEFAULT 5.0,
    privacy_level TEXT NOT NULL DEFAULT 'auto_upgrade_zdr',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    revoked INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS request_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    token_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    tier TEXT NOT NULL,
    selected_model TEXT NOT NULL,
    provider_name TEXT,
    cache_hit INTEGER NOT NULL DEFAULT 0,
    pii_triggered INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    tokens_saved_compression INTEGER NOT NULL DEFAULT 0,
    actual_cost_usd REAL NOT NULL DEFAULT 0.0,
    baseline_flagship_cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    status_code INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ledger_token_date ON request_ledger(token_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_ledger_timestamp ON request_ledger(timestamp);

CREATE TABLE IF NOT EXISTS prompt_cache (
    cache_key TEXT PRIMARY KEY,
    token_id TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT '',
    normalized_tokens TEXT NOT NULL,
    tier TEXT NOT NULL,
    model_id TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    expires_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cache_expires ON prompt_cache(expires_at);

CREATE TABLE IF NOT EXISTS provider_health (
    route_key TEXT PRIMARY KEY,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_failure_at REAL,
    quarantined_until REAL DEFAULT 0,
    avg_ttft_ms REAL DEFAULT 0
);
"""


class DatabaseManager:
    """Async SQLite manager configured with WAL mode and schema migrations."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or (get_ortf_home() / "ortf.db")
        self._conn: aiosqlite.Connection | None = None

    async def initialize(self) -> None:
        """Open the SQLite connection, set pragmas, and apply DDL migrations."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.executescript(SCHEMA_SQL)
        await self._migrate_prompt_cache_scope()
        await self._conn.commit()

    async def _migrate_prompt_cache_scope(self) -> None:
        """Backfill `token_id` and `mode` columns on pre-existing `prompt_cache` tables."""
        async with self.conn.execute("PRAGMA table_info(prompt_cache)") as cur:
            cols = {str(r["name"]) for r in await cur.fetchall()}
        if "token_id" not in cols:
            await self.conn.execute(
                "ALTER TABLE prompt_cache ADD COLUMN token_id TEXT NOT NULL DEFAULT ''"
            )
        if "mode" not in cols:
            await self.conn.execute(
                "ALTER TABLE prompt_cache ADD COLUMN mode TEXT NOT NULL DEFAULT ''"
            )
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cache_scope ON prompt_cache(token_id, mode, tier, expires_at)"
        )

    async def close(self) -> None:
        """Close the SQLite connection cleanly."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("DatabaseManager is not initialized. Call await db.initialize() first.")
        return self._conn

    @staticmethod
    def _row_to_token_record(row: aiosqlite.Row) -> ClientTokenRecord:
        modes_raw = [m.strip() for m in str(row["allowed_modes"]).split(",") if m.strip()]
        return ClientTokenRecord(
            token_id=row["token_id"],
            name=row["name"],
            allowed_modes=[RoutingMode(m) for m in modes_raw],
            daily_budget_usd=float(row["daily_budget_usd"]),
            privacy_level=PIIAction(row["privacy_level"]),
            revoked=bool(row["revoked"]),
            created_at=str(row["created_at"]) if row["created_at"] is not None else None,
        )

    async def insert_client_token(
        self,
        token_id: str,
        name: str,
        token_hash: str,
        salt: str,
        allowed_modes: list[RoutingMode],
        daily_budget_usd: float,
        privacy_level: PIIAction,
    ) -> ClientTokenRecord:
        modes_str = ",".join(m.value for m in allowed_modes)
        await self.conn.execute(
            """
            INSERT INTO client_tokens (
                token_id, name, token_hash, salt, allowed_modes, daily_budget_usd, privacy_level
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                token_id,
                name,
                token_hash,
                salt,
                modes_str,
                float(daily_budget_usd),
                privacy_level.value,
            ),
        )
        await self.conn.commit()
        record = await self.get_client_token(token_id)
        assert record is not None
        return record

    async def get_client_token(self, token_id: str) -> ClientTokenRecord | None:
        async with self.conn.execute(
            "SELECT * FROM client_tokens WHERE token_id = ?", (token_id,)
        ) as cur:
            row = await cur.fetchone()
            return self._row_to_token_record(row) if row is not None else None

    async def list_client_tokens(self, include_revoked: bool = True) -> list[ClientTokenRecord]:
        query = "SELECT * FROM client_tokens"
        if not include_revoked:
            query += " WHERE revoked = 0"
        query += " ORDER BY created_at DESC"
        async with self.conn.execute(query) as cur:
            rows = await cur.fetchall()
            return [self._row_to_token_record(r) for r in rows]

    async def get_token_auth_candidates(self) -> list[tuple[str, str, ClientTokenRecord]]:
        """Return `(token_hash, salt, record)` tuples for all tokens (including revoked for explicit error)."""
        async with self.conn.execute("SELECT * FROM client_tokens") as cur:
            rows = await cur.fetchall()
            return [
                (str(r["token_hash"]), str(r["salt"]), self._row_to_token_record(r))
                for r in rows
            ]

    async def revoke_client_token(self, token_id: str) -> bool:
        cur = await self.conn.execute(
            "UPDATE client_tokens SET revoked = 1 WHERE token_id = ?", (token_id,)
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def record_ledger_entry(
        self,
        *,
        token_id: str,
        mode: str,
        tier: str,
        selected_model: str,
        provider_name: str | None,
        cache_hit: bool,
        pii_triggered: bool,
        prompt_tokens: int,
        completion_tokens: int,
        tokens_saved_compression: int,
        actual_cost_usd: float,
        baseline_flagship_cost_usd: float,
        latency_ms: int,
        status_code: int,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO request_ledger (
                token_id, mode, tier, selected_model, provider_name,
                cache_hit, pii_triggered, prompt_tokens, completion_tokens,
                tokens_saved_compression, actual_cost_usd, baseline_flagship_cost_usd,
                latency_ms, status_code
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                token_id,
                mode,
                tier,
                selected_model,
                provider_name,
                int(cache_hit),
                int(pii_triggered),
                int(prompt_tokens),
                int(completion_tokens),
                int(tokens_saved_compression),
                float(actual_cost_usd),
                float(baseline_flagship_cost_usd),
                int(latency_ms),
                int(status_code),
            ),
        )
        await self.conn.commit()

    async def get_daily_spend_usd(self, token_id: str) -> float:
        """Sum `actual_cost_usd` since UTC midnight for the given `token_id`."""
        async with self.conn.execute(
            """
            SELECT COALESCE(SUM(actual_cost_usd), 0.0) AS spent
            FROM request_ledger
            WHERE token_id = ?
              AND timestamp >= datetime('now', 'start of day')
            """,
            (token_id,),
        ) as cur:
            row = await cur.fetchone()
            return float(row["spent"]) if row is not None else 0.0

    async def get_stats_summary(self, *, token_id: str | None = None) -> dict[str, Any]:
        """Aggregate lifetime and recent metrics for `/v1/ortf/stats` and `ortf top`."""
        token_filter = "WHERE l.token_id = ?" if token_id is not None else ""
        params = (token_id,) if token_id is not None else ()
        async with self.conn.execute(
            f"""
            SELECT
                COUNT(*) AS total_requests,
                COALESCE(SUM(cache_hit), 0) AS cache_hits,
                COALESCE(SUM(pii_triggered), 0) AS pii_events,
                COALESCE(SUM(prompt_tokens), 0) AS total_prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS total_completion_tokens,
                COALESCE(SUM(tokens_saved_compression), 0) AS total_tokens_saved,
                COALESCE(SUM(actual_cost_usd), 0.0) AS total_actual_cost_usd,
                COALESCE(SUM(baseline_flagship_cost_usd), 0.0) AS total_baseline_cost_usd,
                COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms
            FROM request_ledger l
            {token_filter}
            """,
            params,
        ) as cur:
            row = await cur.fetchone()

        total_requests = int(row["total_requests"]) if row else 0
        cache_hits = int(row["cache_hits"]) if row else 0
        actual_cost = float(row["total_actual_cost_usd"]) if row else 0.0
        baseline_cost = float(row["total_baseline_cost_usd"]) if row else 0.0

        async with self.conn.execute(
            f"""
            SELECT
                l.id, l.timestamp, l.token_id, COALESCE(t.name, l.token_id) AS client_name,
                l.mode, l.tier, l.selected_model, l.provider_name,
                l.cache_hit, l.pii_triggered, l.prompt_tokens, l.completion_tokens,
                l.tokens_saved_compression, l.actual_cost_usd, l.baseline_flagship_cost_usd,
                l.latency_ms, l.status_code
            FROM request_ledger l
            LEFT JOIN client_tokens t ON l.token_id = t.token_id
            {token_filter}
            ORDER BY l.id DESC
            LIMIT 20
            """,
            params,
        ) as cur:
            recent = [dict(r) for r in await cur.fetchall()]

        summary = {
            "total_requests": total_requests,
            "cache_hits": cache_hits,
            "cache_hit_rate": (cache_hits / total_requests) if total_requests > 0 else 0.0,
            "pii_events": int(row["pii_events"]) if row else 0,
            "total_prompt_tokens": int(row["total_prompt_tokens"]) if row else 0,
            "total_completion_tokens": int(row["total_completion_tokens"]) if row else 0,
            "total_tokens_saved": int(row["total_tokens_saved"]) if row else 0,
            "total_actual_cost_usd": round(actual_cost, 6),
            "total_baseline_cost_usd": round(baseline_cost, 6),
            "total_saved_usd": round(max(0.0, baseline_cost - actual_cost), 6),
            "avg_latency_ms": round(float(row["avg_latency_ms"]) if row else 0.0, 1),
            "recent_requests": recent,
        }
        if token_id is None:
            async with self.conn.execute(
                """
                SELECT route_key, consecutive_failures, last_failure_at,
                    quarantined_until, avg_ttft_ms
                FROM provider_health
                WHERE quarantined_until > ?
                ORDER BY quarantined_until DESC
                """,
                (time.time(),),
            ) as cur:
                summary["quarantined_routes"] = [dict(r) for r in await cur.fetchall()]
        return summary
