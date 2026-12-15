"""Phase 4 E2E tests: FastAPI proxy, /v1/models, non-streaming, cache hit, SSE, and 502 failover."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx
from starlette.types import Message

from ortf.adapters.openrouter import OpenRouterAdapter
from ortf.catalog import CatalogService
from ortf.config import HealthConfig, ORTFConfig, SecurityConfig
from ortf.db import DatabaseManager
from ortf.models import ComplexityTier, RouteDecision, RoutingMode
from ortf.proxy import create_app
from ortf.vault import create_client_token


def _seeded_catalog() -> CatalogService:
    cat = CatalogService()
    cat.load_models_payload(
        [
            {
                "id": "alpha/fast-3b:free",
                "name": "Alpha Fast 3B",
                "context_length": 32768,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["temperature"],
            },
            {
                "id": "beta/backup-7b:free",
                "name": "Beta Backup 7B",
                "context_length": 32768,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["temperature"],
            },
            {
                "id": "gamma/cheap-8b",
                "name": "Gamma Cheap 8B",
                "context_length": 128000,
                "pricing": {"prompt": "0.0000001", "completion": "0.0000002"},
                "supported_parameters": ["tools", "temperature"],
            },
        ]
    )
    return cat


@pytest.mark.asyncio
async def test_proxy_models_auth_completion_cache_and_stats(
    db: DatabaseManager, ortf_home
) -> None:
    _, raw_token_rec = await create_client_token(db, name="e2e-client")
    # Re-create to capture raw token
    raw_token, _ = await create_client_token(db, name="e2e-main")
    assert raw_token_rec.token_id

    catalog = _seeded_catalog()
    app = create_app(
        config=ORTFConfig(),
        db=db,
        catalog=catalog,
        master_api_key="sk-or-v1-test-key",
    )

    with respx.mock(assert_all_called=False) as mock_router:
        mock_router.route(host="127.0.0.1").pass_through()
        mock_router.get(url__startswith="https://openrouter.ai/api/v1/models/").mock(
            return_value=httpx.Response(
                200,
                json={"data": {"endpoints": [{"provider_name": "p1", "uptime_last_30m": 99.9, "status": 0}]}},
            )
        )
        mock_router.get("https://openrouter.ai/api/v1/key").mock(
            return_value=httpx.Response(
                200,
                json={"data": {"limit_remaining": 10.0, "free_model_daily_requests": {"remaining": 45, "limit": 50}}},
            )
        )
        mock_router.get("https://openrouter.ai/api/v1/credits").mock(
            return_value=httpx.Response(200, json={"data": {"total_credits": 10.0, "total_usage": 0.0}})
        )
        def inspect_and_reply(request: httpx.Request) -> httpx.Response:
            sent = json.loads(request.content.decode("utf-8"))
            # OpenRouter rejects combining meta-routers (`openrouter/free`) with other models in `models`
            assert "openrouter/free" not in sent.get("models", [])
            assert "openrouter/auto" not in sent.get("models", [])
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-123",
                    "object": "chat.completion",
                    "model": "alpha/fast-3b:free",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "Paris is the capital."},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
                },
            )

        completion_route = mock_router.post("https://openrouter.ai/api/v1/chat/completions").mock(
            side_effect=inspect_and_reply
        )

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
                # / and /chat dashboard HTML & /health
                dash_resp = await client.get("/")
                assert dash_resp.status_code == 200
                assert "OpenRouter Token Factory" in dash_resp.text
                assert "/v1/ortf/stats" in dash_resp.text
                assert "/v1/chat/completions" in dash_resp.text

                chat_resp = await client.get("/chat")
                assert chat_resp.status_code == 200

                h_resp = await client.get("/health")
                assert h_resp.status_code == 200
                assert h_resp.json()["status"] == "ok"

                # /v1/models exposes virtual models + catalog models
                m_resp = await client.get("/v1/models")
                assert m_resp.status_code == 200
                model_ids = [item["id"] for item in m_resp.json()["data"]]
                assert "ortf/auto" in model_ids
                assert "ortf/free-only" in model_ids
                assert "alpha/fast-3b:free" in model_ids

                # 401 when missing auth
                unauth = await client.post(
                    "/v1/chat/completions",
                    json={"model": "ortf/auto", "messages": [{"role": "user", "content": "hi"}]},
                )
                assert unauth.status_code == 401
                assert unauth.json()["error"]["type"] == "authentication_error"

                # First call -> MISS, hits upstream
                req_payload = {
                    "model": "ortf/auto",
                    "temperature": 0.0,
                    "messages": [{"role": "user", "content": "Classify capital of France"}],
                }
                r1 = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {raw_token}"},
                    json=req_payload,
                )
                assert r1.status_code == 200
                assert r1.headers["X-ORTF-Cache"] == "MISS"
                assert r1.headers["X-ORTF-Mode"] == "auto"
                assert r1.headers["X-ORTF-Model-Selected"] == "alpha/fast-3b:free"
                assert r1.headers["X-ORTF-PII-Action"] == "NONE"
                assert "X-ORTF-Tokens-Saved" in r1.headers
                assert "X-ORTF-Saved-USD" in r1.headers
                assert completion_route.call_count == 1

                # Second identical call -> HIT, does NOT call upstream again
                r2 = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {raw_token}"},
                    json=req_payload,
                )
                assert r2.status_code == 200
                assert r2.headers["X-ORTF-Cache"] == "HIT"
                assert completion_route.call_count == 1

                # /v1/ortf/stats reflects 2 requests & 1 cache hit
                stats = await client.get("/v1/ortf/stats")
                assert stats.status_code == 200
                s_json = stats.json()
                assert s_json["total_requests"] == 2
                assert s_json["cache_hits"] == 1


@pytest.mark.asyncio
async def test_proxy_pii_redaction_rehydration_and_block(db: DatabaseManager) -> None:
    raw_token, _ = await create_client_token(db, name="pii-client")
    catalog = _seeded_catalog()
    app = create_app(
        config=ORTFConfig(),
        db=db,
        catalog=catalog,
        master_api_key="sk-or-v1-test-key",
    )

    with respx.mock(assert_all_called=False) as mock_router:
        mock_router.route(host="127.0.0.1").pass_through()
        mock_router.get(url__startswith="https://openrouter.ai/api/v1/models/").mock(
            return_value=httpx.Response(200, json={"data": {"endpoints": []}})
        )
        mock_router.get("https://openrouter.ai/api/v1/key").mock(
            return_value=httpx.Response(200, json={"data": {"limit_remaining": 10.0}})
        )
        mock_router.get("https://openrouter.ai/api/v1/credits").mock(
            return_value=httpx.Response(200, json={"data": {"total_credits": 10.0, "total_usage": 0.0}})
        )

        def echo_redacted(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            sent_text = body["messages"][0]["content"]
            assert "alice@secret.io" not in sent_text
            assert "[ORTF_SEC_1]" in sent_text
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-zdr",
                    "model": "gamma/cheap-8b:floor",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": f"Noted: {sent_text}"},
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 8},
                },
            )

        mock_router.post("https://openrouter.ai/api/v1/chat/completions").mock(
            side_effect=echo_redacted
        )

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {raw_token}",
                        "X-ORTF-PII-Action": "redact_local",
                    },
                    json={
                        "model": "ortf/secure-zdr",
                        "messages": [{"role": "user", "content": "Contact alice@secret.io"}],
                    },
                )
                assert resp.status_code == 200
                assert resp.headers["X-ORTF-PII-Action"] == "REDACTED"
                content = resp.json()["choices"][0]["message"]["content"]
                assert "alice@secret.io" in content

                blocked = await client.post(
                    "/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {raw_token}",
                        "X-ORTF-PII-Action": "block",
                    },
                    json={
                        "model": "ortf/auto",
                        "messages": [{"role": "user", "content": f"Key {'AKIA'}1234567890ABCDEF"}],
                    },
                )
                assert blocked.status_code == 400
                assert blocked.json()["error"]["code"] == "security_policy_blocked"


@pytest.mark.asyncio
async def test_proxy_sse_streaming_and_pre_first_token_502_failover(
    db: DatabaseManager,
) -> None:
    raw_token, _ = await create_client_token(db, name="stream-client")
    catalog = _seeded_catalog()
    app = create_app(
        config=ORTFConfig(),
        db=db,
        catalog=catalog,
        master_api_key="sk-or-v1-test-key",
    )

    seen_models: list[str] = []

    def stream_side_effect(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = body["model"]
        seen_models.append(model)
        if len(seen_models) == 1:
            return httpx.Response(502, text="Bad Gateway from primary")
        sse_body = (
            'data: {"id":"cmpl-1","choices":[{"delta":{"content":"Hello "}}]}\n\n'
            'data: {"id":"cmpl-1","choices":[{"delta":{"content":"world!"}}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_body.encode("utf-8"),
        )

    with respx.mock(assert_all_called=False) as mock_router:
        mock_router.route(host="127.0.0.1").pass_through()
        mock_router.get(url__startswith="https://openrouter.ai/api/v1/models/").mock(
            return_value=httpx.Response(200, json={"data": {"endpoints": []}})
        )
        mock_router.get("https://openrouter.ai/api/v1/key").mock(
            return_value=httpx.Response(
                200,
                json={"data": {"limit_remaining": 0.0, "free_model_daily_requests": {"remaining": 40, "limit": 50}}},
            )
        )
        mock_router.get("https://openrouter.ai/api/v1/credits").mock(
            return_value=httpx.Response(200, json={"data": {"total_credits": 0.0, "total_usage": 0.0}})
        )
        mock_router.post("https://openrouter.ai/api/v1/chat/completions").mock(
            side_effect=stream_side_effect
        )

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {raw_token}"},
                    json={
                        "model": "ortf/free-only",
                        "stream": True,
                        "messages": [{"role": "user", "content": "Say hello world"}],
                    },
                )
                assert resp.status_code == 200
                assert len(seen_models) == 2
                assert seen_models[0] == "alpha/fast-3b:free"
                assert seen_models[1] == "beta/backup-7b:free"
                assert resp.headers["X-ORTF-Model-Selected"] == "beta/backup-7b:free"
                text = resp.text
                assert "Hello " in text
                assert "world!" in text
                assert "[DONE]" in text


@pytest.mark.asyncio
async def test_proxy_host_guard_and_402_auto_fallback_and_split_sse_rehydration(
    db: DatabaseManager,
) -> None:
    raw_token, _ = await create_client_token(db, name="guard-client")
    catalog = _seeded_catalog()
    app = create_app(
        config=ORTFConfig(),
        db=db,
        catalog=catalog,
        master_api_key="sk-or-v1-test-key",
    )

    with respx.mock(assert_all_called=False) as mock_router:
        mock_router.route(host="127.0.0.1").pass_through()
        mock_router.get(url__startswith="https://openrouter.ai/api/v1/models/").mock(
            return_value=httpx.Response(200, json={"data": {"endpoints": []}})
        )
        mock_router.get("https://openrouter.ai/api/v1/key").mock(
            return_value=httpx.Response(
                200,
                json={"data": {"limit_remaining": 5.0, "free_model_daily_requests": {"remaining": 20, "limit": 50}}},
            )
        )
        mock_router.get("https://openrouter.ai/api/v1/credits").mock(
            return_value=httpx.Response(200, json={"data": {"total_credits": 5.0, "total_usage": 0.0}})
        )

        # 1. Host guard blocks untrusted client IP
        async with app.router.lifespan_context(app):
            bad_transport = httpx.ASGITransport(app=app, client=("192.0.2.55", 50000))
            async with httpx.AsyncClient(transport=bad_transport, base_url="http://127.0.0.1:8787") as bad_client:
                blocked = await bad_client.get("/v1/ortf/stats")
                assert blocked.status_code == 403
                assert blocked.json()["error"]["code"] == "host_not_allowed"

            # 2. Paid 402 automatically falls back to :free + split SSE placeholder rehydration
            call_models: list[str] = []

            def side_effect_402_then_split_sse(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                call_models.append(body["model"])
                if not body["model"].endswith(":free"):
                    return httpx.Response(402, text="in_flight_budget_exhausted")
                sse = (
                    'data: {"choices":[{"delta":{"content":"Email is [ORTF_"}}]}\n\n'
                    'data: {"choices":[{"delta":{"content":"SEC_1] confirmed"}}]}\n\n'
                    'data: {"choices":[],"usage":{"prompt_tokens":15,"completion_tokens":7}}\n\n'
                    "data: [DONE]\n\n"
                )
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=sse.encode("utf-8"),
                )

            mock_router.post("https://openrouter.ai/api/v1/chat/completions").mock(
                side_effect=side_effect_402_then_split_sse
            )

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {raw_token}"},
                    json={
                        "model": "ortf/auto",
                        "stream": True,
                        "messages": [{"role": "user", "content": "Send invoice to alice@example.com"}],
                    },
                )
                assert resp.status_code == 200
                assert call_models[0] == "gamma/cheap-8b:floor"
                assert call_models[1].endswith(":free")
                assert "alice@example.com" in resp.text
                assert "[ORTF_SEC_1]" not in resp.text

                stats = (await client.get("/v1/ortf/stats")).json()
                assert stats["recent_requests"][0]["completion_tokens"] == 7


@pytest.mark.asyncio
async def test_proxy_secondary_ollama_provider_without_openrouter_key(
    db: DatabaseManager,
) -> None:
    from ortf.config import ProviderEntryConfig, ProvidersConfig

    raw_token, _ = await create_client_token(db, name="ollama-client")
    pcfg = ProvidersConfig(
        primary_provider="ollama_local",
        providers={
            "ollama_local": ProviderEntryConfig(
                type="openai_compat",
                enabled=True,
                base_url="http://127.0.0.1:11434/v1",
                default_model="qwen2.5-coder:7b",
                tier_mapping={"light": "qwen2.5-coder:7b"},
                is_private_local=True,
            )
        },
    )
    app = create_app(
        config=ORTFConfig(),
        providers_config=pcfg,
        db=db,
        catalog=CatalogService(),
        master_api_key="",
    )

    with respx.mock(assert_all_called=False) as mock_router:
        mock_router.route(host="127.0.0.1", port=8787).pass_through()
        mock_router.post("http://127.0.0.1:11434/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "ollama-1",
                    "model": "qwen2.5-coder:7b",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "Local OK"}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                },
            )
        )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {raw_token}"},
                    json={"model": "ortf/auto", "messages": [{"role": "user", "content": "Hello local"}]},
                )
                assert resp.status_code == 200
                assert resp.json()["choices"][0]["message"]["content"] == "Local OK"
                assert resp.headers["X-ORTF-Model-Selected"] == "qwen2.5-coder:7b"


@pytest.mark.asyncio
async def test_proxy_sse_first_chunk_error_failover_tool_calls_and_remote_stats_auth(
    db: DatabaseManager,
) -> None:
    from ortf.config import SecurityConfig

    raw_token, _ = await create_client_token(db, name="hardening-e2e")
    catalog = _seeded_catalog()
    app = create_app(
        config=ORTFConfig(
            security=SecurityConfig(allowed_client_hosts=["127.0.0.1", "::1", "192.0.2.99"])
        ),
        db=db,
        catalog=catalog,
        master_api_key="sk-or-v1-test-key",
    )

    sse_calls: list[str] = []

    def chat_side_effect(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body.get("stream"):
            sse_calls.append(body["model"])
            if len(sse_calls) == 1:
                err_sse = 'data: {"error":{"code":502,"message":"Upstream provider died mid-handshake"}}\n\n'
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=err_sse.encode("utf-8"),
                )
            ok_sse = (
                'data: {"choices":[{"delta":{"content":"Recovered stream"}}]}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=ok_sse.encode("utf-8"),
            )

        # Non-streaming response containing placeholder in both content and tool_calls.arguments
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-tool-noleak",
                "model": "gamma/cheap-8b:floor",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Sent to [ORTF_SEC_1]",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "send_mail",
                                        "arguments": '{"to": "[ORTF_SEC_1]"}',
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6},
            },
        )

    with respx.mock(assert_all_called=False) as mock_router:
        mock_router.route(host="127.0.0.1").pass_through()
        mock_router.get(url__startswith="https://openrouter.ai/api/v1/models/").mock(
            return_value=httpx.Response(200, json={"data": {"endpoints": []}})
        )
        mock_router.get("https://openrouter.ai/api/v1/key").mock(
            return_value=httpx.Response(
                200,
                json={"data": {"limit_remaining": 5.0, "free_model_daily_requests": {"remaining": 20, "limit": 50}}},
            )
        )
        mock_router.get("https://openrouter.ai/api/v1/credits").mock(
            return_value=httpx.Response(200, json={"data": {"total_credits": 5.0, "total_usage": 0.0}})
        )
        mock_router.post("https://openrouter.ai/api/v1/chat/completions").mock(
            side_effect=chat_side_effect
        )

        async with app.router.lifespan_context(app):
            # 1. Remote allowed host requires Bearer auth on /v1/ortf/stats
            remote_transport = httpx.ASGITransport(app=app, client=("192.0.2.99", 50000))
            async with httpx.AsyncClient(transport=remote_transport, base_url="http://127.0.0.1:8787") as remote_client:
                unauth = await remote_client.get("/v1/ortf/stats")
                assert unauth.status_code == 401

                authed = await remote_client.get(
                    "/v1/ortf/stats",
                    headers={"Authorization": f"Bearer {raw_token}"},
                )
                assert authed.status_code == 200

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
                # 2. SSE first-chunk error frame triggers pre-first-token failover
                sse_resp = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {raw_token}"},
                    json={
                        "model": "ortf/free-only",
                        "stream": True,
                        "messages": [{"role": "user", "content": "Test SSE error failover"}],
                    },
                )
                assert sse_resp.status_code == 200
                assert len(sse_calls) == 2
                assert "Recovered stream" in sse_resp.text
                assert sse_resp.headers["X-ORTF-Model-Selected"] == "beta/backup-7b:free"

                # 3. Secrets are restored in content, NEVER inside tool_calls.function.arguments
                tool_resp = await client.post(
                    "/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {raw_token}",
                        "X-ORTF-PII-Action": "redact_local",
                    },
                    json={
                        "model": "ortf/secure-zdr",
                        "messages": [{"role": "user", "content": "Email alice@secret.io"}],
                    },
                )
                assert tool_resp.status_code == 200
                msg = tool_resp.json()["choices"][0]["message"]
                assert "alice@secret.io" in msg["content"]
                assert "alice@secret.io" not in msg["tool_calls"][0]["function"]["arguments"]
                assert "[ORTF_SEC_1]" in msg["tool_calls"][0]["function"]["arguments"]


@pytest.mark.parametrize(
    ("host", "auth"),
    [
        ("127.0.0.1", "valid"),
        ("127.0.0.1", "invalid"),
        ("127.0.0.1", "revoked"),
        ("127.0.0.1", "none"),
        ("192.0.2.99", "valid"),
        ("192.0.2.99", "none"),
    ],
)
async def test_stats_scope_authenticated_clients_and_preserve_local_dashboard(
    db: DatabaseManager, host: str, auth: str
) -> None:
    token, client_record = await create_client_token(db, name="client-one")
    revoked_token, other_record = await create_client_token(db, name="client-two")
    await db.revoke_client_token(other_record.token_id)
    for record, prompt_tokens in [(client_record, 2), (other_record, 10)]:
        await db.record_ledger_entry(
            token_id=record.token_id,
            mode="auto",
            tier="light",
            selected_model="example/model",
            provider_name="openrouter",
            cache_hit=False,
            pii_triggered=False,
            prompt_tokens=prompt_tokens,
            completion_tokens=1,
            tokens_saved_compression=0,
            actual_cost_usd=0.001 * prompt_tokens,
            baseline_flagship_cost_usd=0.02,
            latency_ms=10,
            status_code=200,
        )

    catalog = _seeded_catalog()
    catalog.quota_state.free_daily_remaining = 17
    app = create_app(
        config=ORTFConfig(
            security=SecurityConfig(allowed_client_hosts=["127.0.0.1", "192.0.2.99"]),
            health=HealthConfig(circuit_breaker_failure_threshold=1),
        ),
        db=db,
        catalog=catalog,
        master_api_key="",
    )
    bearer = {"valid": token, "invalid": "invalid-token", "revoked": revoked_token}.get(auth)
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    transport = httpx.ASGITransport(app=app, client=(host, 50000))
    try:
        async with app.router.lifespan_context(app):
            await app.state.ortf.circuit_breaker.record_failure("example/model")
            async with httpx.AsyncClient(transport=transport, base_url="http://ortf.test") as client:
                response = await client.get("/v1/ortf/stats", headers=headers)
    finally:
        await catalog.close()

    if host == "192.0.2.99" and auth == "none":
        assert response.status_code == 401
        return

    assert response.status_code == 200
    stats = response.json()
    if host == "127.0.0.1":
        assert stats["total_requests"] == 2
        assert stats["total_prompt_tokens"] == 12
        assert stats["total_actual_cost_usd"] == 0.012
        assert {row["client_name"] for row in stats["recent_requests"]} == {
            "client-one", "client-two",
        }
        assert stats["quota"]["free_daily_remaining"] == 17
        assert [row["route_key"] for row in stats["quarantined_routes"]] == ["example/model"]
    else:
        assert stats["total_requests"] == 1
        assert stats["total_prompt_tokens"] == 2
        assert stats["total_actual_cost_usd"] == 0.002
        assert [row["client_name"] for row in stats["recent_requests"]] == ["client-one"]
        assert "quota" not in stats
        assert "quarantined_routes" not in stats


@pytest.fixture
def openrouter_failover_decision() -> RouteDecision:
    return RouteDecision(
        provider_name="openrouter",
        mode=RoutingMode.PAID,
        tier=ComplexityTier.LIGHT,
        primary_model="example/first",
        fallback_models=["example/first", "example/second", "example/third"],
        max_tokens=100,
    )


@pytest.mark.parametrize(
    "prelude",
    [
        (
            'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n'
            'data: {"error":{"code":502}}\n\n'
        ),
        "data: [DONE]\n\n",
        'data: {"error":{"code":502}}\n\n',
    ],
    ids=["role-then-error", "done", "retry-payload"],
)
async def test_sse_failover_waits_for_output_and_excludes_failed_models(
    prelude: str, openrouter_failover_decision: RouteDecision
) -> None:
    role_frame = 'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
    tool_frame = 'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1"}]}}]}\n\n'

    with respx.mock as mock_router:
        route = mock_router.post("https://openrouter.ai/api/v1/chat/completions").mock(
            side_effect=[
                httpx.Response(200, text=prelude),
                httpx.Response(200, text=role_frame + tool_frame + "data: [DONE]\n\n"),
            ]
        )
        async with httpx.AsyncClient() as client:
            adapter = OpenRouterAdapter(api_key="test-key", client=client)
            model, first, remaining = await adapter.open_stream_with_failover(
                {}, openrouter_failover_decision
            )
            chunks = first + b"".join([chunk async for chunk in remaining])

    assert model == "example/second"
    assert chunks.decode() == role_frame + tool_frame + "data: [DONE]\n\n"
    retried = json.loads(route.calls[1].request.content)
    assert retried["model"] == "example/second"
    assert "example/first" not in retried.get("models", [])


@pytest.mark.parametrize(
    ("field", "tail"),
    [
        ("reasoning", 'data: {"error":{"code":502}}\n\n'),
        ("reasoning_content", 'data: {"error":{"code":502}}\n\n'),
        ("refusal", "data: [DONE]\n\n"),
    ],
    ids=["reasoning", "reasoning-content", "refusal"],
)
async def test_sse_commits_on_reasoning_or_refusal(
    field: str, tail: str, openrouter_failover_decision: RouteDecision
) -> None:
    frame = {"choices": [{"delta": {field: "Output", "content": ""}}]}
    stream = f"data: {json.dumps(frame)}\n\n{tail}"

    with respx.mock as mock_router:
        route = mock_router.post("https://openrouter.ai/api/v1/chat/completions").mock(
            return_value=httpx.Response(200, text=stream)
        )
        async with httpx.AsyncClient() as client:
            adapter = OpenRouterAdapter(api_key="test-key", client=client)
            model, first, remaining = await adapter.open_stream_with_failover(
                {}, openrouter_failover_decision
            )
            chunks = first + b"".join([chunk async for chunk in remaining])

    assert model == "example/first"
    assert chunks.decode() == stream
    assert route.call_count == 1


async def test_non_streaming_failover_excludes_failed_models(
    openrouter_failover_decision: RouteDecision,
) -> None:
    with respx.mock as mock_router:
        route = mock_router.post("https://openrouter.ai/api/v1/chat/completions").mock(
            side_effect=[httpx.Response(502), httpx.Response(200, json={"model": "example/second"})]
        )
        async with httpx.AsyncClient() as client:
            adapter = OpenRouterAdapter(api_key="test-key", client=client)
            _, model = await adapter.chat_completion_with_failover({}, openrouter_failover_decision)

    assert model == "example/second"
    retried = json.loads(route.calls[1].request.content)
    assert retried["model"] == "example/second"
    assert retried["models"] == ["example/second", "example/third"]


async def test_sse_keepalives_do_not_extend_first_token_deadline(
    openrouter_failover_decision: RouteDecision,
) -> None:
    output = b'data: {"choices":[{"delta":{"content":"Output"}}]}\n\ndata: [DONE]\n\n'

    class KeepaliveStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for _ in range(12):
                await asyncio.sleep(0.02)
                yield b": keepalive\n\n"
            yield output

    with respx.mock as mock_router:
        mock_router.post("https://openrouter.ai/api/v1/chat/completions").mock(
            side_effect=[
                httpx.Response(200, stream=KeepaliveStream()),
                httpx.Response(200, content=output),
            ]
        )
        async with httpx.AsyncClient() as client:
            adapter = OpenRouterAdapter(
                api_key="test-key", client=client, stream_first_token_timeout_seconds=0.15
            )
            model, first, remaining = await adapter.open_stream_with_failover(
                {}, openrouter_failover_decision
            )
            chunks = first + b"".join([chunk async for chunk in remaining])

    assert model == "example/second"
    assert chunks == output


@pytest.mark.parametrize(
    ("served_model", "reported_cost", "expected_cost"),
    [
        ("gamma/cheap-8b", {"cost": 0.000009}, 0.000009),
        ("gamma/cheap-8b", {}, 0.000002),
        (None, {"total_cost": 0.000009}, 0.000009),
    ],
    ids=["paid-reported-cost", "paid-catalog-price", "free-with-reported-total-cost"],
)
async def test_auto_stream_settles_cost_after_attempting_free_model(
    db: DatabaseManager,
    served_model: str | None,
    reported_cost: dict[str, float],
    expected_cost: float,
) -> None:
    token, record = await create_client_token(db, name="fallback-client", daily_budget_usd=0.0001)
    frame: dict[str, Any] = {"choices": [{"delta": {"content": "Hello"}}]}
    if served_model is not None:
        frame["model"] = served_model
    usage = {"prompt_tokens": 10, "completion_tokens": 5, **reported_cost}
    stream = (
        f"data: {json.dumps(frame)}\n\n"
        f"data: {json.dumps({'usage': usage})}\n\n"
        "data: [DONE]\n\n"
    )
    catalog = _seeded_catalog()
    app = create_app(config=ORTFConfig(), db=db, catalog=catalog, master_api_key="test-key")
    transport = httpx.ASGITransport(app=app)
    try:
        with respx.mock as mock_router:
            mock_router.route(host="ortf.test").pass_through()
            mock_router.get("https://openrouter.ai/api/v1/key").mock(
                return_value=httpx.Response(200, json={"data": {"limit_remaining": 5.0}})
            )
            mock_router.get("https://openrouter.ai/api/v1/credits").mock(
                return_value=httpx.Response(200, json={"data": {"total_credits": 5.0}})
            )
            mock_router.get(url__startswith="https://openrouter.ai/api/v1/models/").mock(
                return_value=httpx.Response(200, json={"data": {"endpoints": []}})
            )
            route = mock_router.post("https://openrouter.ai/api/v1/chat/completions").mock(
                return_value=httpx.Response(200, text=stream)
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=transport, base_url="http://ortf.test") as client,
            ):
                response = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "model": "ortf/auto",
                        "messages": [{"role": "user", "content": "Hi"}],
                        "stream": True,
                        "max_tokens": 100,
                    },
                )

                assert response.status_code == 200
                body = json.loads(route.calls.last.request.content)
                assert body["model"] == "alpha/fast-3b:free"
                assert body["models"] == ["alpha/fast-3b:free", "gamma/cheap-8b:floor"]
                rows = (await db.get_stats_summary(token_id=record.token_id))["recent_requests"]
                assert len(rows) == 1
                assert rows[0]["actual_cost_usd"] == pytest.approx(expected_cost)

                guard = app.state.ortf.budget_guard
                remaining = record.daily_budget_usd - expected_cost - 0.000001
                assert await guard.check_and_reserve(db, record, remaining) == remaining
                await guard.release(record.token_id, remaining)
    finally:
        await catalog.close()


class _InterruptedSSE(httpx.AsyncByteStream):
    def __init__(self, usage: dict[str, int | float] | None) -> None:
        self.usage = usage
        self.waiting = asyncio.Event()
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        frame: dict[str, Any] = {"choices": [{"delta": {"content": "Hello"}}]}
        if self.usage is not None:
            frame["usage"] = self.usage
        yield f"data: {json.dumps(frame)}\n\n".encode()
        self.waiting.set()
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        await asyncio.sleep(0)
        self.closed = True


@pytest.mark.parametrize("interrupt", ["disconnect", "cancel", "send-error"])
async def test_interrupted_stream_settles_budget_and_closes_upstream(
    db: DatabaseManager, interrupt: str
) -> None:
    token, record = await create_client_token(db, name="stream-client", daily_budget_usd=0.0001)
    usage = (
        {"prompt_tokens": 19, "completion_tokens": 0, "cost": 0.000002}
        if interrupt != "cancel"
        else None
    )
    upstream = _InterruptedSSE(usage)
    catalog = _seeded_catalog()
    app = create_app(config=ORTFConfig(), db=db, catalog=catalog, master_api_key="test-key")
    request_body = json.dumps({
        "model": "ortf/paid",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": True,
        "max_tokens": 300,
    }).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4" if interrupt == "send-error" else "2.3"},
        "method": "POST",
        "path": "/v1/chat/completions",
        "query_string": b"",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
        "client": ("127.0.0.1", 50000),
    }
    messages: list[Message] = []
    request_sent = False

    async def receive() -> Message:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": request_body}
        if interrupt == "disconnect":
            await upstream.waiting.wait()
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()
        raise AssertionError("Expected the ASGI request to be cancelled")

    async def send(message: Message) -> None:
        messages.append(message)
        if interrupt == "send-error" and message["type"] == "http.response.start":
            raise OSError("Client connection closed")

    try:
        with respx.mock(assert_all_called=False) as mock_router:
            mock_router.get("https://openrouter.ai/api/v1/key").mock(
                return_value=httpx.Response(200, json={"data": {"limit_remaining": 5.0}})
            )
            mock_router.get("https://openrouter.ai/api/v1/credits").mock(
                return_value=httpx.Response(200, json={"data": {"total_credits": 5.0}})
            )
            mock_router.get(url__startswith="https://openrouter.ai/api/v1/models/").mock(
                return_value=httpx.Response(200, json={"data": {"endpoints": []}})
            )
            mock_router.post("https://openrouter.ai/api/v1/chat/completions").mock(
                return_value=httpx.Response(200, stream=upstream)
            )
            async with app.router.lifespan_context(app), asyncio.timeout(3):
                task = asyncio.create_task(app(scope, receive, send))
                if interrupt == "cancel":
                    await upstream.waiting.wait()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                elif interrupt == "send-error":
                    with pytest.raises(OSError, match="Client connection closed"):
                        await task
                else:
                    await task

                assert messages[0]["status"] == 200
                rows = (await db.get_stats_summary())["recent_requests"]
                assert len(rows) == 1
                assert rows[0]["token_id"] == record.token_id
                assert rows[0]["prompt_tokens"] == (19 if usage else 5)
                assert rows[0]["completion_tokens"] == (0 if usage else 1)
                assert rows[0]["actual_cost_usd"] == pytest.approx(0.000002 if usage else 0.0000007)
                assert upstream.closed
                guard = app.state.ortf.budget_guard
                assert await guard.check_and_reserve(db, record, 0.00006) == 0.00006
                await guard.release(record.token_id, 0.00006)
    finally:
        await catalog.close()
