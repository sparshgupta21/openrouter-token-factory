"""Live OpenRouter catalog, endpoint telemetry, and key quota syncer with dynamic `:free` partitioning."""

from __future__ import annotations

import math
import re
import time
from typing import Any

import httpx

from ortf.config import HealthConfig
from ortf.models import EndpointHealth, FreeSubTier, KeyQuotaState, ModelInfo

_PARAM_SCALE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*b\b", re.IGNORECASE)


def extract_estimated_params_b(model_id: str, name: str = "") -> float | None:
    """Extract parameter scale in billions from a model slug or display name."""
    matches = _PARAM_SCALE_RE.findall(f"{model_id} {name}")
    if not matches:
        return None
    values = [float(m) for m in matches]
    return max(values)


def classify_free_subtier(
    model_id: str,
    estimated_params_b: float | None,
    supported_parameters: list[str],
) -> FreeSubTier:
    """Dynamically partition a `:free` model into `free-heavy`, `free-workhorse`, or `free-light`."""
    slug_lower = model_id.lower()
    params_lower = {p.lower() for p in supported_parameters}

    if (
        (estimated_params_b is not None and estimated_params_b >= 100.0)
        or "reasoning" in params_lower
        or any(marker in slug_lower for marker in ("ultra", "r1", "thinking"))
    ):
        return FreeSubTier.FREE_HEAVY

    if (
        (estimated_params_b is not None and estimated_params_b >= 24.0)
        or "tools" in params_lower
        or "coder" in slug_lower
    ):
        return FreeSubTier.FREE_WORKHORSE

    return FreeSubTier.FREE_LIGHT


def _parse_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _extract_quantile(value: Any, quantile_key: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict):
        q_val = value.get(quantile_key)
        return float(q_val) if q_val is not None else None
    return None


