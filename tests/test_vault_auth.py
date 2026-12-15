"""Phase 1 tests: OS keyring mock, AES-256 file vault fallback, token hashing, 401 & budget cutoff."""

from __future__ import annotations

import json
from pathlib import Path

import keyring
import pytest
from keyring.errors import NoKeyringError

from ortf import vault
from ortf.db import DatabaseManager
from ortf.models import ORTFError, PIIAction, RoutingMode
from ortf.vault import (
    VaultError,
    authenticate_bearer_header,
    check_daily_budget,
    create_client_token,
    load_master_api_key,
    store_master_api_key,
)


def test_keyring_master_key_roundtrip(
    ortf_home: Path,
    mock_keyring: dict[tuple[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ORTF_USE_FILE_VAULT", raising=False)

    backend = store_master_api_key("sk-or-v1-test-keyring-secret", ortf_home=ortf_home)
    assert backend == "keyring"
    assert load_master_api_key(ortf_home=ortf_home) == "sk-or-v1-test-keyring-secret"


def test_aes_file_vault_fallback_when_no_keyring(
    ortf_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("ORTF_MASTER_PASSPHRASE", "super-secret-passphrase")

    def raise_no_keyring(*args, **kwargs):
        raise NoKeyringError("No keyring backend available")

    monkeypatch.setattr(keyring, "set_password", raise_no_keyring)
    monkeypatch.setattr(keyring, "get_password", raise_no_keyring)

    backend = store_master_api_key("sk-or-v1-aes-fallback-secret", ortf_home=ortf_home)
    assert backend == "file"

    vault_file = ortf_home / "vault.enc"
    assert vault_file.exists()
    raw_bytes = vault_file.read_bytes()
    assert b"sk-or-v1-aes-fallback-secret" not in raw_bytes

    import json as _json

    envelope = _json.loads(raw_bytes.decode("utf-8"))
    assert envelope["version"] == 2
    assert envelope["cipher"] == "aes-256-gcm"

    assert load_master_api_key(ortf_home=ortf_home) == "sk-or-v1-aes-fallback-secret"

    monkeypatch.setenv("ORTF_MASTER_PASSPHRASE", "wrong-passphrase")
    with pytest.raises(VaultError):
        load_master_api_key(ortf_home=ortf_home)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("cipher", "unknown", "Unsupported vault cipher"),
        ("kdf", "unknown", "Unsupported vault KDF"),
        ("iterations", 99_999, "Invalid vault iteration count"),
        ("iterations", 10_000_001, "Invalid vault iteration count"),
        ("iterations", 480_000.5, "Invalid vault iteration count"),
    ],
)
def test_v2_vault_validates_metadata_before_key_derivation(
    ortf_home: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object, message: str
) -> None:
    monkeypatch.setenv("ORTF_USE_FILE_VAULT", "1")
    envelope = {
        "version": 2,
        "cipher": "aes-256-gcm",
        "kdf": "pbkdf2-sha256",
        "iterations": 480_000,
        "salt": "",
        "nonce": "",
        "ciphertext": "",
        field: value,
    }
    (ortf_home / "vault.enc").write_text(json.dumps(envelope), encoding="utf-8")

    def unexpected_derivation(*args: object) -> bytes:
        pytest.fail("Invalid vault metadata reached key derivation")

    monkeypatch.setattr(vault, "_derive_raw_key", unexpected_derivation)
    with pytest.raises(VaultError, match=message):
        load_master_api_key(ortf_home=ortf_home, passphrase="test-passphrase")


@pytest.mark.asyncio
async def test_client_token_hashing_and_401_enforcement(db: DatabaseManager) -> None:
    raw_token, record = await create_client_token(
        db,
        name="vscode-copilot",
        allowed_modes=[RoutingMode.AUTO, RoutingMode.FREE_ONLY],
        daily_budget_usd=2.50,
        privacy_level=PIIAction.AUTO_UPGRADE_ZDR,
    )
    assert raw_token.startswith("ortf_local_")
    assert len(raw_token) == len("ortf_local_") + 32
    assert record.name == "vscode-copilot"

    # Confirm plaintext token is never stored in SQLite
    async with db.conn.execute(
        "SELECT token_hash, salt FROM client_tokens WHERE token_id = ?",
        (record.token_id,),
    ) as cur:
        row = await cur.fetchone()
        assert row is not None
        assert raw_token not in str(row["token_hash"])
        assert len(str(row["token_hash"])) == 64

    # Valid auth succeeds
    authed = await authenticate_bearer_header(db, f"Bearer {raw_token}")
    assert authed.token_id == record.token_id

    # Missing / invalid headers return 401
    for bad_header in (None, "", "Basic abc", "Bearer invalid_prefix", "Bearer ortf_local_deadbeef"):
        with pytest.raises(ORTFError) as exc_info:
            await authenticate_bearer_header(db, bad_header)
        assert exc_info.value.status_code == 401
        envelope = exc_info.value.to_openai_error()
        assert "error" in envelope
        assert envelope["error"]["type"] == "authentication_error"

    # Revoked token returns 401
    assert await db.revoke_client_token(record.token_id) is True
    with pytest.raises(ORTFError) as revoked_exc:
        await authenticate_bearer_header(db, f"Bearer {raw_token}")
    assert revoked_exc.value.status_code == 401
    assert revoked_exc.value.code == "token_revoked"


@pytest.mark.asyncio
async def test_daily_budget_cutoff(db: DatabaseManager) -> None:
    _, record = await create_client_token(db, name="budget-test", daily_budget_usd=1.00)

    spent = await check_daily_budget(db, record)
    assert spent == 0.0

    await db.record_ledger_entry(
        token_id=record.token_id,
        mode="paid",
        tier="workhorse",
        selected_model="openai/gpt-4o-mini:floor",
        provider_name="openrouter",
        cache_hit=False,
        pii_triggered=False,
        prompt_tokens=1000,
        completion_tokens=500,
        tokens_saved_compression=100,
        actual_cost_usd=0.60,
        baseline_flagship_cost_usd=1.50,
        latency_ms=420,
        status_code=200,
    )
    assert await check_daily_budget(db, record) == pytest.approx(0.60)

    await db.record_ledger_entry(
        token_id=record.token_id,
        mode="paid",
        tier="workhorse",
        selected_model="openai/gpt-4o-mini:floor",
        provider_name="openrouter",
        cache_hit=False,
        pii_triggered=False,
        prompt_tokens=1000,
        completion_tokens=500,
        tokens_saved_compression=0,
        actual_cost_usd=0.45,
        baseline_flagship_cost_usd=1.50,
        latency_ms=410,
        status_code=200,
    )

    with pytest.raises(ORTFError) as budget_exc:
        await check_daily_budget(db, record)
    assert budget_exc.value.status_code == 429
    assert budget_exc.value.code == "budget_exceeded"


@pytest.mark.asyncio
async def test_budget_guard_prevents_parallel_overspend(db: DatabaseManager) -> None:
    import asyncio

    from ortf.vault import BudgetGuard

    _, record = await create_client_token(
        db,
        name="concurrent-budget",
        daily_budget_usd=1.00,
    )
    guard = BudgetGuard()

    async def try_reserve() -> str:
        try:
            reserved = await guard.check_and_reserve(db, record, estimated_cost_usd=0.60)
            await asyncio.sleep(0.02)
            await guard.release(record.token_id, reserved)
            return "ok"
        except ORTFError as exc:
            return exc.code

    # Two concurrent $0.60 requests against a $1.00 daily cap: at most one may pass while in-flight
    results = await asyncio.gather(try_reserve(), try_reserve())
    assert sorted(results) == ["budget_exceeded", "ok"]
