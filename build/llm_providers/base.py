"""Base classes for LLM provider abstraction."""

from __future__ import annotations

import json
import math
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class ChatMessage:
    """A single chat message in a conversation."""
    role: str       # "system" | "user" | "assistant" | "tool"
    content: str
    # Used only when role=="assistant" with tool calls, or role=="tool":
    tool_calls: Optional[list["ToolCall"]] = None
    tool_call_id: Optional[str] = None  # for role=="tool"


@dataclass
class ToolDefinition:
    """Provider-agnostic tool spec. Each provider translates to its native format."""
    name: str
    description: str
    parameters: dict          # JSON schema for the tool's input


@dataclass
class ToolCall:
    """A tool invocation request emitted by the LLM."""
    id: str                   # provider-supplied id (used to correlate with the result)
    name: str
    arguments: dict           # parsed arguments from the LLM


@dataclass
class ChatResponse:
    """Normalized response from any provider — same shape for Ollama or Anthropic."""
    content: str
    model: str
    provider: str                       # "ollama" | "anthropic"
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cost_usd: Optional[float] = None    # None for local (free) models
    eval_duration_ms: Optional[float] = None
    tool_calls: list[ToolCall] = field(default_factory=list)  # populated in agent mode
    stop_reason: Optional[str] = None   # "end_turn" | "tool_use" | other
    extra: dict = field(default_factory=dict)


class ProviderError(Exception):
    """Raised by providers for any user-facing error (not-set keys, API failures, etc.)."""
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


class ChatProvider(ABC):
    """Abstract interface that every LLM provider must implement."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Lowercase provider name, e.g. 'ollama' or 'anthropic'."""
        ...

    @abstractmethod
    def is_available(self) -> bool:
        """Quick check: is the provider configured and reachable?"""
        ...

    @abstractmethod
    async def list_models(self) -> list[str]:
        """Models the user can pick from. Empty list if provider unavailable."""
        ...

    @abstractmethod
    async def chat(
        self,
        messages: list[ChatMessage],
        model: str,
        max_tokens: int = 4096,
        temperature: float = 0.2,
        tools: Optional[list[ToolDefinition]] = None,
    ) -> ChatResponse:
        """Send messages, return a normalized response.

        When `tools` is provided, the model may emit tool calls in the response;
        callers should execute them and continue the conversation.
        """
        ...

    async def chat_stream(
        self,
        messages: list[ChatMessage],
        model: str,
        max_tokens: int = 4096,
        temperature: float = 0.2,
    ):
        """1.76.0: the answer piece by piece, for the chat's live tokens/s.

        Yields {"type": "delta", "text": "..."} while the model writes, then one
        {"type": "done", "response": ChatResponse} with "first_token_ms" and "gen_ms" in
        response.extra (time to the first piece, and from the first piece to the end).
        No tools here: the agent keeps using chat(). Providers that cannot stream use this
        default: the whole answer as one piece.
        """
        resp = await self.chat(messages, model=model, max_tokens=max_tokens, temperature=temperature)
        if resp.content:
            yield {"type": "delta", "text": resp.content}
        yield {"type": "done", "response": resp}

    @staticmethod
    def site_charge(model: str, input_tokens: int, output_tokens: int) -> Optional[float]:
        """Public site: what one call is charged there, in USD (whole AUD cents, at least 1). None elsewhere."""
        charge = json.loads(os.environ.get("AI_CHARGE", "") or "{}")
        if model not in charge:
            return None
        pin, pout = charge[model]
        aud = (input_tokens * pin + output_tokens * pout) / 1e6 * charge["aud_per_usd"]
        return round(max(1, math.ceil(aud * 100)) / 100 / charge["aud_per_usd"], 6)

    def estimate_cost(self, model: str, input_tokens: int, output_tokens: int) -> Optional[float]:
        """Override in providers with paid models. Return None for free."""
        return None

