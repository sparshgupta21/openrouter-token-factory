"""Shared Pydantic v2 data models and OpenAI-compatible error envelopes."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class RoutingMode(str, Enum):
    """Supported routing modes for ORTF."""

    AUTO = "auto"
    FREE_ONLY = "free-only"
    PAID = "paid"
    SECURE_ZDR = "secure-zdr"
    FAST = "fast"
    PHANTOMGPU = "phantomgpu"


class ComplexityTier(str, Enum):
    """Prompt complexity classification tiers."""

    NANO = "nano"
    LIGHT = "light"
    WORKHORSE = "workhorse"
    FRONTIER = "frontier"


class FreeSubTier(str, Enum):
    """Dynamic partitioning tiers for `:free` models."""

    FREE_LIGHT = "free-light"
    FREE_WORKHORSE = "free-workhorse"
    FREE_HEAVY = "free-heavy"


class SLAProfile(str, Enum):
    """Latency/throughput SLA profiles."""

    INTERACTIVE = "interactive"
    AGENTIC = "agentic"
    BATCH = "batch"


class PIIAction(str, Enum):
    """Policy action when sensitive data or PII is detected."""

    AUTO_UPGRADE_ZDR = "auto_upgrade_zdr"
    REDACT_LOCAL = "redact_local"
    BLOCK = "block"


class ClientTokenRecord(BaseModel):
    """Database representation of a scoped local client token."""

    token_id: str
    name: str
    allowed_modes: list[RoutingMode] = Field(
        default_factory=lambda: list(RoutingMode)
    )
    daily_budget_usd: float = 5.0
    privacy_level: PIIAction = PIIAction.AUTO_UPGRADE_ZDR
    revoked: bool = False
    created_at: str | None = None


class ModelInfo(BaseModel):
    """Normalized model metadata discovered from OpenRouter `/models`."""

    id: str
    name: str
    context_length: int = 8192
    prompt_price: float = 0.0
    completion_price: float = 0.0
    has_known_prices: bool = True
    supported_parameters: list[str] = Field(default_factory=list)
    is_free: bool = False
    free_subtier: FreeSubTier | None = None
    estimated_params_b: float | None = None


class EndpointHealth(BaseModel):
    """Per-provider endpoint health telemetry from OpenRouter `/endpoints`."""

    provider_name: str
    uptime_last_30m: float = 100.0
    latency_p90: float | None = None
    throughput_p50: float | None = None
    status: int = 0


class KeyQuotaState(BaseModel):
    """OpenRouter account balance and `:free` daily quota snapshot."""

    credit_remaining: float | None = None
    free_daily_remaining: int = 50
    free_daily_limit: int = 50
    is_free_tier_account: bool = True
    last_synced: float = 0.0


class ProfileResult(BaseModel):
    """Prompt intent, capability requirements, and SLA classification."""

    tier: ComplexityTier
    sla: SLAProfile
    needs_tools: bool = False
    needs_json: bool = False
    needs_vision: bool = False
    min_context_tokens: int = 0
    session_id: str = ""
    estimated_input_tokens: int = 0


class SecurityReport(BaseModel):
    """Outcome of the three-layer security, PII, and injection scanner."""

    has_sensitive_data: bool = False
    findings: list[str] = Field(default_factory=list)
    has_injection_warning: bool = False
    injection_reasons: list[str] = Field(default_factory=list)
    sanitized_messages: list[dict[str, Any]] = Field(default_factory=list)
    redaction_map: dict[str, str] = Field(default_factory=dict)
    requires_zdr: bool = False
    blocked: bool = False
    block_reason: str | None = None


class RouteDecision(BaseModel):
    """Final routing decision passed to a ProviderAdapter."""

    provider_name: str
    mode: RoutingMode
    tier: ComplexityTier
    primary_model: str
    fallback_models: list[str] = Field(default_factory=list)
    provider_preferences: dict[str, Any] = Field(default_factory=dict)
    max_tokens: int = 1500
    zdr_enforced: bool = False
    estimated_cost_usd: float = 0.0


class ORTFError(Exception):
    """Domain error convertible into an OpenAI-compatible JSON error envelope."""

    def __init__(
        self,
        status_code: int,
        message: str,
        error_type: str = "ortf_error",
        code: str = "internal_error",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.error_type = error_type
        self.code = code

    def to_openai_error(self) -> dict[str, Any]:
        """Serialize the error using OpenAI's standard error envelope."""
        return {
            "error": {
                "message": self.message,
                "type": self.error_type,
                "code": self.code,
            }
        }
