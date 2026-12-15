"""Generic OpenAI-compatible adapter for Ollama, Groq, Together AI, and Fireworks AI."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from typing import Any

import httpx
from anyio import CancelScope

from ortf.adapters.base import ProviderAdapter
from ortf.config import ProviderEntryConfig
from ortf.models import ORTFError, RouteDecision


class OpenAICompatAdapter(ProviderAdapter):
    """Adapter for secondary OpenAI-compatible endpoints (Ollama, Groq, Together, etc.)."""

    def __init__(
        self,
        provider_config: ProviderEntryConfig,
        *,
        request_timeout_seconds: float = 90.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.provider_config = provider_config
        self.base_url = provider_config.base_url.rstrip("/")
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            http2=False,
            timeout=httpx.Timeout(request_timeout_seconds, connect=10.0),
        )

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.provider_config.api_key_env:
            key = os.environ.get(self.provider_config.api_key_env, "").strip()
            if key:
                headers["Authorization"] = f"Bearer {key}"
        return headers

    def _resolve_model(self, decision: RouteDecision) -> str:
        mapped = self.provider_config.tier_mapping.get(decision.tier.value)
        return mapped or self.provider_config.default_model or decision.primary_model

    async def chat_completion(
        self, payload: dict[str, Any], decision: RouteDecision
    ) -> dict[str, Any]:
        body = dict(payload)
        body["model"] = self._resolve_model(decision)
        body["stream"] = False
        body.setdefault("max_tokens", decision.max_tokens)

        resp = await self.client.post(
            f"{self.base_url}/chat/completions",
            json=body,
            headers=self._headers(),
        )
        if resp.status_code >= 400:
            raise ORTFError(
                status_code=resp.status_code,
                message=f"Secondary provider error ({resp.status_code}): {resp.text[:300]}",
                error_type="upstream_error",
                code="secondary_provider_error",
            )
        return resp.json()

    async def chat_completion_stream(
        self, payload: dict[str, Any], decision: RouteDecision
    ) -> AsyncGenerator[bytes, None]:
        body = dict(payload)
        body["model"] = self._resolve_model(decision)
        body["stream"] = True
        body.setdefault("max_tokens", decision.max_tokens)

        stream_ctx = self.client.stream(
            "POST",
            f"{self.base_url}/chat/completions",
            json=body,
            headers=self._headers(),
        )
        resp = await stream_ctx.__aenter__()
        try:
            if resp.status_code != 200:
                err_body = await resp.aread()
                raise ORTFError(
                    status_code=resp.status_code,
                    message=f"Secondary stream error ({resp.status_code}): {err_body.decode('utf-8', 'replace')[:300]}",
                    error_type="upstream_error",
                    code="secondary_stream_error",
                )
            async for line in resp.aiter_lines():
                if line.startswith("data:"):
                    yield (line + "\n\n").encode("utf-8")
        finally:
            with CancelScope(shield=True):
                await stream_ctx.__aexit__(None, None, None)