class CatalogService:
    """Fetches and caches OpenRouter models, key quotas, and per-model endpoint health."""

    def __init__(
        self,
        *,
        base_url: str = "https://openrouter.ai/api/v1",
        health_config: HealthConfig | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.health_config = health_config or HealthConfig()
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(http2=True, timeout=20.0)

        self.models: list[ModelInfo] = []
        self.models_by_id: dict[str, ModelInfo] = {}
        self.last_models_sync: float = 0.0

        self.quota_state = KeyQuotaState()
        self._endpoint_cache: dict[str, tuple[list[EndpointHealth], float]] = {}

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    def load_models_payload(self, items: list[dict[str, Any]]) -> list[ModelInfo]:
        """Parse a raw `/models` `data` list into normalized `ModelInfo` objects."""
        parsed: list[ModelInfo] = []
        for item in items:
            model_id = str(item.get("id", "")).strip()
            if not model_id:
                continue
            name = str(item.get("name") or model_id)
            context_length = int(item.get("context_length") or 8192)
            pricing = item.get("pricing") or {}
            prompt_price = _parse_float(pricing.get("prompt"), math.nan)
            completion_price = _parse_float(pricing.get("completion"), math.nan)
            has_prompt_price = math.isfinite(prompt_price) and prompt_price >= 0.0
            has_completion_price = math.isfinite(completion_price) and completion_price >= 0.0
            supported_params = [str(p) for p in (item.get("supported_parameters") or [])]

            is_free = model_id.endswith(":free")
            est_params = extract_estimated_params_b(model_id, name)
            free_subtier = (
                classify_free_subtier(model_id, est_params, supported_params)
                if is_free
                else None
            )

            parsed.append(
                ModelInfo(
                    id=model_id,
                    name=name,
                    context_length=context_length,
                    prompt_price=prompt_price if has_prompt_price else 0.0,
                    completion_price=completion_price if has_completion_price else 0.0,
                    has_known_prices=has_prompt_price and has_completion_price,
                    supported_parameters=supported_params,
                    is_free=is_free,
                    free_subtier=free_subtier,
                    estimated_params_b=est_params,
                )
            )

        self.models = parsed
        self.models_by_id = {m.id: m for m in parsed}
        self.last_models_sync = time.time()
        return parsed

    async def sync_models(self, force: bool = False) -> list[ModelInfo]:
        """Sync models from `GET /models` respecting `catalog_sync_interval_seconds`."""
        now = time.time()
        if (
            not force
            and self.models
            and (now - self.last_models_sync) < self.health_config.catalog_sync_interval_seconds
        ):
            return self.models

        resp = await self.client.get(f"{self.base_url}/models")
        resp.raise_for_status()
        payload = resp.json()
        items = payload.get("data") if isinstance(payload, dict) else []
        return self.load_models_payload(items or [])

    async def sync_key_quota(
        self, api_key: str | None, force: bool = False
    ) -> KeyQuotaState:
        """Sync balance and `:free` RPD quota from `GET /key`."""
        now = time.time()
        if (
            not force
            and self.quota_state.last_synced > 0
            and (now - self.quota_state.last_synced) < self.health_config.key_sync_interval_seconds
        ):
            return self.quota_state

        if not api_key:
            return self.quota_state

        resp = await self.client.get(
            f"{self.base_url}/key",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        resp.raise_for_status()
        raw = resp.json()
        data = raw.get("data", {}) if isinstance(raw, dict) else {}

        limit_remaining_raw = data.get("limit_remaining")
        key_limit_remaining = (
            float(limit_remaining_raw) if limit_remaining_raw is not None else None
        )

        # `/key` reports the API key's spend cap (`limit_remaining`), whereas `/credits`
        # reports the actual account credit balance (`total_credits - total_usage`).
        account_credits_remaining: float | None = None
        try:
            cred_resp = await self.client.get(
                f"{self.base_url}/credits",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            if cred_resp.status_code == 200:
                cred_data = cred_resp.json().get("data", {})
                if isinstance(cred_data, dict) and "total_credits" in cred_data:
                    total_credits = _parse_float(cred_data.get("total_credits"), 0.0)
                    total_usage = _parse_float(cred_data.get("total_usage"), 0.0)
                    account_credits_remaining = max(0.0, total_credits - total_usage)
        except (httpx.HTTPError, ValueError):
            account_credits_remaining = None

        if account_credits_remaining is not None and key_limit_remaining is not None:
            credit_remaining = min(key_limit_remaining, account_credits_remaining)
        elif account_credits_remaining is not None:
            credit_remaining = account_credits_remaining
        else:
            credit_remaining = key_limit_remaining

        free_req = data.get("free_model_daily_requests") or {}
        free_remaining = int(free_req.get("remaining", 50))
        free_limit = int(free_req.get("limit", 50))
        is_free_tier = bool(
            data.get(
                "is_free_tier",
                credit_remaining is not None and credit_remaining <= 0.0,
            )
        )

        self.quota_state = KeyQuotaState(
            credit_remaining=credit_remaining,
            free_daily_remaining=free_remaining,
            free_daily_limit=free_limit,
            is_free_tier_account=is_free_tier,
            last_synced=now,
        )
        return self.quota_state

    async def get_model_endpoints(
        self, model_id: str, force: bool = False
    ) -> list[EndpointHealth]:
        """Fetch per-provider endpoint uptime/latency telemetry with 3-min caching."""
        base_model_id = model_id.split(":", 1)[0]
        if "/" not in base_model_id:
            return []

        now = time.time()
        cached = self._endpoint_cache.get(base_model_id)
        if (
            not force
            and cached is not None
            and (now - cached[1]) < self.health_config.endpoint_cache_ttl_seconds
        ):
            return cached[0]

        author, slug = base_model_id.split("/", 1)
        resp = await self.client.get(
            f"{self.base_url}/models/{author}/{slug}/endpoints"
        )
        if resp.status_code == 404:
            self._endpoint_cache[base_model_id] = ([], now)
            return []
        resp.raise_for_status()
        raw = resp.json()
        data = raw.get("data", {}) if isinstance(raw, dict) else {}
        endpoints_raw = data.get("endpoints", []) if isinstance(data, dict) else data

        endpoints: list[EndpointHealth] = []
        for ep in endpoints_raw or []:
            endpoints.append(
                EndpointHealth(
                    provider_name=str(ep.get("provider_name") or ep.get("name") or "unknown"),
                    uptime_last_30m=_parse_float(ep.get("uptime_last_30m"), 100.0),
                    latency_p90=_extract_quantile(ep.get("latency_last_30m"), "p90"),
                    throughput_p50=_extract_quantile(ep.get("throughput_last_30m"), "p50"),
                    status=int(ep.get("status", 0) or 0),
                )
            )

        self._endpoint_cache[base_model_id] = (endpoints, now)
        return endpoints

    def free_models(self, subtier: FreeSubTier | None = None) -> list[ModelInfo]:
        """Return discovered `:free` models, optionally filtered by dynamic sub-tier."""
        items = [m for m in self.models if m.is_free]
        if subtier is not None:
            items = [m for m in items if m.free_subtier == subtier]
        return items

    def paid_models(self) -> list[ModelInfo]:
        """Return discovered paid models (excluding `:free`, meta-routers, and zero-priced media/router entries)."""
        return [
            m
            for m in self.models
            if not m.is_free
            and not m.id.startswith("openrouter/")
            and (m.prompt_price > 0.0 or m.completion_price > 0.0)
        ]
