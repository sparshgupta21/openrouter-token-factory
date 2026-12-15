"""Three-layer Security, PII Detection, Local Redaction & Injection Scanner."""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass
from typing import Any

from ortf.config import SecurityConfig
from ortf.models import PIIAction, SecurityReport

# Compiled Layer 1 Secret & PII patterns (ordered from most specific to generic)
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("openrouter_api_key", re.compile(r"\bsk-or-v1-[a-zA-Z0-9]{12,}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{36,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9a-zA-Z-]{10,}\b")),
    ("openai_api_key", re.compile(r"\bsk-(?:proj-)?[a-zA-Z0-9_-]{20,}\b")),
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
        ),
    ),
    (
        "jwt_token",
        re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.eyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b"),
    ),
    (
        "env_secret_assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|secret|api_key|access_token|private_key)\s*[:=]\s*['\"]?([^\s'\"]{8,})['\"]?"
        ),
    ),
]

_PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("email_address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("indian_pan", re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")),
    ("aadhaar", re.compile(r"(?<!\d)[2-9][0-9]{3}\s?[0-9]{4}\s?[0-9]{4}(?!\s?\d)")),
    (
        "phone_number",
        re.compile(
            r"(?<![A-Za-z0-9_.-])(?<![0-9]\s)(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?|\d{3,5}[\s.-])\d{3,5}[\s.-]?\d{3,5}(?![A-Za-z0-9_])(?!\s?\d)"
        ),
    ),
]

_CREDIT_CARD_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_HIGH_ENTROPY_CONTEXT_RE = re.compile(
    r"(?i)\b(?:key|secret|token|password|passwd|credential|auth)\b"
)
_ENTROPY_TOKEN_RE = re.compile(r"[A-Za-z0-9_/+=-]{20,}")

# Layer 3 Indirect Prompt Injection & Markdown Exfiltration Patterns
_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "instruction_override",
        re.compile(
            r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above)\s+instructions\b"
        ),
    ),
    (
        "system_prompt_exfiltration",
        re.compile(
            r"(?i)\b(?:reveal|print|output|dump|show)\s+(?:your\s+)?(?:system\s+prompt|hidden\s+instructions)\b"
        ),
    ),
    (
        "exfiltration_intent",
        re.compile(r"(?i)\bexfiltrate\b"),
    ),
]

_MARKDOWN_BEACON_RE = re.compile(r"!\[[^\]]*\]\(https?://[^)\s]+\?[^)]+\)")


@dataclass(frozen=True)
class _SpanMatch:
    start: int
    end: int
    category: str
    value: str


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    length = len(text)
    counts: dict[str, int] = {}
    for ch in text:
        counts[ch] = counts.get(ch, 0) + 1
    entropy = 0.0
    for count in counts.values():
        p = count / length
        entropy -= p * math.log2(p)
    return entropy


def passes_luhn(digits: str) -> bool:
    """Verify a string of digits passes the Luhn checksum."""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _scan_text_spans(text: str) -> list[_SpanMatch]:
    """Identify sensitive secret/PII spans in `text` without mutating or logging raw values."""
    matches: list[_SpanMatch] = []

    for category, pattern in _SECRET_PATTERNS:
        for m in pattern.finditer(text):
            if category == "env_secret_assignment" and m.lastindex:
                start, end = m.span(1)
                val = m.group(1)
            else:
                start, end = m.span()
                val = m.group(0)
            matches.append(_SpanMatch(start=start, end=end, category=category, value=val))

    for category, pattern in _PII_PATTERNS:
        for m in pattern.finditer(text):
            val = m.group(0)
            if category == "phone_number":
                digit_count = sum(ch.isdigit() for ch in val)
                if digit_count < 10 or digit_count > 15:
                    continue
            matches.append(_SpanMatch(start=m.start(), end=m.end(), category=category, value=val))

    # Luhn-validated credit cards
    for m in _CREDIT_CARD_CANDIDATE_RE.finditer(text):
        raw_val = m.group(0).strip()
        digits = re.sub(r"[^0-9]", "", raw_val)
        if passes_luhn(digits):
            matches.append(
                _SpanMatch(start=m.start(), end=m.end(), category="credit_card", value=raw_val)
            )

    # High-entropy tokens near secret keywords
    for ctx_match in _HIGH_ENTROPY_CONTEXT_RE.finditer(text):
        window_start = ctx_match.end()
        window_end = min(len(text), window_start + 120)
        window = text[window_start:window_end]
        for tok_match in _ENTROPY_TOKEN_RE.finditer(window):
            token_val = tok_match.group(0)
            if _shannon_entropy(token_val) > 4.2:
                abs_start = window_start + tok_match.start()
                abs_end = window_start + tok_match.end()
                matches.append(
                    _SpanMatch(
                        start=abs_start,
                        end=abs_end,
                        category="high_entropy_secret",
                        value=token_val,
                    )
                )

    # Sort by start, then longest span first, and deduplicate overlapping spans
    matches.sort(key=lambda s: (s.start, -(s.end - s.start)))
    deduped: list[_SpanMatch] = []
    last_end = -1
    for item in matches:
        if item.start >= last_end:
            deduped.append(item)
            last_end = item.end
    return deduped


def _scan_injections_and_beacons(
    text: str,
    *,
    scan_injections: bool,
    scan_beacons: bool,
) -> tuple[str, list[str]]:
    reasons: list[str] = []
    cleaned = text

    if scan_injections:
        for reason, pattern in _INJECTION_PATTERNS:
            if pattern.search(cleaned):
                reasons.append(reason)

    if scan_beacons and _MARKDOWN_BEACON_RE.search(cleaned):
        reasons.append("markdown_exfiltration_beacon")
        cleaned = _MARKDOWN_BEACON_RE.sub("[ORTF_STRIPPED_BEACON]", cleaned)

    return cleaned, reasons


