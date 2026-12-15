"""OpenAI-compatible adapter for a single-request phantomgpu relay."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx

from ortf.adapters.openai_compat import OpenAICompatAdapter
from ortf.config import ProviderEntryConfig
from ortf.models import ORTFError, RouteDecision

UNAVAILABLE_CODE = "phantomgpu_unavailable"
_BUSY_RETRY_DELAYS = (0.1, 0.2, 0.4)


def _unavailable(message: str) -> ORTFError:
    return ORTFError(503, message, "upstream_error", UNAVAILABLE_CODE)


class PhantomGPUAdapter(OpenAICompatAdapter):
    _trust_env = False

    def __init__(
        self,
        provider_config: ProviderEntryConfig,
        *,
        request_timeout_seconds: float = 90.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            provider_config, request_timeout_seconds=request_timeout_seconds, client=client
        )
        self._slot = asyncio.Semaphore(1)
        self._queue_timeout = min(10.0, request_timeout_seconds)

    async def _check_health(self) -> None:
        url = httpx.URL(self.base_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
            or not self.provider_config.default_model
            or not self.provider_config.api_key
        ):
            raise _unavailable(
                "phantomgpu needs a relay URL, model, and key. Run `phantomgpu serve` first."
            )
        request = self.client.build_request(
            "GET", f"{self.base_url.removesuffix('/v1')}/health", timeout=5.0
        )
        request.headers.pop("Authorization", None)
        response = await self.client.send(request, auth=None, follow_redirects=False)
        if not response.is_success:
            raise _unavailable(
                f"phantomgpu relay health check failed (HTTP {response.status_code}). "
                "Check `phantomgpu serve`."
            )

    @asynccontextmanager
    async def _open_completion(
        self, payload: dict[str, Any], decision: RouteDecision, *, stream: bool
    ) -> AsyncIterator[httpx.Response]:
        try:
            async with asyncio.timeout(self._queue_timeout):
                await self._slot.acquire()
        except TimeoutError as exc:
            raise ORTFError(
                503,
                "Timed out waiting for the current phantomgpu request to finish.",
                "upstream_error",
                "phantomgpu_queue_timeout",
            ) from exc

        try:
            await self._check_health()
            body = {
                name: value for name, value in payload.items() if name not in {"models", "provider"}
            }
            delays = iter(_BUSY_RETRY_DELAYS)
            while True:
                async with super()._open_completion(body, decision, stream=stream) as response:
                    if (
                        response.status_code != 503
                        or b"relay busy" not in (await response.aread()).lower()
                    ):
                        yield response
                        return
                delay = next(delays, None)
                if delay is None:
                    raise ORTFError(
                        503,
                        "phantomgpu relay is busy after retrying.",
                        "upstream_error",
                        "phantomgpu_busy",
                    )
                await asyncio.sleep(delay)
        except (httpx.RequestError, httpx.InvalidURL):
            raise _unavailable(
                "Could not reach the phantomgpu relay. Check `phantomgpu serve`."
            ) from None
        finally:
            self._slot.release()

    async def _response_error(self, response: httpx.Response, *, stream: bool) -> ORTFError:
        message = f"phantomgpu relay returned HTTP {response.status_code}."
        if response.status_code >= 500:
            return _unavailable(message)
        return ORTFError(
            response.status_code, message, "upstream_error", "phantomgpu_upstream_error"
        )
