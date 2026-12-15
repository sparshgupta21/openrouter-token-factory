"""OpenRouter provider adapter with `:floor`, provider routing prefs, and pre-token SSE failover."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ortf.adapters.base import ProviderAdapter
from ortf.health import CircuitBreaker
from ortf.models import ORTFError, RouteDecision

RETRYABLE_STATUS_CODES = {429, 502, 503, 504}


def _is_meta_router(model_id: str) -> bool:
    return model_id.startswith("openrouter/")


class OpenRouterAdapter(ProviderAdapter):
    """HTTP/2 async adapter for OpenRouter `/chat/completions`."""

    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str = "https://openrouter.ai/api/v1",
        referer: str = "https://github.com/sparshgupta21/openrouter-token-factory",
        app_title: str = "OpenRouter Token Factory",
        request_timeout_seconds: float = 90.0,
        stream_first_token_timeout_seconds: float = 12.0,
        circuit_breaker: CircuitBreaker | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.referer = referer
        self.app_title = app_title
        self.request_timeout_seconds = request_timeout_seconds
        self.stream_first_token_timeout_seconds = stream_first_token_timeout_seconds
        self.circuit_breaker = circuit_breaker
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            http2=True,
            timeout=httpx.Timeout(request_timeout_seconds, connect=10.0),
        )

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    def _headers(self) -> dict[str, str]:
        if not self.api_key:
            raise ORTFError(
                status_code=503,
                message="Master OpenRouter API key is not configured. Run `ortf init`.",
                error_type="ortf_configuration_error",
                code="missing_upstream_api_key",
            )
        return {
            "Authorization": f"Bearer {self.api_key}",
            "HTTP-Referer": self.referer,
            "X-Title": self.app_title,
            "Content-Type": "application/json",
        }

    @staticmethod
    def _build_upstream_payload(
        payload: dict[str, Any],
        decision: RouteDecision,
        *,
        model_override: str | None = None,
        stream: bool = False,
    ) -> dict[str, Any]:
        body = dict(payload)
        selected_model = model_override or decision.primary_model
        body["model"] = selected_model
        body.pop("models", None)
        if not _is_meta_router(selected_model) and decision.fallback_models:
            concrete_fallbacks = [
                m for m in decision.fallback_models if not _is_meta_router(m)
            ]
            if len(concrete_fallbacks) > 1 or (
                concrete_fallbacks and concrete_fallbacks[0] != selected_model
            ):
                body["models"] = concrete_fallbacks[:3]
        if decision.provider_preferences:
            body["provider"] = decision.provider_preferences
        raw_max = payload.get("max_tokens") or payload.get("max_completion_tokens")
        body.pop("max_completion_tokens", None)
        if raw_max is not None:
            body["max_tokens"] = min(int(raw_max), decision.max_tokens)
        else:
            body["max_tokens"] = decision.max_tokens
        body["stream"] = stream
        if stream:
            body.setdefault("stream_options", {"include_usage": True})
        return body

    @staticmethod
    def _candidate_models(decision: RouteDecision) -> list[str]:
        candidates = [decision.primary_model]
        for fb in decision.fallback_models:
            if fb not in candidates:
                candidates.append(fb)
        return candidates[:3]

    async def chat_completion_with_failover(
        self, payload: dict[str, Any], decision: RouteDecision
    ) -> tuple[dict[str, Any], str]:
        """Execute non-streaming completion with local fallback across candidate models."""
        url = f"{self.base_url}/chat/completions"
        last_error: ORTFError | None = None

        for model_id in self._candidate_models(decision):
            body = self._build_upstream_payload(
                payload, decision, model_override=model_id, stream=False
            )
            t0 = time.monotonic()
            try:
                resp = await self.client.post(url, json=body, headers=self._headers())
            except httpx.HTTPError as exc:
                if self.circuit_breaker is not None:
                    await self.circuit_breaker.record_failure(model_id)
                last_error = ORTFError(
                    status_code=502,
                    message=f"Upstream OpenRouter connection error on '{model_id}': {exc}",
                    error_type="upstream_error",
                    code="upstream_connection_error",
                )
                continue

            elapsed_ms = (time.monotonic() - t0) * 1000.0
            if resp.status_code >= 400:
                if self.circuit_breaker is not None and resp.status_code in RETRYABLE_STATUS_CODES:
                    await self.circuit_breaker.record_failure(model_id)
                err = ORTFError(
                    status_code=resp.status_code,
                    message=f"Upstream OpenRouter error ({resp.status_code}): {resp.text[:300]}",
                    error_type="upstream_error",
                    code="upstream_http_error",
                )
                if resp.status_code not in RETRYABLE_STATUS_CODES:
                    raise err
                last_error = err
                continue

            if self.circuit_breaker is not None:
                await self.circuit_breaker.record_success(model_id, elapsed_ms)
            return resp.json(), model_id

        assert last_error is not None
        raise last_error

    async def chat_completion(
        self, payload: dict[str, Any], decision: RouteDecision
    ) -> dict[str, Any]:
        resp_json, _ = await self.chat_completion_with_failover(payload, decision)
        return resp_json

    async def _try_open_stream(
        self,
        payload: dict[str, Any],
        decision: RouteDecision,
        model_id: str,
    ) -> tuple[bytes, AsyncIterator[bytes]]:
        """Attempt to open an SSE stream and receive the first non-empty `data:` chunk."""
        url = f"{self.base_url}/chat/completions"
        body = self._build_upstream_payload(
            payload, decision, model_override=model_id, stream=True
        )
        t0 = time.monotonic()
        stream_ctx = self.client.stream("POST", url, json=body, headers=self._headers())
        resp = await asyncio.wait_for(
            stream_ctx.__aenter__(),
            timeout=self.stream_first_token_timeout_seconds,
        )

        if resp.status_code != 200:
            err_body = await resp.aread()
            await stream_ctx.__aexit__(None, None, None)
            raise ORTFError(
                status_code=resp.status_code,
                message=f"Upstream stream error ({resp.status_code}): {err_body.decode('utf-8', 'replace')[:300]}",
                error_type="upstream_error",
                code="upstream_stream_error",
            )

        line_iter = resp.aiter_lines()
        first_chunk: bytes | None = None
        try:
            while True:
                line = await asyncio.wait_for(
                    line_iter.__anext__(),
                    timeout=self.stream_first_token_timeout_seconds,
                )
                if line.startswith("data:") and line[5:].strip():
                    payload_text = line[5:].strip()
                    if payload_text != "[DONE]":
                        try:
                            first_obj = json.loads(payload_text)
                        except json.JSONDecodeError:
                            first_obj = None
                        if isinstance(first_obj, dict) and isinstance(first_obj.get("error"), dict):
                            err_obj = first_obj["error"]
                            err_code = int(err_obj.get("code") or 502)
                            err_msg = str(err_obj.get("message") or "Upstream SSE error")
                            raise ORTFError(
                                status_code=err_code,
                                message=f"Upstream SSE error ({err_code}): {err_msg}",
                                error_type="upstream_error",
                                code="upstream_stream_error",
                            )
                    first_chunk = (line + "\n\n").encode("utf-8")
                    break
        except ORTFError:
            await stream_ctx.__aexit__(None, None, None)
            raise
        except Exception as exc:
            await stream_ctx.__aexit__(type(exc), exc, None)
            raise ORTFError(
                status_code=504 if isinstance(exc, asyncio.TimeoutError) else 502,
                message=f"Stream failed before first token from '{model_id}': {exc}",
                error_type="upstream_error",
                code="pre_token_stream_failure",
            ) from exc

        ttft_ms = (time.monotonic() - t0) * 1000.0
        if self.circuit_breaker is not None:
            await self.circuit_breaker.record_success(model_id, ttft_ms)

        async def _remaining_chunks() -> AsyncIterator[bytes]:
            try:
                async for line in line_iter:
                    if not line:
                        continue
                    if line.startswith("data:"):
                        yield (line + "\n\n").encode("utf-8")
                    else:
                        yield (line + "\n").encode("utf-8")
            finally:
                await stream_ctx.__aexit__(None, None, None)

        assert first_chunk is not None
        return first_chunk, _remaining_chunks()

    async def open_stream_with_failover(
        self, payload: dict[str, Any], decision: RouteDecision
    ) -> tuple[str, bytes, AsyncIterator[bytes]]:
        """Open SSE stream with pre-first-token failover across candidate fallback models."""
        attempt_models = self._candidate_models(decision)

        last_error: ORTFError | None = None
        for model_id in attempt_models:
            try:
                first_chunk, rest_iter = await self._try_open_stream(
                    payload, decision, model_id
                )
                return model_id, first_chunk, rest_iter
            except (TimeoutError, ORTFError, httpx.HTTPError) as exc:
                if self.circuit_breaker is not None:
                    await self.circuit_breaker.record_failure(model_id)
                if isinstance(exc, ORTFError):
                    last_error = exc
                    if exc.status_code not in RETRYABLE_STATUS_CODES and exc.code != "pre_token_stream_failure":
                        raise
                else:
                    last_error = ORTFError(
                        status_code=504 if isinstance(exc, asyncio.TimeoutError) else 502,
                        message=f"Stream pre-first-token failure on '{model_id}': {exc}",
                        error_type="upstream_error",
                        code="pre_token_stream_failure",
                    )

        assert last_error is not None
        raise last_error

    async def chat_completion_stream(
        self, payload: dict[str, Any], decision: RouteDecision
    ) -> AsyncIterator[bytes]:
        _, first_chunk, rest_iter = await self.open_stream_with_failover(payload, decision)
        yield first_chunk
        async for chunk in rest_iter:
            yield chunk
