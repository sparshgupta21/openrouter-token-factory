"""FastAPI OpenAI-compatible routing proxy (`/v1/chat/completions`, `/v1/models`, `/v1/ortf/stats`, `/health`)."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from anyio import CancelScope
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.types import Receive, Scope, Send

from ortf import __version__
from ortf.adapters.openai_compat import OpenAICompatAdapter
from ortf.adapters.openrouter import OpenRouterAdapter
from ortf.cache import PromptCache
from ortf.catalog import CatalogService
from ortf.compressor import PromptCompressor, count_text_tokens
from ortf.config import (
    ORTFConfig,
    ProvidersConfig,
    get_ortf_home,
    load_config,
    load_providers_config,
)
from ortf.dashboard import DASHBOARD_HTML
from ortf.db import DatabaseManager
from ortf.health import CircuitBreaker, FreeRPMPacer, SessionStickiness
from ortf.models import ORTFError, PIIAction, RoutingMode, SecurityReport
from ortf.profiler import IntentProfiler
from ortf.router import VIRTUAL_MODEL_ALIASES, RoutingEngine
from ortf.security import SecurityEngine, rehydrate_text
from ortf.vault import (
    BudgetGuard,
    authenticate_bearer_header,
    check_daily_budget,
    load_master_api_key,
)

logger = logging.getLogger(__name__)


@dataclass
class ProxyState:
    config: ORTFConfig
    providers_config: ProvidersConfig
    db: DatabaseManager
    catalog: CatalogService
    pacer: FreeRPMPacer
    circuit_breaker: CircuitBreaker
    stickiness: SessionStickiness
    security: SecurityEngine
    compressor: PromptCompressor
    cache: PromptCache
    profiler: IntentProfiler
    router: RoutingEngine
    openrouter_adapter: OpenRouterAdapter
    secondary_adapters: dict[str, OpenAICompatAdapter]
    budget_guard: BudgetGuard


def _compute_baseline_cost(
    config: ORTFConfig, prompt_tokens: int, completion_tokens: int
) -> float:
    p_rate = config.routing.flagship_baseline_prompt_per_1m / 1_000_000.0
    c_rate = config.routing.flagship_baseline_completion_per_1m / 1_000_000.0
    return (prompt_tokens * p_rate) + (completion_tokens * c_rate)


def _compute_actual_cost(
    config: ORTFConfig,
    catalog: CatalogService,
    selected_model: str,
    prompt_tokens: int,
    completion_tokens: int,
    usage: dict[str, Any] | None = None,
) -> float:
    if isinstance(usage, dict):
        for cost_key in ("cost", "total_cost"):
            raw_cost = usage.get(cost_key)
            if isinstance(raw_cost, (int, float)) and raw_cost >= 0:
                return float(raw_cost)
    base_id = selected_model.split(":floor", 1)[0]
    info = catalog.models_by_id.get(base_id) or catalog.models_by_id.get(selected_model)
    if selected_model == "openrouter/free" or (
        info is not None and info.is_free and info.has_known_prices
    ):
        return 0.0
    if info is not None and info.has_known_prices:
        return (prompt_tokens * info.prompt_price) + (completion_tokens * info.completion_price)
    # Use the flagship baseline when catalog pricing is unavailable.
    return _compute_baseline_cost(config, prompt_tokens, completion_tokens)


def _pii_header_badge(report: SecurityReport, zdr_enforced: bool) -> str:
    if report.blocked:
        return "BLOCKED"
    if report.redaction_map:
        return "REDACTED"
    if report.requires_zdr or zdr_enforced:
        return "ZDR_UPGRADED" if report.has_sensitive_data else "NONE"
    return "NONE"


def _rehydrate_completion_payload(
    response_payload: dict[str, Any], redaction_map: dict[str, str]
) -> dict[str, Any]:
    """Restore redacted placeholders in user-facing message content, never inside tool arguments."""
    if not redaction_map:
        return response_payload
    for choice in response_payload.get("choices") or []:
        msg = choice.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            msg["content"] = rehydrate_text(msg["content"], redaction_map)
    return response_payload


_PARTIAL_PLACEHOLDER_RE = re.compile(r"\[(?:O(?:R(?:T(?:F(?:_(?:S(?:E(?:C(?:_\d*)?)?)?)?)?)?)?)?)?$")


class _SSERehydrator:
    """Tracks SSE usage/tokens and re-hydrates redacted placeholders even across chunk splits."""

    def __init__(self, redaction_map: dict[str, str]) -> None:
        self.redaction_map = redaction_map
        self._pending = ""
        self.accumulated_text_parts: list[str] = []
        self.model: str | None = None
        self.prompt_tokens: int | None = None
        self.completion_tokens: int | None = None
        self.usage: dict[str, Any] = {}

    def _rehydrate_buffered(self, text: str, *, flush: bool = False) -> str:
        if not self.redaction_map:
            return text
        combined = self._pending + text
        self._pending = ""
        if not flush:
            m = _PARTIAL_PLACEHOLDER_RE.search(combined)
            if m:
                self._pending = m.group(0)
                combined = combined[: m.start()]
        return rehydrate_text(combined, self.redaction_map)

    def process_chunk(self, chunk: bytes) -> bytes:
        text = chunk.decode("utf-8", errors="replace")
        if not text.startswith("data:"):
            return chunk
        payload_str = text[5:].strip()
        if not payload_str or payload_str == "[DONE]":
            return chunk
        try:
            obj = json.loads(payload_str)
        except json.JSONDecodeError:
            return chunk
        if not isinstance(obj, dict):
            return chunk

        model = obj.get("model")
        if model:
            self.model = str(model)
        usage = obj.get("usage")
        if isinstance(usage, dict):
            self.usage.update({key: value for key, value in usage.items() if value is not None})
            if usage.get("prompt_tokens") is not None:
                self.prompt_tokens = int(usage["prompt_tokens"])
            if usage.get("completion_tokens") is not None:
                self.completion_tokens = int(usage["completion_tokens"])

        changed = False
        for choice in obj.get("choices") or []:
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            if isinstance(delta.get("content"), str):
                self.accumulated_text_parts.append(delta["content"])
                if self.redaction_map:
                    delta["content"] = self._rehydrate_buffered(delta["content"])
                    changed = True
            for tc in delta.get("tool_calls") or []:
                fn = tc.get("function") if isinstance(tc, dict) else None
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    self.accumulated_text_parts.append(fn["arguments"])

        if not changed:
            return chunk
        return f"data: {json.dumps(obj)}\n\n".encode()

    def flush_chunk(self) -> bytes | None:
        if not self._pending or not self.redaction_map:
            return None
        restored = self._rehydrate_buffered("", flush=True)
        if not restored:
            return None
        payload = {"choices": [{"index": 0, "delta": {"content": restored}}]}
        return f"data: {json.dumps(payload)}\n\n".encode()


class _SettledStreamingResponse(StreamingResponse):
    def __init__(
        self,
        content: AsyncGenerator[bytes, None],
        *,
        headers: dict[str, str],
        settle: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(content, media_type="text/event-stream", headers=headers)
        self._stream = content
        self._settle = settle

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                try:
                    await self._stream.aclose()
                finally:
                    await self._settle()


def create_app(
    *,
    config: ORTFConfig | None = None,
    providers_config: ProvidersConfig | None = None,
    db: DatabaseManager | None = None,
    catalog: CatalogService | None = None,
    master_api_key: str | None = None,
    upstream_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    """Create the FastAPI application with lifespan-managed async resources."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg = config or load_config()
        pcfg = providers_config or load_providers_config()
        or_cfg = pcfg.providers.get("openrouter")
        base_url = or_cfg.base_url if or_cfg else "https://openrouter.ai/api/v1"

        db_mgr = db or DatabaseManager(get_ortf_home() / "ortf.db")
        owns_db = db is None
        if owns_db:
            await db_mgr.initialize()

        cat = catalog or CatalogService(
            base_url=base_url,
            health_config=cfg.health,
            client=upstream_client,
        )
        owns_cat = catalog is None

        api_key = master_api_key if master_api_key is not None else load_master_api_key()
        if api_key and not cat.models:
            try:
                await cat.sync_models()
                await cat.sync_key_quota(api_key)
            except httpx.HTTPError as exc:
                logger.debug("Initial catalog sync skipped: %s", exc)

        pacer = FreeRPMPacer(rpm_limit=cfg.routing.free_rpm_limit)
        breaker = CircuitBreaker(db_mgr, cfg.health)
        stickiness = SessionStickiness(ttl_seconds=cfg.health.session_stickiness_ttl_seconds)
        security = SecurityEngine(cfg.security)
        compressor = PromptCompressor(cfg.compression)
        cache = PromptCache(db_mgr, cfg.cache)
        profiler = IntentProfiler()
        router = RoutingEngine(
            config=cfg,
            catalog=cat,
            pacer=pacer,
            circuit_breaker=breaker,
            stickiness=stickiness,
            providers_config=pcfg,
            has_openrouter_key=bool(api_key),
        )
        adapter = OpenRouterAdapter(
            api_key=api_key,
            base_url=base_url,
            referer=(or_cfg.referer if or_cfg and or_cfg.referer else "https://github.com/sparshgupta21/openrouter-token-factory"),
            app_title=(or_cfg.app_title if or_cfg and or_cfg.app_title else "OpenRouter Token Factory"),
            request_timeout_seconds=cfg.server.request_timeout_seconds,
            stream_first_token_timeout_seconds=cfg.server.stream_first_token_timeout_seconds,
            circuit_breaker=breaker,
            client=upstream_client,
        )
        secondary_adapters: dict[str, OpenAICompatAdapter] = {
            name: OpenAICompatAdapter(
                entry,
                request_timeout_seconds=cfg.server.request_timeout_seconds,
                client=upstream_client,
            )
            for name, entry in pcfg.providers.items()
            if entry.enabled and entry.type == "openai_compat"
        }

        app.state.ortf = ProxyState(
            config=cfg,
            providers_config=pcfg,
            db=db_mgr,
            catalog=cat,
            pacer=pacer,
            circuit_breaker=breaker,
            stickiness=stickiness,
            security=security,
            compressor=compressor,
            cache=cache,
            profiler=profiler,
            router=router,
            openrouter_adapter=adapter,
            secondary_adapters=secondary_adapters,
            budget_guard=BudgetGuard(),
        )
        try:
            yield
        finally:
            await adapter.close()
            for sec_adapter in secondary_adapters.values():
                await sec_adapter.close()
            if owns_cat:
                await cat.close()
            if owns_db:
                await db_mgr.close()

    fastapi_app = FastAPI(
        title="OpenRouter Token Factory",
        version=__version__,
        lifespan=lifespan,
    )

    @fastapi_app.middleware("http")
    async def enforce_allowed_client_hosts(request: Request, call_next: Any) -> Any:
        state: ProxyState | None = getattr(request.app.state, "ortf", None)
        if state is not None:
            allowed = set(state.config.security.allowed_client_hosts or [])
            client_host = request.client.host if request.client else None
            if (
                allowed
                and "*" not in allowed
                and client_host
                and client_host not in ("testclient",)
                and client_host not in allowed
            ):
                err = ORTFError(
                    status_code=403,
                    message=f"Client host '{client_host}' is not in security.allowed_client_hosts.",
                    error_type="permission_error",
                    code="host_not_allowed",
                )
                return JSONResponse(status_code=403, content=err.to_openai_error())
        return await call_next(request)

    @fastapi_app.exception_handler(ORTFError)
    async def handle_ortf_error(_request: Request, exc: ORTFError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_openai_error())

    @fastapi_app.get("/", response_class=HTMLResponse)
    @fastapi_app.get("/dashboard", response_class=HTMLResponse)
    @fastapi_app.get("/chat", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        return HTMLResponse(content=DASHBOARD_HTML)

    @fastapi_app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @fastapi_app.get("/v1/models")
    async def list_models(request: Request) -> dict[str, Any]:
        state: ProxyState = request.app.state.ortf
        if not state.catalog.models:
            try:
                await state.catalog.sync_models()
            except httpx.HTTPError as exc:
                logger.debug("Model list refresh failed: %s", exc)

        virtual_entries = [
            {
                "id": alias,
                "object": "model",
                "created": 0,
                "owned_by": "openrouter-token-factory",
            }
            for alias in VIRTUAL_MODEL_ALIASES
        ]
        catalog_entries = [
            {
                "id": m.id,
                "object": "model",
                "created": 0,
                "owned_by": m.id.split("/", 1)[0] if "/" in m.id else "openrouter",
            }
            for m in state.catalog.models
        ]
        return {"object": "list", "data": virtual_entries + catalog_entries}

    @fastapi_app.get("/v1/ortf/stats")
    async def ortf_stats(request: Request) -> dict[str, Any]:
        state: ProxyState = request.app.state.ortf
        client_host = request.client.host if request.client else None
        is_loopback = client_host in (None, "127.0.0.1", "::1", "localhost", "testclient")
        result: dict[str, Any] = {
            "version": __version__,
            "default_mode": state.config.routing.default_mode.value,
        }
        if not is_loopback:
            token = await authenticate_bearer_header(
                state.db, request.headers.get("Authorization")
            )
            return {**result, **await state.db.get_stats_summary(token_id=token.token_id)}

        if state.openrouter_adapter.api_key:
            try:
                await state.catalog.sync_key_quota(state.openrouter_adapter.api_key)
            except httpx.HTTPError as exc:
                logger.debug("Stats quota refresh skipped: %s", exc)
        result["quota"] = state.catalog.quota_state.model_dump(mode="json")
        return {**result, **await state.db.get_stats_summary()}

    @fastapi_app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Any:
        state: ProxyState = request.app.state.ortf
        t_start = time.monotonic()

        # 1. Authenticate client bearer token & check daily budget
        token_record = await authenticate_bearer_header(
            state.db, request.headers.get("Authorization")
        )
        await check_daily_budget(state.db, token_record)

        try:
            payload = await request.json()
        except Exception as exc:
            raise ORTFError(
                status_code=400,
                message="Request body must be valid JSON.",
                error_type="invalid_request_error",
                code="invalid_json",
            ) from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list):
            raise ORTFError(
                status_code=400,
                message="`messages` list is required.",
                error_type="invalid_request_error",
                code="missing_messages",
            )

        requested_model = payload.get("model")
        header_mode = request.headers.get("X-ORTF-Mode")
        header_pii_action = request.headers.get("X-ORTF-PII-Action")

        # 2. Resolve mode early so ZDR/free-only security rules apply accurately
        mode = state.router.resolve_mode(
            requested_model=requested_model,
            header_mode=header_mode,
            token_record=token_record,
        )

        # Sync quota early so $0-balance accounts in `auto` mode know whether ZDR-paid is possible
        try:
            if state.openrouter_adapter.api_key:
                await state.catalog.sync_key_quota(state.openrouter_adapter.api_key)
        except httpx.HTTPError as exc:
            logger.debug("Pre-security quota refresh skipped: %s", exc)

        # 3. Three-layer security scan & PII policy enforcement
        force_redact = mode == RoutingMode.SECURE_ZDR
        sec_report = state.security.scan_and_enforce(
            payload["messages"],
            header_action=header_pii_action,
            token_privacy=token_record.privacy_level,
            force_redact=force_redact,
        )

        # In free-only mode (or $0 balance in auto mode), auto_upgrade_zdr must redact locally
        # because :free endpoints do not guarantee ZDR and paid ZDR would fail with 402.
        zero_balance_auto = (
            mode == RoutingMode.AUTO
            and state.catalog.quota_state.credit_remaining is not None
            and state.catalog.quota_state.credit_remaining <= 0.0
        )
        if (
            (mode == RoutingMode.FREE_ONLY or zero_balance_auto)
            and sec_report.has_sensitive_data
            and sec_report.requires_zdr
        ):
            sec_report = state.security.scan_and_enforce(
                payload["messages"],
                header_action=PIIAction.REDACT_LOCAL.value,
                token_privacy=PIIAction.REDACT_LOCAL,
                force_redact=True,
            )

        if sec_report.blocked:
            latency_ms = int((time.monotonic() - t_start) * 1000)
            await state.db.record_ledger_entry(
                token_id=token_record.token_id,
                mode=mode.value,
                tier="unknown",
                selected_model="blocked",
                provider_name="ortf",
                cache_hit=False,
                pii_triggered=True,
                prompt_tokens=0,
                completion_tokens=0,
                tokens_saved_compression=0,
                actual_cost_usd=0.0,
                baseline_flagship_cost_usd=0.0,
                latency_ms=latency_ms,
                status_code=400,
            )
            raise ORTFError(
                status_code=400,
                message=sec_report.block_reason or "Blocked by security policy.",
                error_type="invalid_request_error",
                code="security_policy_blocked",
            )

        # 4. Code-safe compression
        compressed_messages, tokens_saved_comp = state.compressor.compress(
            sec_report.sanitized_messages
        )
        working_payload = dict(payload)
        working_payload["messages"] = compressed_messages

        # 5. Profile intent, capabilities & SLA
        profile = state.profiler.profile(working_payload)
        is_stream = bool(working_payload.get("stream", False))

        # 6. Check local SQLite prompt cache (non-streaming, low temp, no tools, no sensitive data)
        temperature = working_payload.get("temperature")
        cache_eligible = (
            not is_stream
            and state.cache.is_eligible(
                temperature=temperature,
                needs_tools=profile.needs_tools,
                security_report=sec_report,
            )
        )
        if cache_eligible:
            cached_resp = await state.cache.lookup(
                mode=mode.value,
                tier=profile.tier.value,
                messages=compressed_messages,
                token_id=token_record.token_id,
            )
            if cached_resp is not None:
                usage = cached_resp.get("usage") or {}
                p_toks = int(usage.get("prompt_tokens") or profile.estimated_input_tokens)
                c_toks = int(usage.get("completion_tokens") or 0)
                baseline_cost = _compute_baseline_cost(state.config, p_toks, c_toks)
                latency_ms = int((time.monotonic() - t_start) * 1000)
                cached_model = str(cached_resp.get("model") or "ortf/cache")
                await state.db.record_ledger_entry(
                    token_id=token_record.token_id,
                    mode=mode.value,
                    tier=profile.tier.value,
                    selected_model=cached_model,
                    provider_name="cache",
                    cache_hit=True,
                    pii_triggered=sec_report.has_sensitive_data,
                    prompt_tokens=p_toks,
                    completion_tokens=c_toks,
                    tokens_saved_compression=tokens_saved_comp,
                    actual_cost_usd=0.0,
                    baseline_flagship_cost_usd=baseline_cost,
                    latency_ms=latency_ms,
                    status_code=200,
                )
                headers = {
                    "X-ORTF-Mode": mode.value,
                    "X-ORTF-Tier": profile.tier.value,
                    "X-ORTF-Model-Selected": cached_model,
                    "X-ORTF-Cache": "HIT",
                    "X-ORTF-PII-Action": _pii_header_badge(sec_report, False),
                    "X-ORTF-Tokens-Saved": str(tokens_saved_comp + p_toks),
                    "X-ORTF-Saved-USD": f"{baseline_cost:.6f}",
                }
                if sec_report.has_injection_warning:
                    headers["X-ORTF-Security-Warning"] = "injection_pattern_detected"
                return JSONResponse(content=cached_resp, headers=headers)

        # 7. Sync OpenRouter catalog & quota when OpenRouter is configured (best-effort)
        if state.openrouter_adapter.api_key and state.providers_config.primary_provider == "openrouter":
            try:
                await state.catalog.sync_models()
                await state.catalog.sync_key_quota(state.openrouter_adapter.api_key)
            except httpx.HTTPError as exc:
                logger.debug("Background catalog/quota refresh failed: %s", exc)

        # 8. Compute RouteDecision
        decision = await state.router.route(
            profile=profile,
            security_report=sec_report,
            quota=state.catalog.quota_state,
            requested_model=requested_model,
            header_mode=header_mode,
            token_record=token_record,
            requested_max_tokens=working_payload.get("max_tokens"),
        )

        if (
            decision.estimated_cost_usd > state.config.security.max_single_request_usd
            and not decision.primary_model.endswith(":free")
        ):
            raise ORTFError(
                status_code=400,
                message=(
                    f"Estimated request cost ${decision.estimated_cost_usd:.4f} exceeds "
                    f"max_single_request_usd (${state.config.security.max_single_request_usd:.2f})."
                ),
                error_type="invalid_request_error",
                code="max_single_request_exceeded",
            )

        # Atomically reserve estimated request cost to eliminate concurrent budget races
        reserved_usd = await state.budget_guard.check_and_reserve(
            state.db, token_record, decision.estimated_cost_usd
        )
        stream_owns_reservation = False

        # 9. Dispatch upstream (supporting secondary adapters & 402 -> :free fallback in auto mode)
        async def _dispatch_stream(
            active_payload: dict[str, Any], active_decision: Any
        ) -> tuple[str, bytes, AsyncGenerator[bytes, None]]:
            if active_decision.provider_name != "openrouter":
                sec_adapter = state.secondary_adapters[active_decision.provider_name]
                raw_iter = sec_adapter.chat_completion_stream(active_payload, active_decision)
                first = await raw_iter.__anext__()
                return active_decision.primary_model, first, raw_iter
            return await state.openrouter_adapter.open_stream_with_failover(
                active_payload, active_decision
            )

        async def _dispatch_non_stream(
            active_payload: dict[str, Any], active_decision: Any
        ) -> tuple[dict[str, Any], str]:
            if active_decision.provider_name != "openrouter":
                sec_adapter = state.secondary_adapters[active_decision.provider_name]
                resp_json = await sec_adapter.chat_completion(active_payload, active_decision)
                return resp_json, active_decision.primary_model
            return await state.openrouter_adapter.chat_completion_with_failover(
                active_payload, active_decision
            )

        async def _fallback_to_free_on_402() -> tuple[Any, SecurityReport, list[dict[str, Any]], int]:
            fb_sec = sec_report
            fb_msgs = compressed_messages
            fb_saved = tokens_saved_comp
            if sec_report.has_sensitive_data and sec_report.requires_zdr:
                fb_sec = state.security.scan_and_enforce(
                    payload["messages"],
                    header_action=PIIAction.REDACT_LOCAL.value,
                    token_privacy=PIIAction.REDACT_LOCAL,
                    force_redact=True,
                )
                fb_msgs, fb_saved = state.compressor.compress(fb_sec.sanitized_messages)
            zero_quota = state.catalog.quota_state.model_copy(update={"credit_remaining": 0.0})
            fb_decision = await state.router.route(
                profile=profile,
                security_report=fb_sec,
                quota=zero_quota,
                requested_model=requested_model,
                header_mode=header_mode,
                token_record=token_record,
                requested_max_tokens=working_payload.get("max_tokens"),
            )
            return fb_decision, fb_sec, fb_msgs, fb_saved

        try:
            if is_stream:
                try:
                    used_model, first_chunk, rest_iter = await _dispatch_stream(
                        working_payload, decision
                    )
                except ORTFError as exc:
                    if (
                        exc.status_code == 402
                        and mode == RoutingMode.AUTO
                        and state.catalog.quota_state.free_daily_remaining > 0
                    ):
                        decision, sec_report, compressed_messages, tokens_saved_comp = (
                            await _fallback_to_free_on_402()
                        )
                        working_payload["messages"] = compressed_messages
                        try:
                            used_model, first_chunk, rest_iter = await _dispatch_stream(
                                working_payload, decision
                            )
                        except ORTFError as retry_exc:
                            state.stickiness.clear_pin(profile.session_id)
                            await state.db.record_ledger_entry(
                                token_id=token_record.token_id,
                                mode=decision.mode.value,
                                tier=decision.tier.value,
                                selected_model=decision.primary_model,
                                provider_name=decision.provider_name,
                                cache_hit=False,
                                pii_triggered=sec_report.has_sensitive_data,
                                prompt_tokens=profile.estimated_input_tokens,
                                completion_tokens=0,
                                tokens_saved_compression=tokens_saved_comp,
                                actual_cost_usd=0.0,
                                baseline_flagship_cost_usd=0.0,
                                latency_ms=int((time.monotonic() - t_start) * 1000),
                                status_code=retry_exc.status_code,
                            )
                            raise
                    else:
                        state.stickiness.clear_pin(profile.session_id)
                        await state.db.record_ledger_entry(
                            token_id=token_record.token_id,
                            mode=decision.mode.value,
                            tier=decision.tier.value,
                            selected_model=decision.primary_model,
                            provider_name=decision.provider_name,
                            cache_hit=False,
                            pii_triggered=sec_report.has_sensitive_data,
                            prompt_tokens=profile.estimated_input_tokens,
                            completion_tokens=0,
                            tokens_saved_compression=tokens_saved_comp,
                            actual_cost_usd=0.0,
                            baseline_flagship_cost_usd=0.0,
                            latency_ms=int((time.monotonic() - t_start) * 1000),
                            status_code=exc.status_code,
                        )
                        raise

                state.stickiness.pin_model(profile.session_id, used_model)
                headers = {
                    "X-ORTF-Mode": decision.mode.value,
                    "X-ORTF-Tier": decision.tier.value,
                    "X-ORTF-Model-Selected": used_model,
                    "X-ORTF-Cache": "MISS",
                    "X-ORTF-PII-Action": _pii_header_badge(sec_report, decision.zdr_enforced),
                    "X-ORTF-Tokens-Saved": str(tokens_saved_comp),
                    "X-ORTF-Saved-USD": "0.000000",
                }
                if sec_report.has_injection_warning:
                    headers["X-ORTF-Security-Warning"] = "injection_pattern_detected"

                rehydrator = _SSERehydrator(sec_report.redaction_map)
                stream_started = False
                stream_finished = False

                async def event_stream() -> AsyncGenerator[bytes, None]:
                    nonlocal stream_started, stream_finished
                    stream_started = True
                    yield rehydrator.process_chunk(first_chunk)
                    async for chunk in rest_iter:
                        if chunk.decode("utf-8", errors="replace").strip() == "data: [DONE]":
                            flushed = rehydrator.flush_chunk()
                            if flushed is not None:
                                yield flushed
                        yield rehydrator.process_chunk(chunk)

                    stream_finished = True
                    flushed = rehydrator.flush_chunk()
                    if flushed is not None:
                        yield flushed

                async def settle_stream() -> None:
                    try:
                        try:
                            await rest_iter.aclose()
                        finally:
                            if not stream_started:
                                rehydrator.process_chunk(first_chunk)
                            prompt_toks = rehydrator.prompt_tokens
                            if prompt_toks is None:
                                prompt_toks = profile.estimated_input_tokens
                            comp_toks = rehydrator.completion_tokens
                            if comp_toks is None:
                                partial_output = "".join(rehydrator.accumulated_text_parts)
                                if partial_output or stream_finished:
                                    comp_toks = max(1, count_text_tokens(partial_output))
                                else:
                                    comp_toks = decision.max_tokens
                            actual_cost = _compute_actual_cost(
                                state.config,
                                state.catalog,
                                rehydrator.model or used_model,
                                prompt_toks,
                                comp_toks,
                                rehydrator.usage,
                            )
                            baseline_cost = _compute_baseline_cost(
                                state.config,
                                prompt_toks + tokens_saved_comp,
                                comp_toks,
                            )
                            await state.db.record_ledger_entry(
                                token_id=token_record.token_id,
                                mode=decision.mode.value,
                                tier=decision.tier.value,
                                selected_model=used_model,
                                provider_name=decision.provider_name,
                                cache_hit=False,
                                pii_triggered=sec_report.has_sensitive_data,
                                prompt_tokens=prompt_toks,
                                completion_tokens=comp_toks,
                                tokens_saved_compression=tokens_saved_comp,
                                actual_cost_usd=actual_cost,
                                baseline_flagship_cost_usd=baseline_cost,
                                latency_ms=int((time.monotonic() - t_start) * 1000),
                                status_code=200,
                            )
                    finally:
                        await state.budget_guard.release(token_record.token_id, reserved_usd)

                response = _SettledStreamingResponse(
                    event_stream(),
                    headers=headers,
                    settle=settle_stream,
                )
                stream_owns_reservation = True
                return response

            # Non-streaming completion
            try:
                upstream_resp, used_model = await _dispatch_non_stream(working_payload, decision)
            except ORTFError as exc:
                if (
                    exc.status_code == 402
                    and mode == RoutingMode.AUTO
                    and state.catalog.quota_state.free_daily_remaining > 0
                ):
                    decision, sec_report, compressed_messages, tokens_saved_comp = (
                        await _fallback_to_free_on_402()
                    )
                    working_payload["messages"] = compressed_messages
                    try:
                        upstream_resp, used_model = await _dispatch_non_stream(
                            working_payload, decision
                        )
                    except ORTFError as retry_exc:
                        state.stickiness.clear_pin(profile.session_id)
                        await state.db.record_ledger_entry(
                            token_id=token_record.token_id,
                            mode=decision.mode.value,
                            tier=decision.tier.value,
                            selected_model=decision.primary_model,
                            provider_name=decision.provider_name,
                            cache_hit=False,
                            pii_triggered=sec_report.has_sensitive_data,
                            prompt_tokens=profile.estimated_input_tokens,
                            completion_tokens=0,
                            tokens_saved_compression=tokens_saved_comp,
                            actual_cost_usd=0.0,
                            baseline_flagship_cost_usd=0.0,
                            latency_ms=int((time.monotonic() - t_start) * 1000),
                            status_code=retry_exc.status_code,
                        )
                        raise
                else:
                    state.stickiness.clear_pin(profile.session_id)
                    await state.db.record_ledger_entry(
                        token_id=token_record.token_id,
                        mode=decision.mode.value,
                        tier=decision.tier.value,
                        selected_model=decision.primary_model,
                        provider_name=decision.provider_name,
                        cache_hit=False,
                        pii_triggered=sec_report.has_sensitive_data,
                        prompt_tokens=profile.estimated_input_tokens,
                        completion_tokens=0,
                        tokens_saved_compression=tokens_saved_comp,
                        actual_cost_usd=0.0,
                        baseline_flagship_cost_usd=0.0,
                        latency_ms=int((time.monotonic() - t_start) * 1000),
                        status_code=exc.status_code,
                    )
                    raise

            state.stickiness.pin_model(profile.session_id, used_model)
            upstream_resp = _rehydrate_completion_payload(
                upstream_resp, sec_report.redaction_map
            )

            selected_model = str(upstream_resp.get("model") or used_model)
            usage = upstream_resp.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens") or profile.estimated_input_tokens)
            completion_tokens = int(
                usage.get("completion_tokens")
                or count_text_tokens(
                    str(
                        ((upstream_resp.get("choices") or [{}])[0].get("message") or {}).get(
                            "content"
                        )
                        or ""
                    )
                )
            )
            actual_cost = _compute_actual_cost(
                state.config, state.catalog, selected_model, prompt_tokens, completion_tokens, usage
            )
            baseline_cost = _compute_baseline_cost(
                state.config, prompt_tokens + tokens_saved_comp, completion_tokens
            )
            saved_usd = max(0.0, baseline_cost - actual_cost)
            latency_ms = int((time.monotonic() - t_start) * 1000)

            if cache_eligible:
                await state.cache.store(
                    mode=decision.mode.value,
                    tier=decision.tier.value,
                    model_id=selected_model,
                    messages=compressed_messages,
                    response_payload=upstream_resp,
                    token_id=token_record.token_id,
                )

            await state.db.record_ledger_entry(
                token_id=token_record.token_id,
                mode=decision.mode.value,
                tier=decision.tier.value,
                selected_model=selected_model,
                provider_name=decision.provider_name,
                cache_hit=False,
                pii_triggered=sec_report.has_sensitive_data,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                tokens_saved_compression=tokens_saved_comp,
                actual_cost_usd=actual_cost,
                baseline_flagship_cost_usd=baseline_cost,
                latency_ms=latency_ms,
                status_code=200,
            )

            headers = {
                "X-ORTF-Mode": decision.mode.value,
                "X-ORTF-Tier": decision.tier.value,
                "X-ORTF-Model-Selected": selected_model,
                "X-ORTF-Cache": "MISS",
                "X-ORTF-PII-Action": _pii_header_badge(sec_report, decision.zdr_enforced),
                "X-ORTF-Tokens-Saved": str(tokens_saved_comp),
                "X-ORTF-Saved-USD": f"{saved_usd:.6f}",
            }
            if sec_report.has_injection_warning:
                headers["X-ORTF-Security-Warning"] = "injection_pattern_detected"

            return JSONResponse(content=upstream_resp, headers=headers)
        finally:
            if not stream_owns_reservation:
                with CancelScope(shield=True):
                    await state.budget_guard.release(token_record.token_id, reserved_usd)

    return fastapi_app


app = create_app()
