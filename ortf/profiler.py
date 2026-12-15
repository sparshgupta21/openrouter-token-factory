"""Prompt intent, capability, complexity tier, SLA, and session-ID profiler."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from ortf.compressor import count_messages_tokens
from ortf.models import ComplexityTier, ProfileResult, SLAProfile

_FRONTIER_SIGNAL_RE = re.compile(
    r"(?i)\b(?:"
    r"architect(?:ure)?|multi[- ]?tenant|security[- ]?audit|threat[- ]?model|"
    r"formal[- ]?proof|prove\s+that|multi[- ]?file[- ]?refactor|distributed[- ]?system|"
    r"consensus|cryptograph(?:y|ic)|zero[- ]?trust|system[- ]?design"
    r")\b"
)

_WORKHORSE_SIGNAL_RE = re.compile(
    r"(?i)\b(?:"
    r"def\s+\w+|class\s+\w+|function\s+\w+|import\s+\w+|select\s+.+\s+from|"
    r"traceback|stack\s*trace|exception|regex|regular\s+expression|"
    r"git\s+diff|debug|refactor|unit\s+test|pytest|sql|typescript|python|rust|golang"
    r")\b|```"
)

_NANO_SIGNAL_RE = re.compile(
    r"(?i)\b(?:"
    r"extract\s+json|format\s+as\s+json|json\s+only|classify|sentiment|"
    r"translat(?:e|ion)|fix\s+grammar|grammar\s+check|spellcheck|rewrite\s+briefly|"
    r"yes\s+or\s+no|one[- ]word"
    r")\b"
)


def _extract_role_text(messages: list[dict[str, Any]], target_role: str) -> str:
    parts: list[str] = []
    for msg in messages:
        if str(msg.get("role", "")).lower() != target_role:
            continue
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
        if target_role == "user" and parts:
            break
    return "\n".join(parts)


def _all_prompt_text(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
    return "\n".join(parts)


class IntentProfiler:
    """Inspects OpenAI-compatible payloads to classify tier, capabilities, SLA, and session ID."""

    def profile(self, payload: dict[str, Any]) -> ProfileResult:
        messages = list(payload.get("messages") or [])
        needs_tools = bool(payload.get("tools") or payload.get("functions"))
        response_format = payload.get("response_format") or {}
        needs_json = isinstance(response_format, dict) and response_format.get("type") in (
            "json_object",
            "json_schema",
        )

        needs_vision = False
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") in (
                        "image_url",
                        "input_image",
                    ):
                        needs_vision = True
                        break

        estimated_input_tokens = count_messages_tokens(messages)
        expected_output_tokens = int(
            payload.get("max_tokens") or payload.get("max_completion_tokens") or 1024
        )
        min_context_tokens = int(estimated_input_tokens * 1.25) + expected_output_tokens

        combined_text = _all_prompt_text(messages)
        has_reasoning_param = bool(payload.get("reasoning"))

        if (
            has_reasoning_param
            or estimated_input_tokens > 12000
            or _FRONTIER_SIGNAL_RE.search(combined_text)
        ):
            tier = ComplexityTier.FRONTIER
        elif (
            needs_tools
            or estimated_input_tokens > 2500
            or _WORKHORSE_SIGNAL_RE.search(combined_text)
        ):
            tier = ComplexityTier.WORKHORSE
        elif estimated_input_tokens < 450 and (
            _NANO_SIGNAL_RE.search(combined_text) or needs_json
        ):
            tier = ComplexityTier.NANO
        else:
            tier = ComplexityTier.LIGHT

        is_stream = bool(payload.get("stream", False))
        if needs_tools:
            sla = SLAProfile.AGENTIC
        elif estimated_input_tokens > 8000 and not is_stream:
            sla = SLAProfile.BATCH
        else:
            sla = SLAProfile.INTERACTIVE

        system_text = _extract_role_text(messages, "system")
        first_user_text = _extract_role_text(messages, "user")
        session_raw = f"{system_text}|{first_user_text[:512]}"
        session_id = hashlib.sha256(session_raw.encode("utf-8")).hexdigest()[:16]

        return ProfileResult(
            tier=tier,
            sla=sla,
            needs_tools=needs_tools,
            needs_json=needs_json,
            needs_vision=needs_vision,
            min_context_tokens=min_context_tokens,
            session_id=session_id,
            estimated_input_tokens=estimated_input_tokens,
        )
