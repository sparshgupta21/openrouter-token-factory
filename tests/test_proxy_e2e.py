"""Phase 4 E2E tests: FastAPI proxy, /v1/models, non-streaming, cache hit, SSE, and 502 failover."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from ortf.catalog import CatalogService
from ortf.config import ORTFConfig
from ortf.db import DatabaseManager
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
