"""Uptime gating, 18-RPM `:free` pacer, SQLite circuit breaker, and session stickiness."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable

import httpx

from ortf.catalog import CatalogService
from ortf.config import HealthConfig
from ortf.db import DatabaseManager
from ortf.models import EndpointHealth, ModelInfo


class FreeRPMPacer:
    """Async rolling-60s token-bucket pacer keeping `:free` requests below OpenRouter's 20 RPM cap."""

    def __init__(
        self,
        rpm_limit: int = 18,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.rpm_limit = max(1, rpm_limit)
        self.window_seconds = window_seconds
        self._clock = clock
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    async def acquire(self, wait_timeout: float = 10.0) -> bool:
        """Acquire a request slot, waiting up to `wait_timeout` seconds if saturated."""
        deadline = self._clock() + max(0.0, wait_timeout)
        while True:
            async with self._lock:
                now = self._clock()
                self._prune(now)
                if len(self._timestamps) < self.rpm_limit:
                    self._timestamps.append(now)
                    return True

                oldest = self._timestamps[0]
                wait_needed = (oldest + self.window_seconds) - now

            remaining_budget = deadline - self._clock()
            if remaining_budget <= 0 or wait_needed <= 0:
                if wait_needed <= 0:
                    continue
                return False
            await asyncio.sleep(min(wait_needed, remaining_budget))


class CircuitBreaker:
    """SQLite-persisted per-route circuit breaker with EMA TTFT tracking."""

    def __init__(self, db: DatabaseManager, config: HealthConfig) -> None:
        self.db = db
        self.config = config

    async def is_quarantined(self, route_key: str) -> bool:
        now = time.time()
        async with self.db.conn.execute(
            "SELECT quarantined_until FROM provider_health WHERE route_key = ?",
            (route_key,),
        ) as cur:
            row = await cur.fetchone()
            if row is None:
                return False
            return float(row["quarantined_until"] or 0.0) > now

    async def record_failure(self, route_key: str) -> bool:
        """Record a failure; returns True if the route is now quarantined."""
        now = time.time()
        async with self.db.conn.execute(
            "SELECT consecutive_failures, last_failure_at, quarantined_until, avg_ttft_ms "
            "FROM provider_health WHERE route_key = ?",
            (route_key,),
        ) as cur:
            row = await cur.fetchone()

        if row is None:
            failures = 1
            avg_ttft = 0.0
        else:
            last_fail = row["last_failure_at"]
            within_window = (
                last_fail is not None
                and (now - float(last_fail)) <= self.config.circuit_breaker_window_seconds
            )
            failures = (int(row["consecutive_failures"]) + 1) if within_window else 1
            avg_ttft = float(row["avg_ttft_ms"] or 0.0)

        quarantined_until = 0.0
        if failures >= self.config.circuit_breaker_failure_threshold:
            quarantined_until = now + self.config.circuit_breaker_quarantine_seconds

        await self.db.conn.execute(
            """
            INSERT INTO provider_health (
                route_key, consecutive_failures, last_failure_at, quarantined_until, avg_ttft_ms
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(route_key) DO UPDATE SET
                consecutive_failures = excluded.consecutive_failures,
                last_failure_at = excluded.last_failure_at,
                quarantined_until = excluded.quarantined_until
            """,
            (route_key, failures, now, quarantined_until, avg_ttft),
        )
        await self.db.conn.commit()
        return quarantined_until > now

    async def record_success(self, route_key: str, ttft_ms: float) -> None:
        """Reset failure counters and update exponential moving average TTFT."""
        async with self.db.conn.execute(
            "SELECT avg_ttft_ms FROM provider_health WHERE route_key = ?",
            (route_key,),
        ) as cur:
            row = await cur.fetchone()

        prev = float(row["avg_ttft_ms"] or 0.0) if row is not None else 0.0
        ema = ttft_ms if prev <= 0.0 else (0.3 * ttft_ms + 0.7 * prev)

        await self.db.conn.execute(
            """
            INSERT INTO provider_health (
                route_key, consecutive_failures, last_failure_at, quarantined_until, avg_ttft_ms
            ) VALUES (?, 0, NULL, 0, ?)
            ON CONFLICT(route_key) DO UPDATE SET
                consecutive_failures = 0,
                last_failure_at = NULL,
                quarantined_until = 0,
                avg_ttft_ms = excluded.avg_ttft_ms
            """,
            (route_key, ema),
        )
        await self.db.conn.commit()


class SessionStickiness:
    """In-memory TTL cache pinning a conversation `session_id` to its healthy model."""

    def __init__(self, ttl_seconds: int = 600) -> None:
        self.ttl_seconds = ttl_seconds
        self._pins: dict[str, tuple[str, float]] = {}

    def get_pinned_model(self, session_id: str) -> str | None:
        if not session_id:
            return None
        entry = self._pins.get(session_id)
        if entry is None:
            return None
        model_id, expires_at = entry
        if time.time() > expires_at:
            self._pins.pop(session_id, None)
            return None
        return model_id

    def pin_model(self, session_id: str, model_id: str) -> None:
        if not session_id or not model_id:
            return
        self._pins[session_id] = (model_id, time.time() + self.ttl_seconds)

    def clear_pin(self, session_id: str) -> None:
        if session_id:
            self._pins.pop(session_id, None)


async def filter_healthy_models(
    candidates: list[ModelInfo],
    *,
    catalog: CatalogService,
    circuit_breaker: CircuitBreaker | None = None,
    min_uptime: float = 98.0,
    max_probe: int = 6,
) -> list[ModelInfo]:
    """Filter candidate models by circuit breaker & `/endpoints` uptime, with healthiest fallback."""
    if not candidates:
        return []

    non_quarantined: list[ModelInfo] = []
    for model in candidates:
        if circuit_breaker is not None and await circuit_breaker.is_quarantined(model.id):
            continue
        non_quarantined.append(model)

    pool = non_quarantined if non_quarantined else list(candidates)

    healthy: list[ModelInfo] = []
    scored_fallback: list[tuple[float, ModelInfo]] = []

    for idx, model in enumerate(pool):
        if idx >= max_probe:
            # Avoid excessive endpoint lookups for long lists; keep remaining pool as unprobed
            healthy.append(model)
            continue

        try:
            endpoints: list[EndpointHealth] = await catalog.get_model_endpoints(model.id)
        except (httpx.HTTPError, ValueError):
            # If endpoint telemetry is temporarily unreachable, do not discard candidate
            healthy.append(model)
            continue

        if not endpoints:
            healthy.append(model)
            continue

        passing = [
            ep
            for ep in endpoints
            if ep.status == 0 and ep.uptime_last_30m >= min_uptime
        ]
        if passing:
            healthy.append(model)
        else:
            best_uptime = max(
                (ep.uptime_last_30m if ep.status == 0 else -1.0) for ep in endpoints
            )
            scored_fallback.append((best_uptime, model))

    if healthy:
        return healthy

    scored_fallback.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in scored_fallback]
