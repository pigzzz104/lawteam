"""Unified internal schemas for the 4-protocol Agent LLM gateway and configuration."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

ProtocolType = Literal[
    "openai_responses",
    "openai_compatible",
    "anthropic",
    "gemini",
]

ALLOWED_PROTOCOLS: tuple[ProtocolType, ...] = (
    "openai_responses",
    "openai_compatible",
    "anthropic",
    "gemini",
)

ThinkingLevel = Literal["auto", "off", "minimal", "low", "medium", "high", "max"]

ALLOWED_THINKING_LEVELS: tuple[ThinkingLevel, ...] = (
    "auto",
    "off",
    "minimal",
    "low",
    "medium",
    "high",
    "max",
)

LEGACY_THINKING_LEVEL_ALIASES: dict[str, ThinkingLevel] = {
    "fast": "low",
    "balanced": "medium",
    "deep": "high",
}

THINKING_LEVEL_LABELS: dict[ThinkingLevel, str] = {
    "auto": "自动",
    "off": "关闭",
    "minimal": "极简",
    "low": "低",
    "medium": "中",
    "high": "高",
    "max": "极致",
}


def normalize_thinking_level(level: Optional[str]) -> ThinkingLevel:
    """Normalize canonical thinking levels and legacy aliases (fast/balanced/deep)."""
    raw = (level or "").strip().lower()
    if raw in LEGACY_THINKING_LEVEL_ALIASES:
        return LEGACY_THINKING_LEVEL_ALIASES[raw]
    if raw in ALLOWED_THINKING_LEVELS:
        return raw  # type: ignore[return-value]
    return "auto"


class ThinkingLevelOption(BaseModel):
    """Single selectable thinking level option exposed to frontend per model."""

    value: ThinkingLevel
    label: str


class ModelConfig(BaseModel):
    """Single model entry configured under a provider."""

    id: str = Field(min_length=1, max_length=200)
    label: str = Field(min_length=1, max_length=200)
    supports_thinking: bool = False
    supports_vision: bool = False
    thinking_levels: Optional[list[ThinkingLevel]] = None


class ProviderConfig(BaseModel):
    """Stored provider configuration (API key always stored encrypted)."""

    id: str = Field(min_length=1, max_length=100)
    label: str = Field(min_length=1, max_length=200)
    protocol: ProtocolType
    base_url: str = ""
    api_key_encrypted: str = ""
    models: list[ModelConfig] = Field(default_factory=list)


class ProviderConfigInput(BaseModel):
    """Admin write payload for a provider (blank api_key preserves existing encrypted key)."""

    id: Optional[str] = None
    label: str = Field(min_length=1, max_length=200)
    protocol: ProtocolType
    base_url: str = ""
    api_key: Optional[str] = None
    models: list[ModelConfig] = Field(default_factory=list)


class ProviderConfigPublic(BaseModel):
    """Masked provider view returned to administrators (never contains raw or encrypted key)."""

    id: str
    label: str
    protocol: ProtocolType
    base_url: str
    has_api_key: bool
    api_key_masked: str = ""
    models: list[ModelConfig] = Field(default_factory=list)


class AvailableModelItem(BaseModel):
    """Safe user-facing model selector entry (no credentials)."""

    id: str
    label: str
    provider_id: str
    provider_label: str
    protocol: ProtocolType
    supports_thinking: bool = False
    supports_vision: bool = False
    thinking_levels: list[ThinkingLevelOption] = Field(default_factory=list)


class AgentAdminConfigRead(BaseModel):
    """Masked admin view of AgentConfig."""

    assistant_enabled: bool = False
    proactive_enabled: bool = False
    default_model_id: Optional[str] = None
    providers: list[ProviderConfigPublic] = Field(default_factory=list)
    updated_by: Optional[int] = None
    updated_at: Optional[datetime] = None


class AgentStatusRead(BaseModel):
    """Public (authenticated user) status of Agent features and selectable models."""

    assistant_enabled: bool = False
    proactive_enabled: bool = False
    default_model_id: Optional[str] = None
    models: list[AvailableModelItem] = Field(default_factory=list)


class ResolvedModel(BaseModel):
    """Decrypted runtime target resolved from AgentConfig or .env fallback."""

    provider_id: str
    provider_label: str
    protocol: ProtocolType
    base_url: str
    api_key: str
    model_id: str
    model_label: str
    supports_thinking: bool = False
    supports_vision: bool = False
    thinking_levels: list[ThinkingLevel] = Field(default_factory=list)
    timeout_seconds: float = 90.0


class ToolDefinition(BaseModel):
    """Protocol-neutral tool JSON Schema definition."""

    name: str
    description: str
    parameters: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )


class ToolCallItem(BaseModel):
    """Protocol-neutral tool call emitted by an LLM."""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    raw_arguments: Optional[str] = None


class ImageAttachment(BaseModel):
    """Base64-encoded image attachment for multimodal user turns."""

    media_type: str = "image/png"
    data_base64: str


class ReasoningState(BaseModel):
    """Vendor-specific reasoning artifacts persisted verbatim in reasoning_state_json.

    Passed back unchanged on same-protocol multi-turn tool loops, and stripped
    automatically when switching protocols mid-session.
    """

    protocol: ProtocolType
    model_id: Optional[str] = None
    # Anthropic thinking / redacted_thinking blocks with encrypted signature
    anthropic_blocks: list[dict[str, Any]] = Field(default_factory=list)
    # DeepSeek / OpenAI-compatible reasoning_content
    reasoning_content: Optional[str] = None
    # Google Gemini raw candidate parts (preserves thoughtSignature + functionCall)
    gemini_parts: list[dict[str, Any]] = Field(default_factory=list)
    # OpenAI Responses API raw output items (preserves reasoning + function_call)
    openai_response_output: list[dict[str, Any]] = Field(default_factory=list)
    openai_response_id: Optional[str] = None


class UnifiedMessage(BaseModel):
    """Protocol-neutral conversation message consumed by AgentLLMGateway."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    images: list[ImageAttachment] = Field(default_factory=list)
    tool_calls: list[ToolCallItem] = Field(default_factory=list)
    tool_call_id: Optional[str] = None
    tool_name: Optional[str] = None
    reasoning_text: Optional[str] = None
    reasoning_state: Optional[ReasoningState] = None
    protocol: Optional[ProtocolType] = None
    model_id: Optional[str] = None


class GatewayTurnResult(BaseModel):
    """Final aggregated result of a single LLM turn."""

    text: str = ""
    reasoning_text: str = ""
    tool_calls: list[ToolCallItem] = Field(default_factory=list)
    reasoning_state: Optional[ReasoningState] = None
    protocol: ProtocolType
    model_id: str
    finish_reason: Optional[str] = None
    usage: dict[str, Any] = Field(default_factory=dict)


class GatewayEvent(BaseModel):
    """Streaming event yielded by AgentLLMGateway.stream_turn."""

    type: Literal["reasoning_delta", "text_delta", "tool_call", "done"]
    delta: str = ""
    tool_call: Optional[ToolCallItem] = None
    result: Optional[GatewayTurnResult] = None


class FetchedModelInfo(BaseModel):
    """Model metadata discovered via provider model-list endpoint."""

    id: str
    label: str
    supports_thinking: bool = False
    supports_vision: bool = False
    thinking_levels: list[ThinkingLevel] = Field(default_factory=list)


class ProviderTestResult(BaseModel):
    """Connectivity and tool-calling probe result for admin configuration."""

    ok: bool
    latency_ms: int
    chat_ok: bool = False
    tool_calling_ok: bool = False
    reply_preview: str = ""
    error: Optional[str] = None
