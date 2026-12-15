"""Generic OpenAI-compatible adapter for Ollama, Groq, Together AI, and Fireworks AI."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from anyio import CancelScope

from ortf.adapters.base import ProviderAdapter
from ortf.config import ProviderEntryConfig
from ortf.models import ORTFError, RouteDecision


class OpenAICompatAdapter(ProviderAdapter):
    """Adapter for secondary OpenAI-compatible endpoints (Ollama, Groq, Together, etc.)."""

    _trust_env = True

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
            trust_env=self._trust_env,
        )

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        secret = self.provider_config.api_key
        key = (
            secret.get_secret_value()
            if secret is not None
            else os.environ.get(self.provider_config.api_key_env, "").strip()
        )
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _resolve_model(self, decision: RouteDecision) -> str:
        mapped = self.provider_config.tier_mapping.get(decision.tier.value)
        return mapped or self.provider_config.default_model or decision.primary_model

    @asynccontextmanager
    async def _open_completion(
        self, payload: dict[str, Any], decision: RouteDecision, *, stream: bool
    ) -> AsyncIterator[httpx.Response]:
        body = dict(payload)
        body["model"] = self._resolve_model(decision)
        body["stream"] = stream
        body.setdefault("max_tokens", decision.max_tokens)

        url = f"{self.base_url}/chat/completions"
        headers = self._headers()
        if not stream:
            yield await self.client.post(url, json=body, headers=headers)
            return

        stream_ctx = self.client.stream("POST", url, json=body, headers=headers)
        response = await stream_ctx.__aenter__()
        try:
            yield response
        finally:
            with CancelScope(shield=True):
                await stream_ctx.__aexit__(None, None, None)

    async def _response_error(self, response: httpx.Response, *, stream: bool) -> ORTFError:
        body = (await response.aread()).decode("utf-8", "replace") if stream else response.text
        detail = "stream" if stream else "provider"
        return ORTFError(
            status_code=response.status_code,
            message=f"Secondary {detail} error ({response.status_code}): {body[:300]}",
            error_type="upstream_error",
            code=f"secondary_{detail}_error",
        )

    async def chat_completion(
        self, payload: dict[str, Any], decision: RouteDecision
    ) -> dict[str, Any]:
        async with self._open_completion(payload, decision, stream=False) as response:
            if response.status_code >= 400:
                raise await self._response_error(response, stream=False)
            return response.json()

    async def chat_completion_stream(
        self, payload: dict[str, Any], decision: RouteDecision
    ) -> AsyncGenerator[bytes, None]:
        async with self._open_completion(payload, decision, stream=True) as response:
            if response.status_code != 200:
                raise await self._response_error(response, stream=True)
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    yield (line + "\n\n").encode("utf-8")