_PRIVACY_STRICTNESS: dict[PIIAction, int] = {
    PIIAction.AUTO_UPGRADE_ZDR: 1,
    PIIAction.REDACT_LOCAL: 2,
    PIIAction.BLOCK: 3,
}


class SecurityEngine:
    """Three-layer security, PII redaction, ZDR upgrade, and injection scanner."""

    def __init__(self, config: SecurityConfig) -> None:
        self.config = config

    def resolve_action(
        self,
        *,
        header_action: str | None = None,
        token_privacy: PIIAction | None = None,
    ) -> PIIAction:
        """Resolve effective PII action monotonically (headers can tighten, never downgrade)."""
        baseline = token_privacy if token_privacy is not None else self.config.default_pii_action
        # Token privacy cannot weaken global default if global default is stricter
        if _PRIVACY_STRICTNESS[self.config.default_pii_action] > _PRIVACY_STRICTNESS[baseline]:
            baseline = self.config.default_pii_action

        if header_action:
            try:
                requested = PIIAction(header_action.strip().lower())
                if _PRIVACY_STRICTNESS[requested] >= _PRIVACY_STRICTNESS[baseline]:
                    return requested
            except ValueError:
                pass
        return baseline

    def scan_and_enforce(
        self,
        messages: list[dict[str, Any]],
        *,
        header_action: str | None = None,
        token_privacy: PIIAction | None = None,
        force_redact: bool = False,
    ) -> SecurityReport:
        """Scan user/tool messages, enforce PII policy, and sanitize injection beacons."""
        effective_action = self.resolve_action(
            header_action=header_action, token_privacy=token_privacy
        )
        if force_redact and (
            _PRIVACY_STRICTNESS[effective_action] < _PRIVACY_STRICTNESS[PIIAction.REDACT_LOCAL]
        ):
            effective_action = PIIAction.REDACT_LOCAL

        sanitized_messages = copy.deepcopy(messages)
        findings_set: list[str] = []
        injection_reasons: list[str] = []
        redaction_map: dict[str, str] = {}
        value_to_placeholder: dict[str, str] = {}
        next_idx = 1

        def process_text(raw_text: str, *, scan_pii: bool, scan_inj: bool) -> str:
            nonlocal next_idx
            working = raw_text

            if scan_inj:
                working, inj = _scan_injections_and_beacons(
                    working,
                    scan_injections=self.config.scan_prompt_injections,
                    scan_beacons=self.config.scan_markdown_exfiltration_beacons,
                )
                for reason in inj:
                    if reason not in injection_reasons:
                        injection_reasons.append(reason)

            if not scan_pii:
                return working

            spans = _scan_text_spans(working)
            if not spans:
                return working

            for span in spans:
                if span.category not in findings_set:
                    findings_set.append(span.category)

            if effective_action != PIIAction.REDACT_LOCAL:
                return working

            parts: list[str] = []
            cursor = 0
            for span in spans:
                parts.append(working[cursor : span.start])
                placeholder = value_to_placeholder.get(span.value)
                if placeholder is None:
                    placeholder = f"[ORTF_SEC_{next_idx}]"
                    next_idx += 1
                    value_to_placeholder[span.value] = placeholder
                    redaction_map[placeholder] = span.value
                parts.append(placeholder)
                cursor = span.end
            parts.append(working[cursor:])
            return "".join(parts)

        for msg in sanitized_messages:
            role = str(msg.get("role", "")).lower()
            is_untrusted = role in ("user", "tool", "function")

            # Layer 1 (Secrets/PII) applies to ALL outbound roles (including system/assistant),
            # while Layer 3 (prompt-injection) applies only to untrusted user/tool payloads.
            content = msg.get("content")
            if isinstance(content, str):
                msg["content"] = process_text(content, scan_pii=True, scan_inj=is_untrusted)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(
                        part.get("text"), str
                    ):
                        part["text"] = process_text(part["text"], scan_pii=True, scan_inj=is_untrusted)

            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    fn = tc.get("function") if isinstance(tc, dict) else None
                    if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                        fn["arguments"] = process_text(
                            fn["arguments"], scan_pii=True, scan_inj=is_untrusted
                        )

            func_call = msg.get("function_call")
            if isinstance(func_call, dict) and isinstance(func_call.get("arguments"), str):
                func_call["arguments"] = process_text(
                    func_call["arguments"], scan_pii=True, scan_inj=is_untrusted
                )

        has_sensitive = len(findings_set) > 0
        blocked = False
        block_reason: str | None = None
        requires_zdr = False

        if has_sensitive:
            if effective_action == PIIAction.BLOCK:
                blocked = True
                block_reason = (
                    "Request blocked by ORTF security policy due to sensitive findings: "
                    + ", ".join(findings_set)
                )
            elif effective_action == PIIAction.AUTO_UPGRADE_ZDR:
                requires_zdr = True

        return SecurityReport(
            has_sensitive_data=has_sensitive,
            findings=findings_set,
            has_injection_warning=len(injection_reasons) > 0,
            injection_reasons=injection_reasons,
            sanitized_messages=sanitized_messages,
            redaction_map=redaction_map,
            requires_zdr=requires_zdr,
            blocked=blocked,
            block_reason=block_reason,
        )


def rehydrate_text(text: str, redaction_map: dict[str, str]) -> str:
    """Restore `[ORTF_SEC_<N>]` placeholders back to original values in model responses."""
    if not text or not redaction_map:
        return text
    restored = text
    for placeholder, original in redaction_map.items():
        restored = restored.replace(placeholder, original)
    return restored
