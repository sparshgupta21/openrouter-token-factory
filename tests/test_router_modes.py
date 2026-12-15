"""Phase 3 tests: all 5 routing modes, credit-cliff downshifting, and ZDR overrides."""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from ortf.catalog import CatalogService
from ortf.config import ORTFConfig, ProviderEntryConfig, ProvidersConfig
from ortf.health import FreeRPMPacer, SessionStickiness
from ortf.models import (
    ClientTokenRecord,
    ComplexityTier,
    KeyQuotaState,
    ORTFError,
    ProfileResult,
    RoutingMode,
    SecurityReport,
    SLAProfile,
)
from ortf.router import RoutingEngine


@pytest.fixture
def mock_endpoints(respx_mock: respx.MockRouter) -> respx.MockRouter:
    respx_mock.get(
        host="openrouter.ai", path__regex=r"^/api/v1/models/[^/]+/[^/]+/endpoints$"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "endpoints": [{"provider_name": "p1", "uptime_last_30m": 99.9, "status": 0}]
                }
            },
        )
    )
    return respx_mock


@pytest.fixture
async def sample_catalog(mock_endpoints: respx.MockRouter) -> AsyncIterator[CatalogService]:
    catalog = CatalogService()
    catalog.load_models_payload(
        [
            {
                "id": "vendor/nano-3b:free",
                "name": "Nano 3B",
                "context_length": 32768,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["temperature"],
            },
            {
                "id": "vendor/coder-32b:free",
                "name": "Coder 32B",
                "context_length": 65536,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["tools", "temperature"],
            },
            {
                "id": "vendor/thinker-200b:free",
                "name": "Thinker 200B",
                "context_length": 131072,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["reasoning", "tools"],
            },
            {
                "id": "openrouter/auto-code",
                "name": "OpenRouter Auto Code",
                "context_length": 200000,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["tools", "temperature"],
            },
            {
                "id": "typesafe/jev-router",
                "name": "Jev Router",
                "context_length": 200000,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["tools", "temperature"],
            },
            {
                "id": "vendor/cheap-paid-8b",
                "name": "Cheap Paid 8B",
                "context_length": 128000,
                "pricing": {"prompt": "0.0000001", "completion": "0.0000002"},
                "supported_parameters": ["tools", "temperature"],
            },
            {
                "id": "vendor/frontier-paid-400b",
                "name": "Frontier Paid 400B",
                "context_length": 200000,
                "pricing": {"prompt": "0.000003", "completion": "0.000015"},
                "supported_parameters": ["reasoning", "tools", "temperature"],
            },
        ]
    )
    try:
        yield catalog
    finally:
        await catalog.close()


def _make_profile(tier: ComplexityTier, needs_tools: bool = False) -> ProfileResult:
    return ProfileResult(
        tier=tier,
        sla=SLAProfile.AGENTIC if needs_tools else SLAProfile.INTERACTIVE,
        needs_tools=needs_tools,
        min_context_tokens=2048,
        session_id="sess_1234",
        estimated_input_tokens=300,
    )


@pytest.mark.asyncio
async def test_auto_mode_free_harvesting_and_zdr_override(sample_catalog: CatalogService) -> None:
    cfg = ORTFConfig()
    engine = RoutingEngine(
        config=cfg,
        catalog=sample_catalog,
        pacer=FreeRPMPacer(18),
        stickiness=SessionStickiness(),
    )
    quota = KeyQuotaState(credit_remaining=5.0, free_daily_remaining=40, free_daily_limit=50)

    # Light tier harvests free model
    d_light = await engine.route(
        profile=_make_profile(ComplexityTier.LIGHT),
        security_report=SecurityReport(),
        quota=quota,
        requested_model="ortf/auto",
    )
    assert d_light.mode == RoutingMode.AUTO
    assert d_light.primary_model == "vendor/nano-3b:free"
    assert "openrouter/free" in d_light.fallback_models
    assert any(m.endswith(":floor") for m in d_light.fallback_models)

    # ZDR override blocks :free and routes to paid :floor with ZDR prefs
    d_zdr = await engine.route(
        profile=_make_profile(ComplexityTier.LIGHT),
        security_report=SecurityReport(has_sensitive_data=True, requires_zdr=True),
        quota=quota,
        requested_model="ortf/auto",
    )
    assert d_zdr.zdr_enforced is True
    assert d_zdr.provider_preferences["zdr"] is True
    assert d_zdr.provider_preferences["data_collection"] == "deny"
    assert d_zdr.primary_model.endswith(":floor")


