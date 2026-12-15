"""Master API key vault (OS keyring + AES-256 Fernet fallback) & scoped client token auth."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path

import keyring
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from keyring.errors import KeyringError, NoKeyringError

from ortf.config import get_ortf_home
from ortf.db import DatabaseManager
from ortf.models import ClientTokenRecord, ORTFError, PIIAction, RoutingMode

KEYRING_SERVICE = "openrouter-token-factory"
KEYRING_USERNAME = "openrouter_api_key"
PBKDF2_ITERATIONS = 480_000


class VaultError(Exception):
    """Raised when the master API key vault cannot store or decrypt a secret."""


def _derive_fernet_key(passphrase: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    return base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))


def _vault_file_path(ortf_home: Path | None = None) -> Path:
    return (ortf_home or get_ortf_home()) / "vault.enc"


def _ensure_private_permissions(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        # Windows ACLs may ignore POSIX chmod bits; best-effort only.
        pass


def _should_use_file_vault() -> bool:
    return os.environ.get("ORTF_USE_FILE_VAULT", "").strip() == "1"


def _get_passphrase(explicit_passphrase: str | None = None) -> str:
    passphrase = (
        explicit_passphrase
        if explicit_passphrase is not None
        else os.environ.get("ORTF_MASTER_PASSPHRASE", "")
    )
    if not passphrase:
        raise VaultError(
            "ORTF_MASTER_PASSPHRASE must be set when using the encrypted file vault."
        )
    return passphrase


def store_master_api_key(
    api_key: str,
    *,
    ortf_home: Path | None = None,
    passphrase: str | None = None,
) -> str:
    """Store the master OpenRouter API key in OS keyring or AES-256 encrypted file fallback.

    Returns the backend used: `"keyring"` or `"file"`.
    """
    if not api_key or not api_key.strip():
        raise VaultError("API key must not be empty.")

    if not _should_use_file_vault():
        try:
            keyring.set_password(KEYRING_SERVICE, KEYRING_USERNAME, api_key.strip())
            return "keyring"
        except (NoKeyringError, KeyringError):
            pass

    secret = _get_passphrase(passphrase)
    vault_path = _vault_file_path(ortf_home)
    vault_path.parent.mkdir(parents=True, exist_ok=True)
    salt = secrets.token_bytes(16)
    fernet = Fernet(_derive_fernet_key(secret, salt))
    token = fernet.encrypt(api_key.strip().encode("utf-8"))
    payload = base64.urlsafe_b64encode(salt) + b"\n" + token
    vault_path.write_bytes(payload)
    _ensure_private_permissions(vault_path)
    return "file"


def load_master_api_key(
    *,
    ortf_home: Path | None = None,
    passphrase: str | None = None,
) -> str | None:
    """Load the master OpenRouter API key from env, OS keyring, or AES-256 file vault."""
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key and not _should_use_file_vault():
        return env_key

    if not _should_use_file_vault():
        try:
            stored = keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME)
            if stored:
                return stored.strip()
        except (NoKeyringError, KeyringError):
            pass

    vault_path = _vault_file_path(ortf_home)
    if not vault_path.exists():
        return env_key or None

    secret = _get_passphrase(passphrase)
    raw = vault_path.read_bytes()
    try:
        salt_b64, encrypted_token = raw.split(b"\n", 1)
        salt = base64.urlsafe_b64decode(salt_b64)
        fernet = Fernet(_derive_fernet_key(secret, salt))
        return fernet.decrypt(encrypted_token).decode("utf-8").strip()
    except (ValueError, InvalidToken) as exc:
        raise VaultError("Failed to decrypt ~/.ortf/vault.enc (invalid passphrase or corrupt file).") from exc


def _hash_token(salt: str, raw_token: str) -> str:
    return hashlib.sha256((salt + raw_token).encode("utf-8")).hexdigest()


async def create_client_token(
    db: DatabaseManager,
    name: str,
    *,
    allowed_modes: list[RoutingMode] | None = None,
    daily_budget_usd: float = 5.0,
    privacy_level: PIIAction = PIIAction.AUTO_UPGRADE_ZDR,
) -> tuple[str, ClientTokenRecord]:
    """Create a scoped `ortf_local_<32-hex>` client token and persist its salted SHA-256 hash."""
    modes = allowed_modes or list(RoutingMode)
    raw_token = f"ortf_local_{secrets.token_hex(16)}"
    salt = secrets.token_hex(16)
    token_hash = _hash_token(salt, raw_token)
    token_id = f"tok_{secrets.token_hex(8)}"

    record = await db.insert_client_token(
        token_id=token_id,
        name=name,
        token_hash=token_hash,
        salt=salt,
        allowed_modes=modes,
        daily_budget_usd=daily_budget_usd,
        privacy_level=privacy_level,
    )
    return raw_token, record


async def authenticate_bearer_header(
    db: DatabaseManager,
    auth_header: str | None,
) -> ClientTokenRecord:
    """Validate `Authorization: Bearer ortf_local_...` using constant-time `hmac.compare_digest`."""
    if not auth_header:
        raise ORTFError(
            status_code=401,
            message="Missing Authorization header. Provide `Bearer ortf_local_...`.",
            error_type="authentication_error",
            code="missing_api_key",
        )

    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise ORTFError(
            status_code=401,
            message="Invalid Authorization header format. Expected `Bearer ortf_local_...`.",
            error_type="authentication_error",
            code="invalid_auth_header",
        )

    raw_token = parts[1].strip()
    if not raw_token.startswith("ortf_local_"):
        raise ORTFError(
            status_code=401,
            message="Invalid client token format.",
            error_type="authentication_error",
            code="invalid_api_key",
        )

    candidates = await db.get_token_auth_candidates()
    matched_record: ClientTokenRecord | None = None
    for stored_hash, salt, record in candidates:
        computed = _hash_token(salt, raw_token)
        if hmac.compare_digest(computed, stored_hash):
            matched_record = record

    if matched_record is None:
        raise ORTFError(
            status_code=401,
            message="Invalid client API key.",
            error_type="authentication_error",
            code="invalid_api_key",
        )

    if matched_record.revoked:
        raise ORTFError(
            status_code=401,
            message="Client token has been revoked.",
            error_type="authentication_error",
            code="token_revoked",
        )

    return matched_record


async def check_daily_budget(
    db: DatabaseManager,
    token_record: ClientTokenRecord,
) -> float:
    """Verify the client token has not reached its daily USD spend ceiling."""
    spent = await db.get_daily_spend_usd(token_record.token_id)
    if spent >= token_record.daily_budget_usd:
        raise ORTFError(
            status_code=429,
            message=(
                f"Daily budget exceeded for token '{token_record.name}': "
                f"${spent:.4f} / ${token_record.daily_budget_usd:.2f}."
            ),
            error_type="rate_limit_error",
            code="budget_exceeded",
        )
    return spent
