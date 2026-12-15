"""Mode-aware routing for OpenRouter and secondary providers."""

from __future__ import annotations

from typing import Any

from ortf.catalog import CatalogService
from ortf.config import ORTFConfig, ProviderEntryConfig, ProvidersConfig
from ortf.health import (
    CircuitBreaker,
    FreeRPMPacer,
    SessionStickiness,
    filter_healthy_models,
)
from ortf.models import (
    ClientTokenRecord,
    ComplexityTier,
    FreeSubTier,
    KeyQuotaState,
    ModelInfo,
    ORTFError,
    ProfileResult,
    RouteDecision,
    RoutingMode,
    SecurityReport,
)

VIRTUAL_MODEL_ALIASES: dict[str, RoutingMode] = {
    "ortf/auto": RoutingMode.AUTO,
    "ortf/free-only": RoutingMode.FREE_ONLY,
    "ortf/paid": RoutingMode.PAID,
    "ortf/secure-zdr": RoutingMode.SECURE_ZDR,
    "ortf/fast": RoutingMode.FAST,
    "ortf/phantomgpu": RoutingMode.PHANTOMGPU,
}


def _supports_capabilities(model: ModelInfo, profile: ProfileResult) -> bool:
    if model.context_length < profile.min_context_tokens:
        return False
    params = {p.lower() for p in model.supported_parameters}
    if profile.needs_tools and "tools" not in params:
        return False
    if profile.needs_vision and "vision" not in params and "image" not in params:
        # OpenRouter sometimes omits explicit "vision" from supported_parameters on multimodal slugs;
        # check model name/id for multimodal/vl/vision indicators as a secondary signal.
        ident = f"{model.id} {model.name}".lower()
        if not any(tag in ident for tag in ("vision", "vl", "gpt-4o", "claude-3", "gemini", "pixtral")):
            return False
    return True


def _rank_paid_for_tier(models: list[ModelInfo], tier: ComplexityTier) -> list[ModelInfo]:
    """Order capable paid models appropriately for the complexity tier without hardcoded slugs."""

    def total_price(m: ModelInfo) -> float:
        return m.prompt_price + m.completion_price

    if tier == ComplexityTier.FRONTIER:
        # Prefer large / reasoning-capable / flagship-band models while keeping price sensible
        def frontier_key(m: ModelInfo) -> tuple[int, float, float]:
            params = {p.lower() for p in m.supported_parameters}
            has_reasoning = 0 if "reasoning" in params else 1
            param_b = -(m.estimated_params_b or 0.0)
            return (has_reasoning, param_b, total_price(m))

        return sorted(models, key=frontier_key)

    if tier == ComplexityTier.WORKHORSE:
        # Balance mid-size / tool-ready capability and low cost
        return sorted(models, key=lambda m: (total_price(m), -(m.estimated_params_b or 0.0)))

    # nano / light: minimize cost first
    return sorted(models, key=lambda m: (total_price(m), m.context_length))


def _with_floor_suffix(model_id: str) -> str:
    if ":" in model_id or model_id.startswith("openrouter/"):
        return model_id
    return f"{model_id}:floor"


def _subtier_for_complexity(tier: ComplexityTier) -> FreeSubTier:
    if tier in (ComplexityTier.NANO, ComplexityTier.LIGHT):
        return FreeSubTier.FREE_LIGHT
    if tier == ComplexityTier.WORKHORSE:
        return FreeSubTier.FREE_WORKHORSE
    return FreeSubTier.FREE_HEAVY


def _next_lower_subtier(subtier: FreeSubTier) -> FreeSubTier | None:
    if subtier == FreeSubTier.FREE_HEAVY:
        return FreeSubTier.FREE_WORKHORSE
    if subtier == FreeSubTier.FREE_WORKHORSE:
        return FreeSubTier.FREE_LIGHT
    return None


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