@pytest.mark.asyncio
async def test_credit_cliff_downshifts_frontier_to_workhorse(sample_catalog: CatalogService) -> None:
    cfg = ORTFConfig()
    engine = RoutingEngine(
        config=cfg,
        catalog=sample_catalog,
        pacer=FreeRPMPacer(18),
    )
    low_quota = KeyQuotaState(credit_remaining=0.50, free_daily_remaining=0, free_daily_limit=50)

    decision = await engine.route(
        profile=_make_profile(ComplexityTier.FRONTIER, needs_tools=True),
        security_report=SecurityReport(),
        quota=low_quota,
        requested_model="ortf/auto",
    )
    assert decision.tier == ComplexityTier.WORKHORSE
    assert decision.primary_model == "vendor/cheap-paid-8b:floor"


@pytest.mark.asyncio
async def test_free_only_paid_secure_zdr_and_fast_modes(sample_catalog: CatalogService) -> None:
    cfg = ORTFConfig()
    engine = RoutingEngine(
        config=cfg,
        catalog=sample_catalog,
        pacer=FreeRPMPacer(18),
    )
    quota = KeyQuotaState(credit_remaining=10.0, free_daily_remaining=20, free_daily_limit=50)

    # free-only maps frontier -> free-heavy
    d_free = await engine.route(
        profile=_make_profile(ComplexityTier.FRONTIER),
        security_report=SecurityReport(),
        quota=quota,
        requested_model="ortf/free-only",
    )
    assert d_free.primary_model == "vendor/thinker-200b:free"
    assert "openrouter/free" in d_free.fallback_models
    assert all(not m.endswith(":floor") for m in d_free.fallback_models)

    # free-only raises 429 when daily quota == 0
    with pytest.raises(ORTFError) as exc:
        await engine.route(
            profile=_make_profile(ComplexityTier.LIGHT),
            security_report=SecurityReport(),
            quota=KeyQuotaState(credit_remaining=0.0, free_daily_remaining=0, free_daily_limit=50),
            requested_model="ortf/free-only",
        )
    assert exc.value.status_code == 429
    assert exc.value.code == "free_daily_quota_exhausted"

    # paid excludes :free
    d_paid = await engine.route(
        profile=_make_profile(ComplexityTier.NANO),
        security_report=SecurityReport(),
        quota=quota,
        requested_model="ortf/paid",
    )
    assert d_paid.primary_model == "vendor/cheap-paid-8b:floor"
    assert d_paid.provider_preferences["sort"] == "price"

    # secure-zdr enforces ZDR + deny data collection
    d_sec = await engine.route(
        profile=_make_profile(ComplexityTier.WORKHORSE),
        security_report=SecurityReport(),
        quota=quota,
        requested_model="ortf/secure-zdr",
    )
    assert d_sec.zdr_enforced is True
    assert d_sec.provider_preferences["zdr"] is True
    assert d_sec.provider_preferences["data_collection"] == "deny"

    # fast injects latency/throughput prefs
    d_fast = await engine.route(
        profile=_make_profile(ComplexityTier.LIGHT),
        security_report=SecurityReport(),
        quota=quota,
        requested_model="ortf/fast",
    )
    assert d_fast.provider_preferences["sort"] == "latency"
    assert d_fast.provider_preferences["preferred_max_latency"] == {"p90": 1.2}
    assert d_fast.provider_preferences["preferred_min_throughput"] == {"p50": 60}

    # Token mode restriction returns 403
    restricted = ClientTokenRecord(
        token_id="tok_1",
        name="free-client",
        allowed_modes=[RoutingMode.FREE_ONLY],
    )
    with pytest.raises(ORTFError) as perm_exc:
        await engine.route(
            profile=_make_profile(ComplexityTier.LIGHT),
            security_report=SecurityReport(),
            quota=quota,
            requested_model="ortf/paid",
            token_record=restricted,
        )
    assert perm_exc.value.status_code == 403


