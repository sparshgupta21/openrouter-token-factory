"""Abstract ProviderAdapter interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import Any

from ortf.models import RouteDecision


class ProviderAdapter(ABC):
    """Base interface implemented by all upstream LLM provider adapters."""

    @abstractmethod
    async def chat_completion(
        self, payload: dict[str, Any], decision: RouteDecision
    ) -> dict[str, Any]:
        """Execute a non-streaming chat completion request."""

    @abstractmethod
    async def chat_completion_stream(
        self, payload: dict[str, Any], decision: RouteDecision
    ) -> AsyncIterator[bytes]:
        """Execute a streaming chat completion request yielding raw SSE lines/chunks."""
