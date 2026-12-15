"""Configuration loader merging YAML defaults, user overrides, and environment settings."""

from __future__ import annotations

import importlib.resources
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, SecretStr, TypeAdapter, ValidationError

from ortf.models import PIIAction, RoutingMode


def get_ortf_home() -> Path:
    """Return the ORTF runtime directory (default `~/.ortf`, overridable via `ORTF_HOME`)."""
    env_home = os.environ.get("ORTF_HOME")
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".ortf"


def _repo_config_dir() -> Path:
    """Locate the bundled `config/` directory relative to the package."""
    return Path(__file__).resolve().parent.parent / "config"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge `override` into `base` without mutating either input."""
    result = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = val
    return result


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8787
    request_timeout_seconds: float = 90.0
    stream_first_token_timeout_seconds: float = 12.0


class RoutingConfig(BaseModel):
    default_mode: RoutingMode = RoutingMode.AUTO
    credit_cliff_usd: float = 1.00
    free_quota_reserve_buffer: int = 3
    free_rpm_limit: int = 18
    prefer_free_for_code_in_auto: bool = False
    flagship_baseline_prompt_per_1m: float = 3.00
    flagship_baseline_completion_per_1m: float = 15.00
    default_max_tokens_by_tier: dict[str, int] = Field(
        default_factory=lambda: {
            "nano": 800,
            "light": 1500,
            "workhorse": 4096,
            "frontier": 8192,
        }
    )


class SLAProfileConfig(BaseModel):
    preferred_max_latency_p90: float | None = None
    preferred_min_throughput_p50: float | None = None


class HealthConfig(BaseModel):
    catalog_sync_interval_seconds: int = 600
    key_sync_interval_seconds: int = 60
    endpoint_cache_ttl_seconds: int = 180
    min_uptime_last_30m: float = 98.0
    circuit_breaker_failure_threshold: int = 3
    circuit_breaker_window_seconds: int = 300
    circuit_breaker_quarantine_seconds: int = 600
    session_stickiness_ttl_seconds: int = 600
    sla_profiles: dict[str, SLAProfileConfig] = Field(default_factory=dict)


class SecurityConfig(BaseModel):
    default_pii_action: PIIAction = PIIAction.AUTO_UPGRADE_ZDR
    scan_prompt_injections: bool = True
    scan_markdown_exfiltration_beacons: bool = True
    max_single_request_usd: float = 0.50
    allowed_client_hosts: list[str] = Field(
        default_factory=lambda: ["127.0.0.1", "::1", "localhost"]
    )


class CompressionConfig(BaseModel):
    enabled: bool = True
    collapse_whitespace: bool = True
    deduplicate_system_prompts: bool = True
    max_history_messages: int = 24
    preserve_initial_user_messages: int = 2


class CacheConfig(BaseModel):
    enabled: bool = True
    ttl_seconds: int = 3600
    max_temperature_for_cache: float = 0.2
    jaccard_similarity_threshold: float = 0.94
    max_entries: int = 5000


class ORTFConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    health: HealthConfig = Field(default_factory=HealthConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    compression: CompressionConfig = Field(default_factory=CompressionConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)


class ProviderEntryConfig(BaseModel):
    type: str = "openai_compat"
    enabled: bool = False
    base_url: str
    referer: str | None = None
    app_title: str | None = None
    api_key_env: str = ""
    api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)
    default_model: str | None = None
    tier_mapping: dict[str, str] = Field(default_factory=dict)
    is_private_local: bool = False
    fallback_to_openrouter: bool = False


class ProvidersConfig(BaseModel):
    primary_provider: str = "openrouter"
    providers: dict[str, ProviderEntryConfig] = Field(default_factory=dict)


_ENDPOINT_TIMESTAMP = TypeAdapter(datetime)


def _endpoint_start(endpoint: dict[str, Any]) -> float:
    try:
        started = _ENDPOINT_TIMESTAMP.validate_python(endpoint.get("started_at"))
    except ValidationError:
        return float("-inf")
    return (started if started.tzinfo else started.replace(tzinfo=UTC)).timestamp()


def _read_phantomgpu_endpoint() -> dict[str, str]:
    override = os.environ.get("PHANTOMGPU_HOME")
    home = Path(override).expanduser() if override else Path.home() / ".config" / "phantomgpu"
    try:
        data = json.loads((home / "endpoints.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}

    if isinstance(data, dict) and isinstance(data.get("base_url"), str):
        endpoint = data
    else:
        if isinstance(data, dict):
            data = data.get("endpoints", data)
        if not isinstance(data, dict | list):
            return {}
        entries = data.values() if isinstance(data, dict) else data
        endpoint = max(
            (entry for entry in entries if isinstance(entry, dict) and "base_url" in entry),
            key=_endpoint_start,
            default={},
        )
    return {name: value.strip() for name, value in endpoint.items() if isinstance(value, str)}


def resolve_phantomgpu_config(config: ProvidersConfig) -> ProvidersConfig:
    """Resolve relay settings for runtime without persisting discovered credentials."""
    entry = config.providers.get("phantomgpu")
    if entry is None or not entry.enabled:
        return config

    base_url = entry.base_url.strip() or os.environ.get("PHANTOMGPU_BASE_URL", "").strip()
    model = (entry.default_model or "").strip() or os.environ.get("PHANTOMGPU_MODEL", "").strip()
    key = entry.api_key.get_secret_value().strip() if entry.api_key is not None else ""
    key = (
        key
        or os.environ.get(entry.api_key_env, "").strip()
        or os.environ.get("PHANTOMGPU_API_KEY", "").strip()
    )
    if not (base_url and model and key):
        endpoint = _read_phantomgpu_endpoint()
        base_url = base_url or endpoint.get("base_url", "")
        model = model or endpoint.get("model", "")
        key = key or endpoint.get("api_key") or endpoint.get("key", "")

    resolved = entry.model_copy(
        update={
            "base_url": base_url,
            "default_model": model or None,
            "api_key": SecretStr(key) if key else None,
        }
    )
    return config.model_copy(update={"providers": {**config.providers, "phantomgpu": resolved}})


def _read_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def _read_bundled_yaml_dict(filename: str) -> dict[str, Any]:
    """Read a bundled YAML file from `ortf.defaults`, falling back to `config/` in source checkouts."""
    try:
        resource = importlib.resources.files("ortf.defaults").joinpath(filename)
        if resource.is_file():
            raw = yaml.safe_load(resource.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except (ModuleNotFoundError, FileNotFoundError, OSError):
        pass
    return _read_yaml_dict(_repo_config_dir() / filename)


def load_config(config_path: Path | None = None) -> ORTFConfig:
    """Load configuration from `~/.ortf/config.yaml` merged over bundled defaults."""
    data = _read_bundled_yaml_dict("default_config.yaml")

    user_path = config_path
    if user_path is None:
        env_path = os.environ.get("ORTF_CONFIG_PATH")
        user_path = Path(env_path).expanduser() if env_path else get_ortf_home() / "config.yaml"

    if user_path.exists():
        data = _deep_merge(data, _read_yaml_dict(user_path))

    # Apply lightweight environment overrides
    if os.environ.get("ORTF_HOST"):
        data.setdefault("server", {})["host"] = os.environ["ORTF_HOST"]
    if os.environ.get("ORTF_PORT"):
        data.setdefault("server", {})["port"] = int(os.environ["ORTF_PORT"])
    if os.environ.get("ORTF_DEFAULT_MODE"):
        data.setdefault("routing", {})["default_mode"] = os.environ["ORTF_DEFAULT_MODE"]
    if os.environ.get("ORTF_ALLOWED_CLIENT_HOSTS"):
        hosts = [
            h.strip()
            for h in os.environ["ORTF_ALLOWED_CLIENT_HOSTS"].split(",")
            if h.strip()
        ]
        data.setdefault("security", {})["allowed_client_hosts"] = hosts

    return ORTFConfig.model_validate(data)


def save_user_config(config: ORTFConfig, config_path: Path | None = None) -> Path:
    """Persist `ORTFConfig` as YAML into `~/.ortf/config.yaml` (or specified path)."""
    target = config_path or (get_ortf_home() / "config.yaml")
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = yaml.safe_dump(
        config.model_dump(mode="json"),
        sort_keys=False,
        default_flow_style=False,
    )
    target.write_text(serialized, encoding="utf-8")
    return target


def load_providers_config(providers_path: Path | None = None) -> ProvidersConfig:
    """Load provider configuration from `~/.ortf/providers.yaml` over bundled defaults."""
    data = _read_bundled_yaml_dict("providers.yaml")

    user_path = providers_path or (get_ortf_home() / "providers.yaml")
    if user_path.exists():
        data = _deep_merge(data, _read_yaml_dict(user_path))

    return ProvidersConfig.model_validate(data)


def ensure_user_providers_file(providers_path: Path | None = None) -> Path:
    """Ensure `~/.ortf/providers.yaml` exists by copying bundled defaults if missing."""
    target = providers_path or (get_ortf_home() / "providers.yaml")
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        defaults = load_providers_config(target)
        target.write_text(
            yaml.safe_dump(
                defaults.model_dump(mode="json"),
                sort_keys=False,
                default_flow_style=False,
            ),
            encoding="utf-8",
        )
    return target
