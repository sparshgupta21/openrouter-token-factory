"""Code-safe prompt compaction, history windowing, and token-savings measurement."""

from __future__ import annotations

import copy
import re
from functools import lru_cache
from typing import Any

import tiktoken

from ortf.config import CompressionConfig

_FENCED_CODE_RE = re.compile(r"(```[\s\S]*?```)")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_HORIZONTAL_SPACE_RE = re.compile(r"[ \t]{2,}")


_FALLBACK_TOKEN_RE = re.compile(r"\w+|[^\w\s]")


@lru_cache(maxsize=1)
def _get_encoding() -> tiktoken.Encoding | None:
    try:
        return tiktoken.get_encoding("cl100k_base")
    except (OSError, ValueError, KeyError, RuntimeError):
        return None


def count_text_tokens(text: str) -> int:
    """Estimate token count using `cl100k_base` with an offline-safe heuristic fallback."""
    if not text:
        return 0
    enc = _get_encoding()
    if enc is not None:
        return len(enc.encode(text, disallowed_special=()))
    return max(1, len(_FALLBACK_TOKEN_RE.findall(text)))


def count_messages_tokens(messages: list[dict[str, Any]]) -> int:
    """Count approximate tokens across a list of OpenAI chat messages."""
    total = 0
    for msg in messages:
        total += 4  # Per-message framing overhead
        content = msg.get("content")
        if isinstance(content, str):
            total += count_text_tokens(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    total += count_text_tokens(part["text"])
                elif part.get("type") in ("image_url", "input_image"):
                    total += 1024
    return total


def _compact_non_code_text(segment: str) -> str:
    """Collapse excessive newlines and horizontal whitespace while keeping <=4 leading spaces."""
    if not segment:
        return segment

    lines = segment.split("\n")
    compacted_lines: list[str] = []
    for line in lines:
        stripped_end = line.rstrip(" \t")
        if not stripped_end:
            compacted_lines.append("")
            continue
        leading_len = len(stripped_end) - len(stripped_end.lstrip(" \t"))
        leading_raw = stripped_end[:leading_len].replace("\t", "    ")
        preserved_indent = leading_raw[:4]
        body = _HORIZONTAL_SPACE_RE.sub(" ", stripped_end[leading_len:])
        compacted_lines.append(preserved_indent + body)

    rejoined = "\n".join(compacted_lines)
    return _MULTI_NEWLINE_RE.sub("\n\n", rejoined)


def compact_text_preserving_code(text: str) -> str:
    """Compact whitespace outside fenced code blocks while keeping code blocks byte-for-byte intact."""
    if not text:
        return text
    segments = _FENCED_CODE_RE.split(text)
    out: list[str] = []
    for idx, seg in enumerate(segments):
        if idx % 2 == 1:
            # Inside ```...``` block: preserve byte-for-byte
            out.append(seg)
        else:
            out.append(_compact_non_code_text(seg))
    return "".join(out)


class PromptCompressor:
    """Code-safe prompt compressor and conversation history windower."""

    def __init__(self, config: CompressionConfig) -> None:
        self.config = config

    def compress(
        self, messages: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], int]:
        """Compress `messages` and return `(compressed_messages, tokens_saved)`."""
        original_tokens = count_messages_tokens(messages)
        if not self.config.enabled or not messages:
            return copy.deepcopy(messages), 0

        working = copy.deepcopy(messages)

        # 1. Deduplicate identical consecutive system messages
        if self.config.deduplicate_system_prompts:
            deduped: list[dict[str, Any]] = []
            for msg in working:
                if (
                    deduped
                    and msg.get("role") == "system"
                    and deduped[-1].get("role") == "system"
                    and msg.get("content") == deduped[-1].get("content")
                ):
                    continue
                deduped.append(msg)
            working = deduped

        # 2. History windowing when total messages exceed max_history_messages
        max_hist = self.config.max_history_messages
        if max_hist > 0 and len(working) > max_hist:
            system_indices = [i for i, m in enumerate(working) if m.get("role") == "system"]
            non_system_indices = [i for i, m in enumerate(working) if m.get("role") != "system"]
            user_indices = [i for i in non_system_indices if working[i].get("role") == "user"]

            keep_initial = user_indices[: self.config.preserve_initial_user_messages]
            pinned = set(system_indices) | set(keep_initial)

            remaining_slots = max(0, max_hist - len(pinned))
            recent_indices: list[int] = []
            for idx in reversed(range(len(working))):
                if idx in pinned:
                    continue
                if len(recent_indices) >= remaining_slots:
                    break
                recent_indices.append(idx)

            selected = sorted(pinned | set(recent_indices))
            working = [working[i] for i in selected]

        # 3. Code-safe whitespace compaction
        if self.config.collapse_whitespace:
            for msg in working:
                content = msg.get("content")
                if isinstance(content, str):
                    msg["content"] = compact_text_preserving_code(content)
                elif isinstance(content, list):
                    for part in content:
                        if (
                            isinstance(part, dict)
                            and part.get("type") == "text"
                            and isinstance(part.get("text"), str)
                        ):
                            part["text"] = compact_text_preserving_code(part["text"])

        compressed_tokens = count_messages_tokens(working)
        tokens_saved = max(0, original_tokens - compressed_tokens)
        return working, tokens_saved