@pytest.mark.asyncio
async def test_auto_mode_zero_balance_routes_all_tiers_to_free(
    sample_catalog: CatalogService,
) -> None:
    cfg = ORTFConfig()
    engine = RoutingEngine(
        config=cfg,
        catalog=sample_catalog,
        pacer=FreeRPMPacer(18),
    )
    zero_quota = KeyQuotaState(credit_remaining=0.0, free_daily_remaining=47, free_daily_limit=50)

    decision = await engine.route(
        profile=_make_profile(ComplexityTier.FRONTIER, needs_tools=True),
        security_report=SecurityReport(),
        quota=zero_quota,
        requested_model="ortf/auto",
    )
    assert decision.primary_model == "vendor/thinker-200b:free"
    assert decision.estimated_cost_usd == 0.0
    assert all(not m.endswith(":floor") for m in decision.fallback_models)


@pytest.mark.asyncio
async def test_router_clamps_max_tokens_to_model_context(
    mock_endpoints: respx.MockRouter,
) -> None:
    cfg = ORTFConfig()
    cat = CatalogService()
    cat.load_models_payload(
        [
            {
                "id": "vendor/compact-7b:free",
                "name": "Compact 7B",
                "context_length": 4096,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["temperature"],
            }
        ]
    )
    engine = RoutingEngine(config=cfg, catalog=cat, pacer=FreeRPMPacer(18))
    profile = ProfileResult(
        tier=ComplexityTier.WORKHORSE,
        sla=SLAProfile.INTERACTIVE,
        min_context_tokens=2048,
        session_id="sess_clamp",
        estimated_input_tokens=3000,
    )
    decision = await engine.route(
        profile=profile,
        security_report=SecurityReport(),
        quota=KeyQuotaState(credit_remaining=0.0, free_daily_remaining=20),
        requested_model="ortf/free-only",
        requested_max_tokens=4096,
    )
    assert decision.max_tokens <= 4096 - 3000 - 64


@pytest.mark.asyncio
async def test_fast_mode_respects_zdr_and_worst_case_cost_includes_paid_fallbacks(
    sample_catalog: CatalogService,
) -> None:
    cfg = ORTFConfig()
    cat = sample_catalog
    cat.load_models_payload(
        [
            *[m.model_dump() for m in cat.models],
            {
                "id": "vendor/unknown-price-paid",
                "name": "Unknown Price Paid",
                "context_length": 32768,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["temperature", "tools"],
            },
        ]
    )
    engine = RoutingEngine(config=cfg, catalog=cat, pacer=FreeRPMPacer(18))
    quota = KeyQuotaState(credit_remaining=10.0, free_daily_remaining=20, free_daily_limit=50)

    # FAST mode with requires_zdr=True must enforce ZDR and exclude :free
    zdr_report = SecurityReport(has_sensitive_data=True, requires_zdr=True)
    d_fast_zdr = await engine.route(
        profile=_make_profile(ComplexityTier.LIGHT),
        security_report=zdr_report,
        quota=quota,
        requested_model="ortf/fast",
    )
    assert d_fast_zdr.zdr_enforced is True
    assert d_fast_zdr.provider_preferences["zdr"] is True
    assert d_fast_zdr.provider_preferences["data_collection"] == "deny"
    assert not d_fast_zdr.primary_model.endswith(":free")

    # AUTO with positive balance and paid fallback must reserve > $0 (worst-case across primary + fallbacks)
    d_auto_paid_fb = await engine.route(
        profile=_make_profile(ComplexityTier.LIGHT),
        security_report=SecurityReport(),
        quota=quota,
        requested_model="ortf/auto",
    )
    assert d_auto_paid_fb.primary_model.endswith(":free")
    assert any(not m.endswith(":free") for m in d_auto_paid_fb.fallback_models)
    assert d_auto_paid_fb.estimated_cost_usd > 0.0

    # Non-free model with 0/unknown listed pricing must NOT count as $0
    d_unknown = await engine.route(
        profile=_make_profile(ComplexityTier.LIGHT),
        security_report=SecurityReport(),
        quota=quota,
        requested_model="vendor/unknown-price-paid",
    )
    assert d_unknown.estimated_cost_usd > 0.0


