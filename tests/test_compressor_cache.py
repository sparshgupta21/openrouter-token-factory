"""Phase 2 tests: code-safe compression, history windowing, exact & Jaccard SQLite cache."""

from __future__ import annotations

import pytest

from ortf.cache import PromptCache, jaccard_similarity
from ortf.compressor import PromptCompressor, compact_text_preserving_code
from ortf.config import CacheConfig, CompressionConfig
from ortf.db import DatabaseManager
from ortf.models import SecurityReport


def test_fenced_code_block_preserved_byte_for_byte() -> None:
    code_block = (
        "```python\n"
        "def   weird_spacing( x,   y ):\n"
        "        # 8 spaces indent\n\n\n\n"
        "        return x  +  y   \n"
        "```"
    )
    prose_before = "Please    review    this    code:\n\n\n\n"
    prose_after = "\n\n\n\n    Explain     what    it    does.   "

    full_text = prose_before + code_block + prose_after
    compacted = compact_text_preserving_code(full_text)

    assert code_block in compacted
    assert "Please review this code:" in compacted
    before, after = compacted.split(code_block, 1)
    assert "\n\n\n" not in before
    assert "\n\n\n" not in after


def test_compressor_dedupes_system_and_windows_history() -> None:
    cfg = CompressionConfig(max_history_messages=6, preserve_initial_user_messages=2)
    compressor = PromptCompressor(cfg)

    messages = [
        {"role": "system", "content": "You are a helpful assistant.    "},
        {"role": "system", "content": "You are a helpful assistant.    "},
        {"role": "user", "content": "Initial question 1"},
        {"role": "assistant", "content": "Answer 1"},
        {"role": "user", "content": "Initial question 2"},
        {"role": "assistant", "content": "Answer 2"},
        {"role": "user", "content": "Middle question 3"},
        {"role": "assistant", "content": "Answer 3"},
        {"role": "user", "content": "Latest question 4"},
    ]

    compressed, saved = compressor.compress(messages)
    assert len(compressed) == 6
    assert compressed[0]["role"] == "system"
    # Consecutive duplicate system prompt removed
    assert sum(1 for m in compressed if m["role"] == "system") == 1
    contents = [m["content"] for m in compressed]
    assert "Initial question 1" in contents
    assert "Initial question 2" in contents
    assert "Latest question 4" in contents
    assert saved > 0


@pytest.mark.asyncio
async def test_prompt_cache_exact_and_jaccard_hits(db: DatabaseManager) -> None:
    cache = PromptCache(db, CacheConfig(jaccard_similarity_threshold=0.90))
    safe_report = SecurityReport(has_sensitive_data=False)

    assert cache.is_eligible(temperature=0.0, needs_tools=False, security_report=safe_report)
    assert not cache.is_eligible(temperature=0.7, needs_tools=False, security_report=safe_report)
    assert not cache.is_eligible(temperature=0.0, needs_tools=True, security_report=safe_report)
    assert not cache.is_eligible(
        temperature=0.0,
        needs_tools=False,
        security_report=SecurityReport(has_sensitive_data=True),
    )

    base_words = [f"tokenword{i}" for i in range(25)]
    msg1 = [{"role": "user", "content": " ".join(base_words)}]
    response_payload = {
        "id": "chatcmpl-cached",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Cached answer"}}],
    }

    await cache.store(
        mode="auto",
        tier="light",
        model_id="test/model:free",
        messages=msg1,
        response_payload=response_payload,
    )

    # Exact hit
    exact_hit = await cache.lookup(mode="auto", tier="light", messages=msg1)
    assert exact_hit is not None
    assert exact_hit["id"] == "chatcmpl-cached"

    # Near-duplicate Jaccard hit (24/25 overlap => 24/26 = 0.923 >= 0.90)
    near_words = base_words[:-1] + ["slightlydifferent"]
    msg2 = [{"role": "user", "content": " ".join(near_words)}]
    assert jaccard_similarity(set(base_words), set(near_words)) >= 0.90
    jaccard_hit = await cache.lookup(mode="auto", tier="light", messages=msg2)
    assert jaccard_hit is not None
    assert jaccard_hit["id"] == "chatcmpl-cached"

    # Different tier should not hit near-duplicate
    miss_tier = await cache.lookup(mode="auto", tier="frontier", messages=msg2)
    assert miss_tier is None


@pytest.mark.asyncio
async def test_prompt_cache_isolates_clients_and_modes(db: DatabaseManager) -> None:
    cache = PromptCache(db, CacheConfig(jaccard_similarity_threshold=0.90))

    base_words = [f"word{i}" for i in range(40)]
    msg = [{"role": "user", "content": " ".join(base_words)}]
    near_words = base_words[:-1] + ["nearvariant"]
    near_msg = [{"role": "user", "content": " ".join(near_words)}]
    response_payload = {
        "id": "chatcmpl-tenant-a",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "tenant A"}}],
    }

    await cache.store(
        mode="auto",
        tier="light",
        model_id="test/model:free",
        messages=msg,
        response_payload=response_payload,
        token_id="tok_client_a",
    )

    # Same client & mode hits both exact and Jaccard
    assert await cache.lookup(mode="auto", tier="light", messages=msg, token_id="tok_client_a") is not None
    assert await cache.lookup(mode="auto", tier="light", messages=near_msg, token_id="tok_client_a") is not None

    # Different client must miss both exact and Jaccard
    assert await cache.lookup(mode="auto", tier="light", messages=msg, token_id="tok_client_b") is None
    assert await cache.lookup(mode="auto", tier="light", messages=near_msg, token_id="tok_client_b") is None

    # Same client but different routing mode must miss both exact and Jaccard
    assert await cache.lookup(mode="fast", tier="light", messages=msg, token_id="tok_client_a") is None
    assert await cache.lookup(mode="fast", tier="light", messages=near_msg, token_id="tok_client_a") is None


@pytest.mark.asyncio
async def test_legacy_prompt_cache_table_migrates_cleanly(tmp_path) -> None:
    import sqlite3

    db_file = tmp_path / "legacy_ortf.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE prompt_cache (
            cache_key TEXT PRIMARY KEY,
            normalized_tokens TEXT NOT NULL,
            tier TEXT NOT NULL,
            model_id TEXT NOT NULL,
            response_json TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at REAL NOT NULL
        );
        INSERT INTO prompt_cache (cache_key, normalized_tokens, tier, model_id, response_json, expires_at)
        VALUES ('old_k', '["hello"]', 'light', 'm:free', '{"id":"old"}', 9999999999.0);
        """
    )
    conn.commit()
    conn.close()

    migrated = DatabaseManager(db_file)
    await migrated.initialize()
    try:
        async with migrated.conn.execute("PRAGMA table_info(prompt_cache)") as cur:
            cols = {str(r["name"]) for r in await cur.fetchall()}
        assert {"token_id", "mode"} <= cols
    finally:
        await migrated.close()
