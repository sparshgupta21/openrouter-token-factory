"""Exact SHA-256 + Jaccard token similarity prompt cache backed by SQLite."""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

from ortf.config import CacheConfig
from ortf.db import DatabaseManager
from ortf.models import SecurityReport

_WORD_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _extract_canonical_text(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
    return "\n".join(parts)


def normalize_word_tokens(messages: list[dict[str, Any]]) -> list[str]:
    """Extract sorted unique lowercase word tokens for Jaccard similarity comparisons."""
    text = _extract_canonical_text(messages).lower()
    return sorted(set(_WORD_TOKEN_RE.findall(text)))


def jaccard_similarity(tokens_a: set[str], tokens_b: set[str]) -> float:
    """Compute Jaccard similarity between two token sets."""
    if not tokens_a and not tokens_b:
        return 1.0
    if not tokens_a or not tokens_b:
        return 0.0
    intersection = len(tokens_a & tokens_b)
    union = len(tokens_a | tokens_b)
    return intersection / union if union else 0.0


def compute_cache_key(
    mode: str,
    tier: str,
    messages: list[dict[str, Any]],
    *,
    token_id: str = "",
) -> str:
    """Compute deterministic SHA-256 cache key scoped to client `token_id`, `mode`, `tier`, and messages."""
    canonical_json = json.dumps(messages, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    raw = f"{token_id}:{mode}:{tier}:{canonical_json}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class PromptCache:
    """Local SQLite cache with exact SHA-256 and Jaccard near-duplicate lookup."""

    def __init__(self, db: DatabaseManager, config: CacheConfig) -> None:
        self.db = db
        self.config = config

    def is_eligible(
        self,
        *,
        temperature: float | None,
        needs_tools: bool,
        security_report: SecurityReport,
    ) -> bool:
        """Check whether a request is safe and deterministic enough for local caching."""
        if not self.config.enabled:
            return False
        if needs_tools:
            return False
        if security_report.has_sensitive_data:
            return False
        effective_temp = 0.0 if temperature is None else float(temperature)
        return effective_temp <= self.config.max_temperature_for_cache

    async def lookup(
        self,
        *,
        mode: str,
        tier: str,
        messages: list[dict[str, Any]],
        token_id: str = "",
    ) -> dict[str, Any] | None:
        """Look up exact cache key first, then near-duplicate Jaccard match scoped by client/mode/tier."""
        now = time.time()
        cache_key = compute_cache_key(mode, tier, messages, token_id=token_id)

        async with self.db.conn.execute(
            """
            SELECT response_json
            FROM prompt_cache
            WHERE cache_key = ? AND expires_at > ?
            """,
            (cache_key, now),
        ) as cur:
            row = await cur.fetchone()
            if row is not None:
                return json.loads(str(row["response_json"]))

        # Step 2: Near-duplicate lookup via Jaccard similarity scoped strictly to same client/mode/tier
        query_tokens = set(normalize_word_tokens(messages))
        if not query_tokens:
            return None

        async with self.db.conn.execute(
            """
            SELECT normalized_tokens, response_json
            FROM prompt_cache
            WHERE token_id = ? AND mode = ? AND tier = ? AND expires_at > ?
            ORDER BY created_at DESC
            LIMIT 1000
            """,
            (token_id, mode, tier, now),
        ) as cur:
            rows = await cur.fetchall()

        best_score = 0.0
        best_payload: str | None = None
        for row in rows:
            candidate_tokens = set(json.loads(str(row["normalized_tokens"])))
            score = jaccard_similarity(query_tokens, candidate_tokens)
            if score >= self.config.jaccard_similarity_threshold and score > best_score:
                best_score = score
                best_payload = str(row["response_json"])

        if best_payload is not None:
            return json.loads(best_payload)
        return None

    async def store(
        self,
        *,
        mode: str,
        tier: str,
        model_id: str,
        messages: list[dict[str, Any]],
        response_payload: dict[str, Any],
        token_id: str = "",
    ) -> None:
        """Persist a cacheable response scoped to client/mode/tier and evict expired/excess entries."""
        now = time.time()
        expires_at = now + self.config.ttl_seconds
        cache_key = compute_cache_key(mode, tier, messages, token_id=token_id)
        tokens_json = json.dumps(normalize_word_tokens(messages))
        response_json = json.dumps(response_payload)

        await self.db.conn.execute(
            """
            INSERT OR REPLACE INTO prompt_cache (
                cache_key, token_id, mode, normalized_tokens, tier, model_id, response_json, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cache_key, token_id, mode, tokens_json, tier, model_id, response_json, expires_at),
        )
        await self.db.conn.execute("DELETE FROM prompt_cache WHERE expires_at <= ?", (now,))

        # Enforce max_entries cap
        await self.db.conn.execute(
            """
            DELETE FROM prompt_cache
            WHERE cache_key IN (
                SELECT cache_key FROM prompt_cache
                ORDER BY created_at DESC
                LIMIT -1 OFFSET ?
            )
            """,
            (self.config.max_entries,),
        )
        await self.db.conn.commit()
