"""Phase 3 tests: Dynamic :free partitioning, uptime gate, circuit breaker & 18-RPM pacer."""

from __future__ import annotations

import httpx
import pytest
import respx

from ortf.catalog import CatalogService, classify_free_subtier, extract_estimated_params_b
from ortf.config import HealthConfig
from ortf.db import DatabaseManager
from ortf.health import CircuitBreaker, FreeRPMPacer, filter_healthy_models
from ortf.models import FreeSubTier


def test_dynamic_free_subtier_classification() -> None:
    assert extract_estimated_params_b("vendor/model-550b:free") == 550.0
    assert extract_estimated_params_b("vendor/small-1.7b:free") == 1.7

    assert (
        classify_free_subtier("vendor/model-280b:free", 280.0, ["temperature"])
        == FreeSubTier.FREE_HEAVY
    )
    assert (
        classify_free_subtier("vendor/deepseek-r1:free", None, ["reasoning"])
        == FreeSubTier.FREE_HEAVY
    )
    assert (
        classify_free_subtier("vendor/coder-31b:free", 31.0, ["tools"])
        == FreeSubTier.FREE_WORKHORSE
    )
    assert (
        classify_free_subtier("vendor/fast-1.7b:free", 1.7, ["temperature"])
        == FreeSubTier.FREE_LIGHT
    )


@pytest.mark.asyncio
@respx.mock
async def test_catalog_sync_and_uptime_gate() -> None:
    respx.get("https://openrouter.ai/api/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "alpha/small-7b:free",
                        "name": "Alpha 7B",
                        "context_length": 32768,
                        "pricing": {"prompt": "0", "completion": "0"},
                        "supported_parameters": ["temperature"],
                    },
                    {
                        "id": "beta/fast-8b:free",
                        "name": "Beta 8B",
                        "context_length": 32768,
                        "pricing": {"prompt": "0", "completion": "0"},
                        "supported_parameters": ["temperature"],
                    },
                ]
            },
        )
    )
    respx.get("https://openrouter.ai/api/v1/key").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "limit_remaining": 12.5,
                    "free_model_daily_requests": {"remaining": 980, "limit": 1000},
                }
            },
        )
    )
    respx.get("https://openrouter.ai/api/v1/credits").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"total_credits": 12.5, "total_usage": 0.0}},
        )
    )
    respx.get("https://openrouter.ai/api/v1/models/alpha/small-7b/endpoints").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"endpoints": [{"provider_name": "p1", "uptime_last_30m": 92.0, "status": 0}]}},
        )
    )
    respx.get("https://openrouter.ai/api/v1/models/beta/fast-8b/endpoints").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"endpoints": [{"provider_name": "p2", "uptime_last_30m": 99.5, "status": 0}]}},
        )
    )

    catalog = CatalogService(health_config=HealthConfig())
    try:
        models = await catalog.sync_models()
        assert len(models) == 2
        quota = await catalog.sync_key_quota("sk-or-v1-dummy")
        assert quota.credit_remaining == 12.5
        assert quota.free_daily_remaining == 980

        healthy = await filter_healthy_models(models, catalog=catalog, min_uptime=98.0)
        assert [m.id for m in healthy] == ["beta/fast-8b:free"]

        # When all candidates are below 98.0%, fall back to highest uptime
        alpha_only = await filter_healthy_models([models[0]], catalog=catalog, min_uptime=98.0)
        assert [m.id for m in alpha_only] == ["alpha/small-7b:free"]
    finally:
        await catalog.close()


@pytest.mark.asyncio
@respx.mock
async def test_catalog_credits_overrides_inflated_key_limit() -> None:
    respx.get("https://openrouter.ai/api/v1/key").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "limit_remaining": 99.94,
                    "is_free_tier": True,
                    "free_model_daily_requests": {"remaining": 47, "limit": 50},
                }
            },
        )
    )
    respx.get("https://openrouter.ai/api/v1/credits").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"total_credits": 0, "total_usage": 0.06}},
        )
    )
    catalog = CatalogService(health_config=HealthConfig())
    try:
        quota = await catalog.sync_key_quota("sk-or-v1-dummy", force=True)
        assert quota.credit_remaining == 0.0
        assert quota.free_daily_remaining == 47
    finally:
        await catalog.close()


@pytest.mark.asyncio
async def test_circuit_breaker_and_rpm_pacer(db: DatabaseManager) -> None:
    breaker = CircuitBreaker(db, HealthConfig(circuit_breaker_failure_threshold=3))
    route = "vendor/flaky-model:free"

    assert await breaker.is_quarantined(route) is False
    assert await breaker.record_failure(route) is False
    assert await breaker.record_failure(route) is False
    assert await breaker.record_failure(route) is True
    assert await breaker.is_quarantined(route) is True

    await breaker.record_success(route, ttft_ms=250.0)
    assert await breaker.is_quarantined(route) is False

    # Fake clock pacer test: 3 RPM limit, 4th call with 0s timeout fails immediately
    now = 100.0
    pacer = FreeRPMPacer(rpm_limit=3, window_seconds=60.0, clock=lambda: now)
    assert await pacer.acquire(wait_timeout=0.0) is True
    assert await pacer.acquire(wait_timeout=0.0) is True
    assert await pacer.acquire(wait_timeout=0.0) is True
    assert await pacer.acquire(wait_timeout=0.0) is False

    now += 61.0
    assert await pacer.acquire(wait_timeout=0.0) is True
