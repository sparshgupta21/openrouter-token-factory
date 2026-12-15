"""Exercise the phantomgpu route with a mocked relay and real proxy settlement."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
import yaml
from fastapi import FastAPI
from starlette.types import Message
from typer.testing import CliRunner

from ortf.catalog import CatalogService
from ortf.cli import app as cli_app
from ortf.config import ORTFConfig
from ortf.db import DatabaseManager
from ortf.models import PIIAction, RoutingMode
from ortf.proxy import create_app
from ortf.vault import create_client_token

RELAY = "http://127.0.0.1:9876"
OPENROUTER = "https://openrouter.ai/api/v1"
MODEL = "colab/test-model"
PHANTOM = "ortf/phantomgpu"
KEY = "relay-test-key"
SSE = (
    b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
    b'data: {"choices":[],"usage":{"prompt_tokens":9,"completion_tokens":2,"cost":0.01}}\n\n'
    b"data: [DONE]\n\n"
)


def completion(model: str = MODEL, *, content: str = "hello") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chat-test",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 2, "cost": 0.01},
        },
    )


def payload(**overrides: Any) -> dict[str, Any]:
    return {
        "model": PHANTOM,
        "messages": [{"role": "user", "content": "Say hello."}],
        **overrides,
    }


@pytest.fixture
def configure_relay(ortf_home: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    # Exercise the offline counter without downloading tokenizer data on a cold cache.
    monkeypatch.setattr("ortf.compressor._get_encoding", lambda: None)
    for name in ("BASE_URL", "API_KEY", "MODEL"):
        monkeypatch.delenv(f"PHANTOMGPU_{name}", raising=False)
    monkeypatch.setenv("PHANTOMGPU_HOME", str(ortf_home / "relay"))

    def configure(settings: dict[str, Any] | None = None, *, primary: str = "openrouter") -> None:
        if settings is None:
            settings = {"base_url": f"{RELAY}/v1", "api_key": KEY, "default_model": MODEL}
        (ortf_home / "providers.yaml").write_text(
            yaml.safe_dump(
                {
                    "primary_provider": primary,
                    "providers": {"phantomgpu": {"enabled": True, **settings}},
                }
            ),
            encoding="utf-8",
        )

    return configure


@asynccontextmanager
async def proxy_client(
    db: DatabaseManager,
    *,
    master_key: str = "",
    budget: float = 1.0,
    config: ORTFConfig | None = None,
    modes: list[RoutingMode] | None = None,
    privacy: PIIAction = PIIAction.AUTO_UPGRADE_ZDR,
) -> AsyncIterator[tuple[httpx.AsyncClient, FastAPI, str]]:
    raw_token, token = await create_client_token(
        db, name="relay-client", daily_budget_usd=budget, allowed_modes=modes, privacy_level=privacy
    )
    catalog = CatalogService()
    catalog.load_models_payload(
        [{"id": MODEL, "pricing": {"prompt": "0.000001", "completion": "0.000001"}}]
    )
    app = create_app(config=config, db=db, catalog=catalog, master_api_key=master_key)
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://localhost:8787",
                headers={"Authorization": f"Bearer {raw_token}"},
            ) as client,
        ):
            yield client, app, token.token_id
    finally:
        await catalog.close()


def mock_health(mock: respx.MockRouter, base: str = RELAY) -> respx.Route:
    def check(request: httpx.Request) -> httpx.Response:
        assert "Authorization" not in request.headers
        return httpx.Response(200, json={"status": "ok"})

    return mock.get(f"{base}/health").mock(side_effect=check)


@pytest.mark.parametrize("mode_header", [False, True])
async def test_phantomgpu_routes_at_zero_cost(db, configure_relay, mode_header) -> None:
    configure_relay()
    headers = {"X-ORTF-Mode": "phantomgpu"} if mode_header else {}
    body = payload(model="foreign/model", provider={"sort": "price"}, models=["foreign/model"])
    if not mode_header:
        body["model"] = PHANTOM

    def inspect(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {KEY}"
        sent = json.loads(request.content)
        assert sent["model"] == MODEL
        assert "provider" not in sent and "models" not in sent
        return completion()

    with respx.mock() as mock:
        mock_health(mock)
        mock.post(f"{RELAY}/v1/chat/completions").mock(side_effect=inspect)
        async with proxy_client(db, budget=0.000001) as (client, app, token_id):
            response = await client.post("/v1/chat/completions", json=body, headers=headers)
            assert response.status_code == 200, response.text
            assert response.json() == completion().json()
            assert response.headers["X-ORTF-Mode"] == "phantomgpu"
            assert await db.get_daily_spend_usd(token_id) == 0.0
            token = await db.get_client_token(token_id)
            guard = app.state.ortf.budget_guard
            assert await guard.check_and_reserve(db, token, 0.000001) == 0.000001
            await guard.release(token_id, 0.000001)
    async with db.conn.execute(
        "SELECT provider_name, actual_cost_usd, prompt_tokens, completion_tokens FROM request_ledger"
    ) as cursor:
        assert tuple(await cursor.fetchone()) == ("phantomgpu", 0.0, 9, 2)


async def test_phantomgpu_uses_prompt_cache(db, configure_relay) -> None:
    configure_relay()
    with respx.mock() as mock:
        health = mock_health(mock)
        upstream = mock.post(f"{RELAY}/v1/chat/completions").mock(return_value=completion())
        async with proxy_client(db) as (client, _, _):
            first = await client.post("/v1/chat/completions", json=payload())
            second = await client.post("/v1/chat/completions", json=payload())

    assert first.headers["X-ORTF-Cache"] == "MISS"
    assert second.status_code == 200
    assert second.headers["X-ORTF-Cache"] == "HIT"
    assert second.json() == first.json()
    assert health.call_count == upstream.call_count == 1


@pytest.mark.parametrize(
    ("key_field", "file_shape"),
    [("api_key", "single"), ("key", "list"), ("api_key", "mapping"), ("key", "wrapped")],
)
@pytest.mark.parametrize("source", ["file", "environment", "config", "mixed"])
async def test_phantomgpu_settings_precedence(
    db, configure_relay, ortf_home, monkeypatch, caplog, key_field, file_shape, source
) -> None:
    caplog.set_level(logging.DEBUG)
    relay_home = ortf_home / "custom-relay"
    relay_home.mkdir()
    monkeypatch.setenv("PHANTOMGPU_HOME", str(relay_home))
    latest = {
        "base_url": f"{RELAY}/v1",
        "model": "file/model",
        key_field: KEY,
        "started_at": "2026-12-16T12:00:00+02:00",
    }
    older = {
        "base_url": "http://127.0.0.1:9999/v1",
        "model": "old/model",
        "key": "old-test-key",
        "started_at": "2026-12-16T12:30:00+03:00",
    }
    endpoints = {
        "single": latest,
        "list": [older, latest],
        "mapping": {"old": older, "new": latest},
        "wrapped": {"endpoints": [older, latest]},
    }
    endpoint_file = relay_home / "endpoints.json"
    endpoint_file.write_text(json.dumps(endpoints[file_shape]), encoding="utf-8")
    endpoint_file.chmod(0o600)
    if source in {"environment", "config"}:
        monkeypatch.setenv("PHANTOMGPU_BASE_URL", "http://127.0.0.1:9877/v1")
        monkeypatch.setenv("PHANTOMGPU_MODEL", "env/model")
        monkeypatch.setenv("PHANTOMGPU_API_KEY", "env-test-key")
    if source == "mixed":
        monkeypatch.setenv("PHANTOMGPU_MODEL", "env/model")

    config_settings = {
        "config": {
            "base_url": "http://127.0.0.1:9878/v1",
            "default_model": "config/model",
            "api_key": "config-test-key",
        },
        "mixed": {"api_key": "config-test-key"},
    }
    configure_relay(config_settings.get(source, {}))
    base, model, key = {
        "file": (RELAY, "file/model", KEY),
        "environment": ("http://127.0.0.1:9877", "env/model", "env-test-key"),
        "config": ("http://127.0.0.1:9878", "config/model", "config-test-key"),
        "mixed": (RELAY, "env/model", "config-test-key"),
    }[source]

    def inspect(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {key}"
        assert json.loads(request.content)["model"] == model
        return completion(model)

    with respx.mock() as mock:
        mock_health(mock, base)
        upstream = mock.post(f"{base}/v1/chat/completions").mock(side_effect=inspect)
        async with proxy_client(db) as (client, _, _):
            response = await client.post("/v1/chat/completions", json=payload())
            upstream.respond(401, json={"error": {"message": f"Invalid key: {key}"}})
            error = await client.post("/v1/chat/completions", json=payload(temperature=1))
    assert response.status_code == 200, response.text
    assert response.json()["model"] == model
    assert error.status_code == 401
    for credential in (key, KEY):
        assert credential not in error.text
        assert credential not in caplog.text


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("exhausted", [False, True])
async def test_phantomgpu_retries_relay_busy(db, configure_relay, stream, exhausted) -> None:
    configure_relay()
    busy = httpx.Response(503, json={"error": {"message": "relay busy"}})
    success = httpx.Response(200, content=SSE) if stream else completion()
    with respx.mock() as mock:
        mock_health(mock)
        attempts = mock.post(f"{RELAY}/v1/chat/completions").mock(
            side_effect=[busy, busy, busy, busy if exhausted else success]
        )
        async with proxy_client(db) as (client, _, _):
            response = await client.post("/v1/chat/completions", json=payload(stream=stream))
    assert attempts.call_count == 4
    if exhausted:
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "phantomgpu_busy"
    elif stream:
        assert response.status_code == 200
        assert response.content == SSE
    else:
        assert response.json() == success.json()


@pytest.mark.parametrize("stream", [False, True])
async def test_phantomgpu_serializes_concurrent_requests(db, configure_relay, stream) -> None:
    configure_relay()
    started = asyncio.Event()
    finish = asyncio.Event()

    class HeldStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield SSE.split(b"\n\n", 1)[0] + b"\n\n"
            started.set()
            await finish.wait()
            yield SSE.split(b"\n\n", 1)[1]

    with respx.mock() as mock:
        mock_health(mock)
        posts = mock.post(f"{RELAY}/v1/chat/completions")

        async def reply(_request: httpx.Request) -> httpx.Response:
            if started.is_set():
                return completion()
            if stream:
                return httpx.Response(200, stream=HeldStream())
            started.set()
            await finish.wait()
            return completion()

        posts.mock(side_effect=reply)
        async with proxy_client(db, budget=0.000001) as (client, _, token_id):
            first = asyncio.create_task(
                client.post("/v1/chat/completions", json=payload(stream=stream))
            )
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                second = asyncio.create_task(client.post("/v1/chat/completions", json=payload()))
                done, _ = await asyncio.wait({second}, timeout=0.05)
                assert not done
            finally:
                finish.set()
                first_response = await asyncio.wait_for(first, timeout=2)
            second_response = await asyncio.wait_for(second, timeout=2)
            responses = [first_response, second_response]
            assert [response.status_code for response in responses] == [200, 200]
            assert await db.get_daily_spend_usd(token_id) == 0.0
    assert posts.call_count == 2
    if stream:
        assert responses[0].content == SSE
    async with db.conn.execute(
        "SELECT provider_name, actual_cost_usd, prompt_tokens, completion_tokens FROM request_ledger"
    ) as cursor:
        assert [tuple(row) for row in await cursor.fetchall()] == [("phantomgpu", 0.0, 9, 2)] * 2


async def test_phantomgpu_queue_times_out_and_disconnect_releases_slot(db, configure_relay) -> None:
    configure_relay()
    config = ORTFConfig()
    config.server.request_timeout_seconds = 0.05
    started = asyncio.Event()
    disconnected = asyncio.Event()
    closed = asyncio.Event()

    class HeldStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield SSE.split(b"\n\n", 1)[0] + b"\n\n"
            started.set()
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            await asyncio.sleep(0)
            closed.set()

    with respx.mock() as mock:
        mock_health(mock)
        posts = mock.post(f"{RELAY}/v1/chat/completions").mock(
            side_effect=[httpx.Response(200, stream=HeldStream()), completion()]
        )
        async with proxy_client(db, config=config) as (client, app, _):
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "method": "POST",
                "path": "/v1/chat/completions",
                "query_string": b"",
                "headers": [(b"authorization", client.headers["Authorization"].encode())],
                "client": ("127.0.0.1", 50000),
            }
            supplied_body = False

            async def receive() -> Message:
                nonlocal supplied_body
                if not supplied_body:
                    supplied_body = True
                    return {
                        "type": "http.request",
                        "body": json.dumps(payload(stream=True)).encode(),
                    }
                await disconnected.wait()
                return {"type": "http.disconnect"}

            async def send(_message: Message) -> None:
                return None

            async with asyncio.timeout(3):
                first = asyncio.create_task(app(scope, receive, send))
                try:
                    await started.wait()
                    queued = await client.post("/v1/chat/completions", json=payload())
                    assert queued.status_code == 503
                    assert queued.json()["error"]["code"] == "phantomgpu_queue_timeout"
                    assert posts.call_count == 1
                finally:
                    disconnected.set()
                    await first
                assert closed.is_set()
                following = await client.post("/v1/chat/completions", json=payload())
                assert following.status_code == 200, following.text
    assert posts.call_count == 2


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("mode", ["phantomgpu", "secure-zdr", "auto"])
async def test_phantomgpu_zdr_uses_existing_private_provider_rule(
    db, configure_relay, private, mode
) -> None:
    configure_relay(
        {
            "base_url": f"{RELAY}/v1",
            "default_model": MODEL,
            "api_key": KEY,
            "is_private_local": private,
        }
    )
    with respx.mock() as mock:
        if private:
            mock_health(mock)
            mock.post(f"{RELAY}/v1/chat/completions").mock(return_value=completion())
        async with proxy_client(db) as (client, _, _):
            response = await client.post(
                "/v1/chat/completions",
                json=payload(
                    model=f"ortf/{mode}",
                    messages=[{"role": "user", "content": "Contact private@example.org."}],
                ),
            )
    if private:
        assert response.status_code == 200, response.text
    else:
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "zdr_provider_unavailable"


@pytest.mark.parametrize("stream", [False, True])
async def test_phantomgpu_unreachable_health_returns_clear_error(
    db, configure_relay, stream
) -> None:
    configure_relay()
    with respx.mock() as mock:
        mock.get(f"{RELAY}/health").mock(side_effect=httpx.ConnectError)
        async with proxy_client(db) as (client, _, _):
            response = await client.post("/v1/chat/completions", json=payload(stream=stream))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "phantomgpu_unavailable"
    assert "phantomgpu serve" in response.json()["error"]["message"]


def mock_openrouter_metadata(mock: respx.MockRouter) -> None:
    mock.get(f"{OPENROUTER}/models").respond(
        json={"data": [{"id": MODEL, "pricing": {"prompt": "0.000001", "completion": "0.000001"}}]}
    )
    mock.get(url__startswith=f"{OPENROUTER}/models/").respond(json={"data": {"endpoints": []}})
    mock.get(f"{OPENROUTER}/key").respond(json={"data": {"limit_remaining": 10.0}})
    mock.get(f"{OPENROUTER}/credits").respond(
        json={"data": {"total_credits": 10.0, "total_usage": 0.0}}
    )


async def test_phantomgpu_non_private_route_rejects_zdr_without_openrouter_calls(
    db, configure_relay
) -> None:
    configure_relay(
        {
            "base_url": f"{RELAY}/v1",
            "default_model": MODEL,
            "api_key": KEY,
            "is_private_local": False,
            "fallback_to_openrouter": False,
        }
    )
    with respx.mock(assert_all_called=False) as mock:
        mock_openrouter_metadata(mock)
        mock.post(f"{OPENROUTER}/chat/completions").mock(return_value=completion())
        async with proxy_client(
            db, master_key="openrouter-test-key", modes=[RoutingMode.PHANTOMGPU]
        ) as (client, _, _):
            response = await client.post(
                "/v1/chat/completions",
                json=payload(
                    messages=[{"role": "user", "content": "Contact private@example.org."}]
                ),
            )

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "zdr_provider_unavailable"
    assert "phantomgpu" in response.json()["error"]["message"]
    assert len(mock.calls) == 0


@pytest.mark.parametrize(
    ("fallback", "budget", "modes", "expected"),
    [
        (False, 1.0, None, 503),
        (True, 1.0, ["phantomgpu"], 503),
        (True, 0.000001, None, 429),
        (True, 1.0, None, 200),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_phantomgpu_fallback_is_opt_in_scoped_and_budgeted(
    db, configure_relay, fallback, budget, modes, expected, stream
) -> None:
    configure_relay(
        {
            "base_url": f"{RELAY}/v1",
            "default_model": MODEL,
            "api_key": KEY,
            "fallback_to_openrouter": fallback,
        }
    )
    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{RELAY}/health").respond(503)
        mock_openrouter_metadata(mock)
        upstream = mock.post(f"{OPENROUTER}/chat/completions").mock(
            return_value=httpx.Response(200, content=SSE) if stream else completion()
        )
        allowed_modes = [RoutingMode(mode) for mode in modes] if modes else None
        async with proxy_client(
            db, master_key="openrouter-test-key", budget=budget, modes=allowed_modes
        ) as (client, app, token_id):
            response = await client.post("/v1/chat/completions", json=payload(stream=stream))
            assert response.status_code == expected, response.text
            if expected == 200:
                assert await db.get_daily_spend_usd(token_id) == 0.01
                token = await db.get_client_token(token_id)
                guard = app.state.ortf.budget_guard
                assert await guard.check_and_reserve(db, token, 0.99) == 0.99
                await guard.release(token_id, 0.99)
                async with db.conn.execute(
                    "SELECT provider_name, actual_cost_usd FROM request_ledger"
                ) as cursor:
                    assert tuple(await cursor.fetchone()) == ("openrouter", 0.01)
        assert upstream.call_count == (1 if expected == 200 else 0)


async def test_phantomgpu_is_disabled_by_default(db, configure_relay) -> None:
    with respx.mock():
        async with proxy_client(db) as (client, _, _):
            response = await client.post("/v1/chat/completions", json=payload())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "phantomgpu_disabled"


@pytest.mark.parametrize("mode", [RoutingMode.PHANTOMGPU, RoutingMode.SECURE_ZDR])
async def test_phantomgpu_fallback_to_zdr_redacts_and_rehydrates(db, configure_relay, mode) -> None:
    configure_relay(
        {
            "base_url": f"{RELAY}/v1",
            "default_model": MODEL,
            "api_key": KEY,
            "is_private_local": True,
            "fallback_to_openrouter": True,
        },
        primary="phantomgpu",
    )
    config = ORTFConfig()
    config.compression.max_history_messages = 1
    config.compression.preserve_initial_user_messages = 0

    def echo(request: httpx.Request) -> httpx.Response:
        return completion(content=json.loads(request.content)["messages"][0]["content"])

    with respx.mock(assert_all_called=False) as mock:
        mock.get(f"{RELAY}/health").respond(503)
        mock_openrouter_metadata(mock)
        upstream = mock.post(f"{OPENROUTER}/chat/completions").mock(side_effect=echo)
        async with proxy_client(
            db, master_key="openrouter-test-key", config=config
        ) as (client, _, _):
            response = await client.post(
                "/v1/chat/completions",
                json=payload(
                    model=f"ortf/{mode.value}",
                    messages=[
                        {"role": "user", "content": "Previous contact: old@example.org."},
                        {"role": "user", "content": "Contact   private@example.org."},
                    ],
                ),
            )
    assert response.status_code == 200, response.text
    assert response.headers["X-ORTF-Mode"] == "secure-zdr"
    assert upstream.call_count == 1
    request = upstream.calls.last.request
    assert b"private@example.org" not in request.content
    sent = json.loads(request.content)
    assert sent["provider"]["zdr"] is True
    assert sent["provider"]["data_collection"] == "deny"
    assert sent["messages"] == [{"role": "user", "content": "Contact [ORTF_SEC_2]."}]
    assert response.headers["X-ORTF-Tokens-Saved"] == "11"
    assert response.json()["choices"][0]["message"]["content"] == "Contact private@example.org."


@pytest.mark.parametrize(
    ("privacy", "headers"),
    [
        (PIIAction.BLOCK, {"X-ORTF-PII-Action": "redact_local"}),
        (PIIAction.AUTO_UPGRADE_ZDR, {"X-ORTF-PII-Action": "block"}),
    ],
    ids=["token-block", "header-block"],
)
async def test_phantomgpu_fallback_respects_block_policy(
    db, configure_relay, privacy, headers
) -> None:
    configure_relay(
        {
            "base_url": f"{RELAY}/v1",
            "default_model": MODEL,
            "api_key": KEY,
            "is_private_local": True,
            "fallback_to_openrouter": True,
        }
    )
    with respx.mock() as mock:
        async with proxy_client(
            db, master_key="openrouter-test-key", privacy=privacy
        ) as (client, _, _):
            response = await client.post(
                "/v1/chat/completions",
                json=payload(
                    messages=[{"role": "user", "content": "Contact private@example.org."}]
                ),
                headers=headers,
            )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "security_policy_blocked"
    assert len(mock.calls) == 0


@pytest.mark.parametrize("modes", [None, [RoutingMode.FREE_ONLY]], ids=["unscoped", "scoped"])
async def test_phantomgpu_primary_fallback_preserves_free_only(db, configure_relay, modes) -> None:
    configure_relay(
        {
            "base_url": f"{RELAY}/v1",
            "default_model": MODEL,
            "api_key": KEY,
            "fallback_to_openrouter": True,
        },
        primary="phantomgpu",
    )
    with respx.mock(assert_all_called=False) as mock:
        health = mock.get(f"{RELAY}/health").respond(503)
        mock_openrouter_metadata(mock)
        upstream = mock.post(f"{OPENROUTER}/chat/completions").mock(return_value=completion())
        async with proxy_client(
            db, master_key="openrouter-test-key", modes=modes
        ) as (client, _, _):
            response = await client.post(
                "/v1/chat/completions",
                json=payload(
                    model="ortf/free-only",
                    messages=[{"role": "user", "content": "Contact private@example.org."}],
                ),
            )

    assert health.call_count == 1
    assert response.status_code == 200, response.text
    assert response.headers["X-ORTF-Mode"] == "free-only"
    assert upstream.call_count == 1
    request = upstream.calls.last.request
    assert b"private@example.org" not in request.content
    sent = json.loads(request.content)
    assert sent["model"] == "openrouter/free"
    assert sent["messages"][0]["content"] == "Contact [ORTF_SEC_1]."


def test_simulate_phantomgpu_uses_configured_model(configure_relay) -> None:
    configure_relay()
    with respx.mock():
        result = CliRunner().invoke(cli_app, ["simulate", "Say hello.", "--mode", "phantomgpu"])
    assert result.exit_code == 0, result.output
    assert MODEL in result.output