@pytest.mark.parametrize(
    ("mode", "requires_zdr", "is_private", "has_openrouter_key", "expected_provider"),
    [
        ("ortf/fast", True, False, True, "openrouter"),
        ("ortf/secure-zdr", False, False, True, "openrouter"),
        ("ortf/auto", True, False, False, None),
        ("ortf/auto", True, True, False, "secondary"),
        ("ortf/free-only", True, False, True, None),
    ],
)
async def test_zdr_secondary_provider_must_be_private(
    mode: str,
    requires_zdr: bool,
    is_private: bool,
    has_openrouter_key: bool,
    expected_provider: str | None,
) -> None:
    catalog = CatalogService()
    engine = RoutingEngine(
        config=ORTFConfig(),
        catalog=catalog,
        pacer=FreeRPMPacer(18),
        providers_config=ProvidersConfig(
            primary_provider="secondary",
            providers={
                "secondary": ProviderEntryConfig(
                    enabled=True,
                    base_url="https://secondary.example",
                    is_private_local=is_private,
                )
            },
        ),
        has_openrouter_key=has_openrouter_key,
    )
    try:
        with respx.mock:
            if expected_provider is None:
                with pytest.raises(ORTFError, match="ZDR"):
                    await engine.route(
                        profile=_make_profile(ComplexityTier.LIGHT),
                        security_report=SecurityReport(requires_zdr=requires_zdr),
                        quota=KeyQuotaState(credit_remaining=5.0),
                        requested_model=mode,
                    )
                return
            decision = await engine.route(
                profile=_make_profile(ComplexityTier.LIGHT),
                security_report=SecurityReport(requires_zdr=requires_zdr),
                quota=KeyQuotaState(credit_remaining=5.0),
                requested_model=mode,
            )
        assert decision.provider_name == expected_provider
        assert decision.zdr_enforced
        if expected_provider == "openrouter":
            assert decision.provider_preferences["zdr"] is True
            assert decision.provider_preferences["data_collection"] == "deny"
    finally:
        await catalog.close()


@pytest.mark.parametrize(
    ("slug", "prices", "expected_cost"),
    [
        ("openrouter/auto", {}, 0.0024),
        ("openrouter/auto", {"prompt": "", "completion": ""}, 0.0024),
        ("vendor/paid", {"prompt": "", "completion": "0.000001"}, 0.0024),
        ("vendor/basic:free", {}, 0.0024),
        ("vendor/basic:free", {"prompt": "0", "completion": "0"}, 0.0),
    ],
)
async def test_budget_uses_baseline_for_missing_catalog_prices(
    slug: str, prices: dict[str, str], expected_cost: float
) -> None:
    catalog = CatalogService()
    catalog.load_models_payload([{"id": slug, "pricing": prices}])
    engine = RoutingEngine(config=ORTFConfig(), catalog=catalog, pacer=FreeRPMPacer(18))
    try:
        with respx.mock(assert_all_called=False) as mock_router:
            mock_router.get(url__startswith="https://openrouter.ai/api/v1/models/").mock(
                return_value=httpx.Response(200, json={"data": {"endpoints": []}})
            )
            decision = await engine.route(
                profile=_make_profile(ComplexityTier.LIGHT),
                security_report=SecurityReport(),
                quota=KeyQuotaState(credit_remaining=0.0 if slug.endswith(":free") else 5.0),
                requested_model="ortf/free-only" if slug.endswith(":free") else "ortf/fast",
                requested_max_tokens=100,
                acquire_pacer=False,
            )
        assert decision.primary_model == slug
        assert decision.estimated_cost_usd == pytest.approx(expected_cost)
    finally:
        await catalog.close()
