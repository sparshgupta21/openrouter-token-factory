"""Phase 3 tests: IntentProfiler tier classification, capability detection, and SLA profiles."""

from __future__ import annotations

from ortf.models import ComplexityTier, SLAProfile
from ortf.profiler import IntentProfiler


def test_profiler_tiers_and_capabilities() -> None:
    profiler = IntentProfiler()

    # Nano: short JSON/classification prompt without code/tools
    nano = profiler.profile(
        {
            "messages": [{"role": "user", "content": "Classify sentiment as positive or negative: Great job!"}],
            "response_format": {"type": "json_object"},
        }
    )
    assert nano.tier == ComplexityTier.NANO
    assert nano.needs_json is True
    assert nano.needs_tools is False
    assert nano.sla == SLAProfile.INTERACTIVE

    # Workhorse: tools or code signals
    workhorse = profiler.profile(
        {
            "messages": [{"role": "user", "content": "Debug this Python traceback in `def parse_csv():`"}],
            "tools": [{"type": "function", "function": {"name": "read_file"}}],
        }
    )
    assert workhorse.tier == ComplexityTier.WORKHORSE
    assert workhorse.needs_tools is True
    assert workhorse.sla == SLAProfile.AGENTIC

    # Frontier: architecture / security audit / reasoning param
    frontier = profiler.profile(
        {
            "messages": [
                {"role": "user", "content": "Architect a multi-tenant RBAC service with threat model."}
            ]
        }
    )
    assert frontier.tier == ComplexityTier.FRONTIER

    # Vision + Light
    vision = profiler.profile(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Summarize what is in this diagram."},
                        {"type": "image_url", "image_url": {"url": "https://example.com/img.png"}},
                    ],
                }
            ]
        }
    )
    assert vision.needs_vision is True
    assert vision.estimated_input_tokens >= 1024
    assert vision.tier == ComplexityTier.LIGHT


def test_profiler_batch_sla_and_session_stickiness_id() -> None:
    profiler = IntentProfiler()
    long_text = " ".join(["word"] * 9000)
    batch_res = profiler.profile(
        {
            "messages": [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": long_text},
            ],
            "stream": False,
        }
    )
    assert batch_res.sla == SLAProfile.BATCH
    assert batch_res.tier == ComplexityTier.WORKHORSE
    assert len(batch_res.session_id) == 16

    # Same system + initial user prefix yields identical session_id
    again = profiler.profile(
        {
            "messages": [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": long_text},
                {"role": "assistant", "content": "Sure."},
                {"role": "user", "content": "Follow up"},
            ],
            "stream": True,
        }
    )
    assert again.session_id == batch_res.session_id