class RoutingEngine:
    """Selects primary model, fallback chain, and OpenRouter provider preferences by mode."""

    def __init__(
        self,
        *,
        config: ORTFConfig,
        catalog: CatalogService,
        pacer: FreeRPMPacer,
        circuit_breaker: CircuitBreaker | None = None,
        stickiness: SessionStickiness | None = None,
        providers_config: ProvidersConfig | None = None,
        has_openrouter_key: bool = True,
    ) -> None:
        self.config = config
        self.catalog = catalog
        self.pacer = pacer
        self.circuit_breaker = circuit_breaker
        self.stickiness = stickiness
        self.providers_config = providers_config
        self.has_openrouter_key = has_openrouter_key

    def _select_secondary_provider(
        self, *, require_private: bool, provider_name: str | None = None
    ) -> tuple[str, ProviderEntryConfig] | None:
        if self.providers_config is None:
            return None
        providers = self.providers_config.providers
        primary = self.providers_config.primary_provider
        names = [provider_name] if provider_name else list(providers)
        if provider_name is None and primary != "openrouter" and primary in providers:
            names.remove(primary)
            names.insert(0, primary)
        for name in names:
            entry = providers.get(name)
            if (
                entry
                and entry.enabled
                and entry.type == "openai_compat"
                and (entry.is_private_local or not require_private)
            ):
                return name, entry
        return None

    def _clamp_max_tokens(
        self,
        model_id: str,
        profile: ProfileResult,
        max_tokens: int,
    ) -> int:
        base_id = model_id.split(":floor", 1)[0]
        info = self.catalog.models_by_id.get(model_id) or self.catalog.models_by_id.get(base_id)
        if info is None or info.context_length <= 0:
            return max_tokens
        available = info.context_length - profile.estimated_input_tokens - 64
        if available >= 64:
            return min(max_tokens, available)
        return max_tokens

    def _estimate_slug_cost_usd(
        self, slug: str, input_tokens: int, max_tokens: int
    ) -> float:
        if slug == "openrouter/free":
            return 0.0
        base_id = slug.split(":floor", 1)[0]
        info = self.catalog.models_by_id.get(slug) or self.catalog.models_by_id.get(base_id)
        if info is not None and info.has_known_prices:
            return self._estimate_cost_usd(info, input_tokens, max_tokens)
        # Conservative baseline for paid or unknown-price models (never silently $0)
        p_rate = self.config.routing.flagship_baseline_prompt_per_1m / 1_000_000.0
        c_rate = self.config.routing.flagship_baseline_completion_per_1m / 1_000_000.0
        return (input_tokens * p_rate) + (max_tokens * c_rate)

    def _finalize_decision(
        self,
        *,
        decision: RouteDecision,
        profile: ProfileResult,
    ) -> RouteDecision:
        decision.max_tokens = self._clamp_max_tokens(
            decision.primary_model, profile, decision.max_tokens
        )
        if decision.provider_name == "openrouter":
            candidates = _dedupe_preserve_order(
                [decision.primary_model, *decision.fallback_models]
            )
            decision.estimated_cost_usd = max(
                (
                    self._estimate_slug_cost_usd(
                        slug, profile.estimated_input_tokens, decision.max_tokens
                    )
                    for slug in candidates
                ),
                default=0.0,
            )
        if self.stickiness is not None:
            self.stickiness.pin_model(profile.session_id, decision.primary_model)
        return decision

    def resolve_mode(
        self,
        *,
        requested_model: str | None,
        header_mode: str | None,
        token_record: ClientTokenRecord | None = None,
    ) -> RoutingMode:
        """Resolve mode from `X-ORTF-Mode` -> virtual model alias -> `default_mode`."""
        resolved: RoutingMode | None = None
        if header_mode:
            try:
                resolved = RoutingMode(header_mode.strip().lower())
            except ValueError as exc:
                raise ORTFError(
                    status_code=400,
                    message=f"Unsupported X-ORTF-Mode '{header_mode}'.",
                    error_type="invalid_request_error",
                    code="invalid_routing_mode",
                ) from exc
        elif requested_model and requested_model.strip() in VIRTUAL_MODEL_ALIASES:
            resolved = VIRTUAL_MODEL_ALIASES[requested_model.strip()]
        else:
            resolved = self.config.routing.default_mode

        if token_record is not None and resolved not in token_record.allowed_modes:
            raise ORTFError(
                status_code=403,
                message=f"Token '{token_record.name}' is not authorized for mode '{resolved.value}'.",
                error_type="permission_error",
                code="mode_not_allowed",
            )
        return resolved

    def _sla_provider_prefs(self, profile: ProfileResult) -> dict[str, Any]:
        sla_cfg = self.config.health.sla_profiles.get(profile.sla.value)
        prefs: dict[str, Any] = {}
        if sla_cfg is not None:
            if sla_cfg.preferred_max_latency_p90 is not None:
                prefs["preferred_max_latency"] = {"p90": sla_cfg.preferred_max_latency_p90}
            if sla_cfg.preferred_min_throughput_p50 is not None:
                prefs["preferred_min_throughput"] = {"p50": sla_cfg.preferred_min_throughput_p50}
        return prefs

    def _estimate_cost_usd(self, model: ModelInfo | None, input_tokens: int, max_tokens: int) -> float:
        if model is None or model.is_free:
            return 0.0
        return (input_tokens * model.prompt_price) + (max_tokens * model.completion_price)

    async def _build_free_chain(
        self,
        *,
        tier: ComplexityTier,
        profile: ProfileResult,
    ) -> list[ModelInfo]:
        target_subtier = _subtier_for_complexity(tier)
        primary_pool = [
            m
            for m in self.catalog.free_models(target_subtier)
            if _supports_capabilities(m, profile)
        ]
        # Relax capability filter if no sub-tier model declared `tools` metadata explicitly
        if not primary_pool:
            primary_pool = [
                m
                for m in self.catalog.free_models(target_subtier)
                if m.context_length >= profile.min_context_tokens
            ]

        lower_subtier = _next_lower_subtier(target_subtier)
        secondary_pool: list[ModelInfo] = []
        if lower_subtier is not None:
            secondary_pool = [
                m
                for m in self.catalog.free_models(lower_subtier)
                if m.context_length >= profile.min_context_tokens
            ]

        if not primary_pool and not secondary_pool:
            # Any compatible free model
            primary_pool = [
                m
                for m in self.catalog.free_models()
                if m.context_length >= profile.min_context_tokens
            ]

        healthy_primary = await filter_healthy_models(
            primary_pool,
            catalog=self.catalog,
            circuit_breaker=self.circuit_breaker,
            min_uptime=self.config.health.min_uptime_last_30m,
        )
        healthy_secondary = await filter_healthy_models(
            secondary_pool,
            catalog=self.catalog,
            circuit_breaker=self.circuit_breaker,
            min_uptime=self.config.health.min_uptime_last_30m,
        )

        # Prefer session-sticky model if still healthy in primary pool
        if self.stickiness is not None:
            pinned = self.stickiness.get_pinned_model(profile.session_id)
            if pinned:
                for idx, m in enumerate(healthy_primary):
                    if m.id == pinned:
                        healthy_primary.insert(0, healthy_primary.pop(idx))
                        break

        chain: list[ModelInfo] = []
        chain.extend(healthy_primary[:2])
        if healthy_secondary:
            chain.append(healthy_secondary[0])
        return chain

    async def _build_paid_candidates(
        self,
        *,
        tier: ComplexityTier,
        profile: ProfileResult,
    ) -> list[ModelInfo]:
        capable = [
            m for m in self.catalog.paid_models() if _supports_capabilities(m, profile)
        ]
        if not capable:
            capable = [
                m
                for m in self.catalog.paid_models()
                if m.context_length >= profile.min_context_tokens
            ]

        ranked = _rank_paid_for_tier(capable, tier)
        healthy = await filter_healthy_models(
            ranked,
            catalog=self.catalog,
            circuit_breaker=self.circuit_breaker,
            min_uptime=self.config.health.min_uptime_last_30m,
        )

        if self.stickiness is not None:
            pinned = self.stickiness.get_pinned_model(profile.session_id)
            if pinned:
                pinned_base = pinned.split(":floor", 1)[0]
                for idx, m in enumerate(healthy):
                    if m.id == pinned_base:
                        healthy.insert(0, healthy.pop(idx))
                        break
        return healthy

    async def route(
        self,
        *,
        profile: ProfileResult,
        security_report: SecurityReport,
        quota: KeyQuotaState,
        requested_model: str | None = None,
        header_mode: str | None = None,
        token_record: ClientTokenRecord | None = None,
        requested_max_tokens: int | None = None,
        acquire_pacer: bool = True,
        openrouter_only: bool = False,
    ) -> RouteDecision:
        """Compute a `RouteDecision` implementing the mode matrix from Section 6.8."""
        mode = self.resolve_mode(
            requested_model=requested_model,
            header_mode=header_mode,
            token_record=token_record,
        )

        effective_tier = profile.tier
        max_tokens = requested_max_tokens or self.config.routing.default_max_tokens_by_tier.get(
            effective_tier.value, 1500
        )

        requires_zdr = security_report.requires_zdr or mode == RoutingMode.SECURE_ZDR
        explicit_relay = mode == RoutingMode.PHANTOMGPU
        use_secondary = explicit_relay or (
            self.providers_config is not None
            and (
                self.providers_config.primary_provider != "openrouter"
                or not self.has_openrouter_key
            )
        )
        if use_secondary and not openrouter_only:
            provider_name = "phantomgpu" if explicit_relay else None
            sec = self._select_secondary_provider(
                require_private=requires_zdr, provider_name=provider_name
            )
            if sec is not None:
                sec_name, sec_cfg = sec
                sec_model = (
                    sec_cfg.tier_mapping.get(effective_tier.value)
                    or sec_cfg.default_model
                    or (requested_model or "default")
                )
                return self._finalize_decision(
                    decision=RouteDecision(
                        provider_name=sec_name,
                        mode=mode,
                        tier=effective_tier,
                        primary_model=sec_model,
                        fallback_models=[sec_model],
                        provider_preferences={},
                        max_tokens=max_tokens,
                        zdr_enforced=sec_cfg.is_private_local,
                        estimated_cost_usd=0.0,
                    ),
                    profile=profile,
                )

        if explicit_relay:
            if self._select_secondary_provider(
                require_private=False, provider_name="phantomgpu"
            ) is None:
                raise ORTFError(
                    503,
                    "Enable the phantomgpu provider in ORTF's providers.yaml.",
                    "ortf_configuration_error",
                    "phantomgpu_disabled",
                )
            raise ORTFError(
                status_code=503,
                message="ZDR routing through phantomgpu requires `is_private_local: true`.",
                error_type="ortf_configuration_error",
                code="zdr_provider_unavailable",
            )

        if requires_zdr and not self.has_openrouter_key:
            raise ORTFError(
                status_code=503,
                message="ZDR routing requires OpenRouter credentials or a private provider.",
                error_type="ortf_configuration_error",
                code="zdr_provider_unavailable",
            )

        # MODE: free-only
        if mode == RoutingMode.FREE_ONLY:
            if requires_zdr:
                raise ORTFError(
                    status_code=400,
                    message="The free-only mode cannot guarantee ZDR.",
                    error_type="invalid_request_error",
                    code="zdr_unavailable_in_free_only",
                )
            if quota.free_daily_remaining <= 0:
                raise ORTFError(
                    status_code=429,
                    message="OpenRouter daily `:free` request quota exhausted.",
                    error_type="rate_limit_error",
                    code="free_daily_quota_exhausted",
                )
            if acquire_pacer:
                acquired = await self.pacer.acquire(wait_timeout=10.0)
                if not acquired:
                    raise ORTFError(
                        status_code=429,
                        message="Local 18-RPM `:free` pacer saturated; retry shortly.",
                        error_type="rate_limit_error",
                        code="free_rpm_saturated",
                    )

            free_chain = await self._build_free_chain(tier=effective_tier, profile=profile)
            candidate_ids = _dedupe_preserve_order(
                [m.id for m in free_chain] + ["openrouter/free"]
            )
            primary = candidate_ids[0]
            return self._finalize_decision(
                decision=RouteDecision(
                    provider_name="openrouter",
                    mode=mode,
                    tier=effective_tier,
                    primary_model=primary,
                    fallback_models=candidate_ids,
                    provider_preferences={},
                    max_tokens=max_tokens,
                    zdr_enforced=False,
                    estimated_cost_usd=0.0,
                ),
                profile=profile,
            )

        # MODE: secure-zdr
        if mode == RoutingMode.SECURE_ZDR:
            paid = await self._build_paid_candidates(tier=effective_tier, profile=profile)
            candidates = _dedupe_preserve_order(
                [_with_floor_suffix(m.id) for m in paid[:3]] or ["openrouter/auto"]
            )
            prefs = {"zdr": True, "data_collection": "deny", "sort": "price"}
            primary_info = paid[0] if paid else None
            return self._finalize_decision(
                decision=RouteDecision(
                    provider_name="openrouter",
                    mode=mode,
                    tier=effective_tier,
                    primary_model=candidates[0],
                    fallback_models=candidates,
                    provider_preferences=prefs,
                    max_tokens=max_tokens,
                    zdr_enforced=True,
                    estimated_cost_usd=self._estimate_cost_usd(
                        primary_info, profile.estimated_input_tokens, max_tokens
                    ),
                ),
                profile=profile,
            )

        # MODE: fast
        if mode == RoutingMode.FAST:
            use_free = (
                not security_report.requires_zdr
                and quota.credit_remaining is not None
                and quota.credit_remaining <= 0.0
            )
            if use_free:
                if acquire_pacer and not await self.pacer.acquire(wait_timeout=10.0):
                    raise ORTFError(
                        status_code=429,
                        message="Local `:free` pacer saturated in fast mode with $0 balance.",
                        error_type="rate_limit_error",
                        code="free_rpm_saturated",
                    )
                fast_free = await self._build_free_chain(
                    tier=ComplexityTier.NANO, profile=profile
                )
                candidates = _dedupe_preserve_order(
                    [m.id for m in fast_free] + ["openrouter/free"]
                )
                primary_info: ModelInfo | None = fast_free[0] if fast_free else None
            else:
                paid = await self._build_paid_candidates(tier=effective_tier, profile=profile)
                candidates = _dedupe_preserve_order(
                    [m.id for m in paid[:3]] or ["openrouter/auto"]
                )
                primary_info = paid[0] if paid else None

            prefs: dict[str, Any] = {
                "sort": "latency",
                "preferred_max_latency": {"p90": 1.2},
                "preferred_min_throughput": {"p50": 60},
            }
            if security_report.requires_zdr:
                prefs["zdr"] = True
                prefs["data_collection"] = "deny"
            return self._finalize_decision(
                decision=RouteDecision(
                    provider_name="openrouter",
                    mode=mode,
                    tier=effective_tier,
                    primary_model=candidates[0],
                    fallback_models=candidates,
                    provider_preferences=prefs,
                    max_tokens=max_tokens,
                    zdr_enforced=security_report.requires_zdr,
                    estimated_cost_usd=self._estimate_cost_usd(
                        primary_info, profile.estimated_input_tokens, max_tokens
                    ),
                ),
                profile=profile,
            )

        # MODE: paid
        if mode == RoutingMode.PAID:
            paid = await self._build_paid_candidates(tier=effective_tier, profile=profile)
            candidates = _dedupe_preserve_order(
                [_with_floor_suffix(m.id) for m in paid[:3]] or ["openrouter/auto"]
            )
            prefs = {"sort": "price", **self._sla_provider_prefs(profile)}
            if security_report.requires_zdr:
                prefs["zdr"] = True
                prefs["data_collection"] = "deny"
            primary_info = paid[0] if paid else None
            return self._finalize_decision(
                decision=RouteDecision(
                    provider_name="openrouter",
                    mode=mode,
                    tier=effective_tier,
                    primary_model=candidates[0],
                    fallback_models=candidates,
                    provider_preferences=prefs,
                    max_tokens=max_tokens,
                    zdr_enforced=security_report.requires_zdr,
                    estimated_cost_usd=self._estimate_cost_usd(
                        primary_info, profile.estimated_input_tokens, max_tokens
                    ),
                ),
                profile=profile,
            )

        # MODE: auto (default)
        # 0. Zero-Balance Account Guard: route all tiers to `:free` instead of failing with 402
        if (
            quota.credit_remaining is not None
            and quota.credit_remaining <= 0.0
            and not security_report.requires_zdr
        ):
            if quota.free_daily_remaining <= 0:
                raise ORTFError(
                    status_code=429,
                    message="OpenRouter credit balance is $0.00 and daily `:free` quota is exhausted.",
                    error_type="rate_limit_error",
                    code="free_daily_quota_exhausted",
                )
            if acquire_pacer and not await self.pacer.acquire(wait_timeout=10.0):
                raise ORTFError(
                    status_code=429,
                    message="Local 18-RPM `:free` pacer saturated on $0 account; retry shortly.",
                    error_type="rate_limit_error",
                    code="free_rpm_saturated",
                )
            free_chain = await self._build_free_chain(tier=effective_tier, profile=profile)
            candidates = _dedupe_preserve_order(
                [m.id for m in free_chain] + ["openrouter/free"]
            )
            return self._finalize_decision(
                decision=RouteDecision(
                    provider_name="openrouter",
                    mode=mode,
                    tier=effective_tier,
                    primary_model=candidates[0],
                    fallback_models=candidates,
                    provider_preferences={},
                    max_tokens=max_tokens,
                    zdr_enforced=False,
                    estimated_cost_usd=0.0,
                ),
                profile=profile,
            )

        # 1. Credit-Cliff Check
        if (
            quota.credit_remaining is not None
            and quota.credit_remaining < self.config.routing.credit_cliff_usd
            and effective_tier == ComplexityTier.FRONTIER
        ):
            effective_tier = ComplexityTier.WORKHORSE
            max_tokens = requested_max_tokens or self.config.routing.default_max_tokens_by_tier.get(
                effective_tier.value, 4096
            )

        # 2. ZDR Override -> Paid ZDR models only
        if security_report.requires_zdr:
            paid = await self._build_paid_candidates(tier=effective_tier, profile=profile)
            candidates = _dedupe_preserve_order(
                [_with_floor_suffix(m.id) for m in paid[:3]] or ["openrouter/auto"]
            )
            prefs = {"zdr": True, "data_collection": "deny", "sort": "price"}
            primary_info = paid[0] if paid else None
            return self._finalize_decision(
                decision=RouteDecision(
                    provider_name="openrouter",
                    mode=mode,
                    tier=effective_tier,
                    primary_model=candidates[0],
                    fallback_models=candidates,
                    provider_preferences=prefs,
                    max_tokens=max_tokens,
                    zdr_enforced=True,
                    estimated_cost_usd=self._estimate_cost_usd(
                        primary_info, profile.estimated_input_tokens, max_tokens
                    ),
                ),
                profile=profile,
            )

        paid = await self._build_paid_candidates(tier=effective_tier, profile=profile)
        cheapest_paid_floor = _with_floor_suffix(paid[0].id) if paid else "openrouter/auto"

        # 3. Free Quota Harvesting
        harvest_tiers = {ComplexityTier.NANO, ComplexityTier.LIGHT}
        if self.config.routing.prefer_free_for_code_in_auto:
            harvest_tiers.add(ComplexityTier.WORKHORSE)

        if (
            effective_tier in harvest_tiers
            and quota.free_daily_remaining > self.config.routing.free_quota_reserve_buffer
        ):
            free_chain = await self._build_free_chain(tier=effective_tier, profile=profile)
            if free_chain:
                pacer_ok = True if not acquire_pacer else await self.pacer.acquire(wait_timeout=10.0)
                if pacer_ok:
                    candidates = _dedupe_preserve_order(
                        [free_chain[0].id, "openrouter/free", cheapest_paid_floor]
                    )
                    return self._finalize_decision(
                        decision=RouteDecision(
                            provider_name="openrouter",
                            mode=mode,
                            tier=effective_tier,
                            primary_model=candidates[0],
                            fallback_models=candidates,
                            provider_preferences={},
                            max_tokens=max_tokens,
                            zdr_enforced=False,
                            estimated_cost_usd=0.0,
                        ),
                        profile=profile,
                    )

        # 4. Paid `:floor` Path
        candidates = _dedupe_preserve_order(
            [_with_floor_suffix(m.id) for m in paid[:3]] or ["openrouter/auto"]
        )
        prefs = {"sort": "price", **self._sla_provider_prefs(profile)}
        primary_info = paid[0] if paid else None
        return self._finalize_decision(
            decision=RouteDecision(
                provider_name="openrouter",
                mode=mode,
                tier=effective_tier,
                primary_model=candidates[0],
                fallback_models=candidates,
                provider_preferences=prefs,
                max_tokens=max_tokens,
                zdr_enforced=False,
                estimated_cost_usd=self._estimate_cost_usd(
                    primary_info, profile.estimated_input_tokens, max_tokens
                ),
            ),
            profile=profile,
        )
