"""Native 4-protocol Agent LLM Gateway with streaming, tool calling, and reasoning preservation.

Supports:
1. OpenAI Responses API (`openai_responses` -> `/v1/responses`)
2. OpenAI Chat Completions compatible (`openai_compatible` -> `/v1/chat/completions`)
3. Anthropic Messages API (`anthropic` -> `/v1/messages`, Adaptive Thinking + Effort)
4. Google Gemini native API (`gemini` -> `generateContent` / `streamGenerateContent`)
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from app.agent.config_service import (
    coerce_thinking_level_for_model,
    infer_model_capabilities,
    infer_model_thinking_levels,
    validate_provider_base_url,
)
from app.agent.schemas import (
    FetchedModelInfo,
    GatewayEvent,
    GatewayTurnResult,
    ProtocolType,
    ProviderTestResult,
    ReasoningState,
    ResolvedModel,
    ThinkingLevel,
    ToolCallItem,
    ToolDefinition,
    UnifiedMessage,
    normalize_thinking_level,
)


class GatewayError(RuntimeError):
    """Sanitized upstream LLM gateway error (never leaks API keys)."""

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _safe_json_loads(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return {"raw": text}


def _build_openai_endpoint(base_url: str, suffix: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith(f"/{suffix}"):
        return clean
    parsed = urlparse(clean)
    if not parsed.path or parsed.path == "/":
        return f"{clean}/v1/{suffix}"
    return f"{clean}/{suffix}"


def _build_anthropic_endpoint(base_url: str, suffix: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith(f"/{suffix}"):
        return clean
    if clean.endswith("/v1"):
        return f"{clean}/{suffix}"
    return f"{clean}/v1/{suffix}"


def _build_gemini_endpoint(base_url: str, path_tail: str) -> str:
    clean = base_url.rstrip("/")
    parsed = urlparse(clean)
    path = parsed.path.rstrip("/")
    if path.endswith("/v1beta") or path.endswith("/v1"):
        return f"{clean}/{path_tail.lstrip('/')}"
    return f"{clean}/v1beta/{path_tail.lstrip('/')}"


def _sanitize_gemini_schema(schema: Any) -> Any:
    """Strip JSON Schema keywords unsupported by Gemini functionDeclarations."""
    if isinstance(schema, list):
        return [_sanitize_gemini_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    cleaned: dict[str, Any] = {}
    for k, v in schema.items():
        if k in ("additionalProperties", "$schema", "default", "title"):
            continue
        cleaned[k] = _sanitize_gemini_schema(v)
    return cleaned


def _lookup_tool_name(messages: list[UnifiedMessage], tool_call_id: Optional[str]) -> str:
    if not tool_call_id:
        return "tool"
    for msg in reversed(messages):
        if msg.role == "assistant" and msg.tool_calls:
            for tc in msg.tool_calls:
                if tc.id == tool_call_id:
                    return tc.name
    return "tool"


def _format_http_error(resp: httpx.Response) -> GatewayError:
    status = resp.status_code
    detail = ""
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("type") or "")
            elif isinstance(err, str):
                detail = err
            elif "message" in data:
                detail = str(data["message"])
    except Exception:  # noqa: BLE001
        detail = (resp.text or "")[:200]
    detail = detail.strip()[:240]
    msg = f"模型服务返回错误 (HTTP {status})"
    if detail:
        msg = f"{msg}: {detail}"
    return GatewayError(msg, status_code=status)


class AgentLLMGateway:
    """Unified async LLM gateway for OpenAI Responses, OpenAI Compat, Anthropic, and Gemini."""

    def __init__(self, *, http_client: Optional[httpx.AsyncClient] = None) -> None:
        self._http_client = http_client

    @asynccontextmanager
    async def _client_ctx(self, timeout_seconds: float) -> AsyncIterator[httpx.AsyncClient]:
        if self._http_client is not None:
            yield self._http_client
            return
        timeout = httpx.Timeout(
            connect=15.0,
            read=timeout_seconds,
            write=30.0,
            pool=15.0,
        )
        async with httpx.AsyncClient(timeout=timeout) as client:
            yield client

    # ------------------------------------------------------------------
    # Public Request Builder (protocol-specific, deterministic, testable)
    # ------------------------------------------------------------------
    def build_request(
        self,
        model: ResolvedModel,
        messages: list[UnifiedMessage],
        *,
        system_prompt: str = "",
        tools: Optional[list[ToolDefinition]] = None,
        thinking_level: str = "auto",
        temperature: Optional[float] = None,
        max_tokens: int = 4096,
        stream: bool = True,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        """Build (url, headers, json_payload) for the target model's native protocol."""
        resolve_dns = self._http_client is None
        base_url = validate_provider_base_url(
            model.base_url, model.protocol, resolve_dns=resolve_dns
        )
        tool_list = tools or []
        effective_level: ThinkingLevel = (
            coerce_thinking_level_for_model(thinking_level, model.thinking_levels)
            if model.thinking_levels
            else normalize_thinking_level(thinking_level)
        )

        if model.protocol == "openai_responses":
            return self._build_openai_responses_request(
                base_url=base_url,
                model=model,
                messages=messages,
                system_prompt=system_prompt,
                tools=tool_list,
                thinking_level=effective_level,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=stream,
            )
        if model.protocol == "openai_compatible":
            return self._build_openai_compatible_request(
                base_url=base_url,
                model=model,
                messages=messages,
                system_prompt=system_prompt,
                tools=tool_list,
                thinking_level=effective_level,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=stream,
            )
        if model.protocol == "anthropic":
            return self._build_anthropic_request(
                base_url=base_url,
                model=model,
                messages=messages,
                system_prompt=system_prompt,
                tools=tool_list,
                thinking_level=effective_level,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=stream,
            )
        if model.protocol == "gemini":
            return self._build_gemini_request(
                base_url=base_url,
                model=model,
                messages=messages,
                system_prompt=system_prompt,
                tools=tool_list,
                thinking_level=effective_level,
                temperature=temperature,
                max_tokens=max_tokens,
                stream=stream,
            )
        raise GatewayError(f"不支持的模型协议: {model.protocol}")

    # ------------------------------------------------------------------
    # 1. OpenAI Responses API (/v1/responses)
    # ------------------------------------------------------------------
    def _build_openai_responses_request(
        self,
        *,
        base_url: str,
        model: ResolvedModel,
        messages: list[UnifiedMessage],
        system_prompt: str,
        tools: list[ToolDefinition],
        thinking_level: ThinkingLevel,
        temperature: Optional[float],
        max_tokens: int,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = _build_openai_endpoint(base_url, "responses")
        headers = {
            "Authorization": f"Bearer {model.api_key}",
            "Content-Type": "application/json",
        }

        input_items: list[dict[str, Any]] = []
        extra_system: list[str] = []
        if system_prompt.strip():
            extra_system.append(system_prompt.strip())

        for msg in messages:
            if msg.role == "system":
                if msg.content.strip():
                    extra_system.append(msg.content.strip())
                continue
            if msg.role == "user":
                if msg.images:
                    parts: list[dict[str, Any]] = []
                    if msg.content:
                        parts.append({"type": "input_text", "text": msg.content})
                    for img in msg.images:
                        parts.append(
                            {
                                "type": "input_image",
                                "image_url": f"data:{img.media_type};base64,{img.data_base64}",
                            }
                        )
                    input_items.append({"role": "user", "content": parts})
                else:
                    input_items.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                state = msg.reasoning_state
                if (
                    state is not None
                    and state.protocol == "openai_responses"
                    and state.openai_response_output
                ):
                    for item in state.openai_response_output:
                        if isinstance(item, dict) and item.get("type") in (
                            "reasoning",
                            "function_call",
                            "message",
                        ):
                            input_items.append(dict(item))
                else:
                    # Cross-protocol switch or no vendor state: strip vendor reasoning blocks
                    if msg.content:
                        input_items.append(
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": msg.content}],
                            }
                        )
                    for tc in msg.tool_calls:
                        raw_args = (
                            tc.raw_arguments
                            if tc.raw_arguments is not None
                            else json.dumps(tc.arguments, ensure_ascii=False)
                        )
                        input_items.append(
                            {
                                "type": "function_call",
                                "call_id": tc.id,
                                "name": tc.name,
                                "arguments": raw_args,
                            }
                        )
            elif msg.role == "tool":
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": msg.tool_call_id or "",
                        "output": msg.content,
                    }
                )

        payload: dict[str, Any] = {
            "model": model.model_id,
            "input": input_items,
            "max_output_tokens": max_tokens,
            "stream": stream,
        }
        if extra_system:
            payload["instructions"] = "\n\n".join(extra_system)

        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                }
                for t in tools
            ]

        if model.supports_thinking:
            mid_lower = model.model_id.lower()
            supports_xhigh = any(tok in mid_lower for tok in ("gpt-5.2", "gpt-5.3", "gpt-5.4"))
            supports_none = any(tok in mid_lower for tok in ("gpt-5.1", "gpt-5.2", "gpt-5.3", "gpt-5.4"))
            is_o_series = any(tok in mid_lower for tok in ("o1", "o3", "o4"))

            if thinking_level == "off":
                if supports_none:
                    payload["reasoning"] = {"effort": "none"}
                if temperature is not None and not is_o_series:
                    payload["temperature"] = temperature
            elif thinking_level == "minimal":
                payload["reasoning"] = {"effort": "low" if is_o_series else "minimal"}
            elif thinking_level == "low":
                payload["reasoning"] = {"effort": "low"}
            elif thinking_level == "medium":
                payload["reasoning"] = {"effort": "medium"}
            elif thinking_level == "high":
                payload["reasoning"] = {"effort": "high"}
            elif thinking_level == "max":
                payload["reasoning"] = {"effort": "xhigh" if supports_xhigh else "high"}
            # auto -> omit reasoning; omit temperature/top_p for active reasoning models
        else:
            if temperature is not None:
                payload["temperature"] = temperature

        return url, headers, payload

    # ------------------------------------------------------------------
    # 2. OpenAI Chat Completions Compatible (/v1/chat/completions)
    # ------------------------------------------------------------------
    def _build_openai_compatible_request(
        self,
        *,
        base_url: str,
        model: ResolvedModel,
        messages: list[UnifiedMessage],
        system_prompt: str,
        tools: list[ToolDefinition],
        thinking_level: ThinkingLevel,
        temperature: Optional[float],
        max_tokens: int,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = _build_openai_endpoint(base_url, "chat/completions")
        headers = {
            "Authorization": f"Bearer {model.api_key}",
            "Content-Type": "application/json",
        }

        wire_messages: list[dict[str, Any]] = []
        if system_prompt.strip():
            wire_messages.append({"role": "system", "content": system_prompt.strip()})

        # DeepSeek / OpenAI-compat rule: keep reasoning_content ONLY within the active user turn's
        # tool loop; strip old reasoning chains before the latest user message to save tokens.
        last_user_idx = max((i for i, m in enumerate(messages) if m.role == "user"), default=-1)

        for idx, msg in enumerate(messages):
            if msg.role == "system":
                if msg.content.strip():
                    wire_messages.append({"role": "system", "content": msg.content.strip()})
            elif msg.role == "user":
                if msg.images:
                    parts: list[dict[str, Any]] = []
                    if msg.content:
                        parts.append({"type": "text", "text": msg.content})
                    for img in msg.images:
                        parts.append(
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:{img.media_type};base64,{img.data_base64}"
                                },
                            }
                        )
                    wire_messages.append({"role": "user", "content": parts})
                else:
                    wire_messages.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                item: dict[str, Any] = {
                    "role": "assistant",
                    "content": msg.content if (msg.content or not msg.tool_calls) else None,
                }
                if msg.tool_calls:
                    item["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": (
                                    tc.raw_arguments
                                    if tc.raw_arguments is not None
                                    else json.dumps(tc.arguments, ensure_ascii=False)
                                ),
                            },
                        }
                        for tc in msg.tool_calls
                    ]
                state = msg.reasoning_state
                if (
                    idx > last_user_idx
                    and state is not None
                    and state.protocol == "openai_compatible"
                    and state.reasoning_content is not None
                ):
                    item["reasoning_content"] = state.reasoning_content
                wire_messages.append(item)
            elif msg.role == "tool":
                wire_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": msg.tool_call_id or "",
                        "content": msg.content,
                    }
                )

        payload: dict[str, Any] = {
            "model": model.model_id,
            "messages": wire_messages,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.parameters,
                    },
                }
                for t in tools
            ]

        if model.supports_thinking:
            mid_lower = model.model_id.lower().rsplit("/", 1)[-1]
            is_fixed_reasoning = any(
                tok in mid_lower
                for tok in ("deepseek-reasoner", "deepseek-r1", "qwq", "glm-z1", "o1-mini", "o1-preview")
            )
            is_qwen_hybrid = "qwen3" in mid_lower and "thinking" not in mid_lower
            is_deepseek_or_glm_hybrid = (
                ("deepseek" in mid_lower and not is_fixed_reasoning)
                or any(tok in mid_lower for tok in ("glm-4.5", "glm-4.6", "glm-5"))
            )
            supports_xhigh = any(tok in mid_lower for tok in ("gpt-5.2", "gpt-5.3", "gpt-5.4"))
            is_o_series = any(tok in mid_lower for tok in ("o1", "o3", "o4"))

            if is_fixed_reasoning:
                # Fixed reasoning models (e.g. deepseek-reasoner) reject or ignore effort knobs
                pass
            elif is_qwen_hybrid:
                if thinking_level == "off":
                    payload["enable_thinking"] = False
                    if temperature is not None:
                        payload["temperature"] = temperature
                elif thinking_level != "auto":
                    payload["enable_thinking"] = True
            elif is_deepseek_or_glm_hybrid:
                if thinking_level == "off":
                    payload["thinking"] = {"type": "disabled"}
                    if temperature is not None:
                        payload["temperature"] = temperature
                elif thinking_level != "auto":
                    payload["thinking"] = {"type": "enabled"}
            else:
                if thinking_level == "off":
                    if temperature is not None and not is_o_series:
                        payload["temperature"] = temperature
                elif thinking_level == "minimal":
                    payload["reasoning_effort"] = "low" if is_o_series else "minimal"
                elif thinking_level == "low":
                    payload["reasoning_effort"] = "low"
                elif thinking_level == "medium":
                    payload["reasoning_effort"] = "medium"
                elif thinking_level == "high":
                    payload["reasoning_effort"] = "high"
                elif thinking_level == "max":
                    payload["reasoning_effort"] = "xhigh" if supports_xhigh else "high"
                # auto -> omit reasoning_effort; omit temperature/top_p when thinking is active
        else:
            if temperature is not None:
                payload["temperature"] = temperature

        return url, headers, payload

    # ------------------------------------------------------------------
    # 3. Anthropic Messages API (/v1/messages)
    # ------------------------------------------------------------------
    def _build_anthropic_request(
        self,
        *,
        base_url: str,
        model: ResolvedModel,
        messages: list[UnifiedMessage],
        system_prompt: str,
        tools: list[ToolDefinition],
        thinking_level: ThinkingLevel,
        temperature: Optional[float],
        max_tokens: int,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        url = _build_anthropic_endpoint(base_url, "messages")
        headers = {
            "x-api-key": model.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }

        extra_system: list[str] = []
        if system_prompt.strip():
            extra_system.append(system_prompt.strip())

        wire_messages: list[dict[str, Any]] = []
        pending_tool_results: list[dict[str, Any]] = []

        def _flush_tool_results() -> None:
            if pending_tool_results:
                wire_messages.append({"role": "user", "content": list(pending_tool_results)})
                pending_tool_results.clear()

        for msg in messages:
            if msg.role == "system":
                if msg.content.strip():
                    extra_system.append(msg.content.strip())
                continue

            if msg.role == "tool":
                pending_tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": msg.tool_call_id or "",
                        "content": msg.content,
                    }
                )
                continue

            _flush_tool_results()

            if msg.role == "user":
                if msg.images:
                    blocks: list[dict[str, Any]] = [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": img.media_type,
                                "data": img.data_base64,
                            },
                        }
                        for img in msg.images
                    ]
                    if msg.content:
                        blocks.append({"type": "text", "text": msg.content})
                    wire_messages.append({"role": "user", "content": blocks})
                else:
                    wire_messages.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                blocks = []
                state = msg.reasoning_state
                if (
                    state is not None
                    and state.protocol == "anthropic"
                    and state.anthropic_blocks
                ):
                    for blk in state.anthropic_blocks:
                        if isinstance(blk, dict) and blk.get("type") in (
                            "thinking",
                            "redacted_thinking",
                        ):
                            blocks.append(dict(blk))
                if msg.content:
                    blocks.append({"type": "text", "text": msg.content})
                for tc in msg.tool_calls:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc.id,
                            "name": tc.name,
                            "input": tc.arguments,
                        }
                    )
                if not blocks:
                    blocks.append({"type": "text", "text": ""})
                wire_messages.append({"role": "assistant", "content": blocks})

        _flush_tool_results()

        thinking_active = model.supports_thinking and thinking_level != "off"
        effective_max_tokens = max(max_tokens, 16000) if thinking_active else max_tokens

        payload: dict[str, Any] = {
            "model": model.model_id,
            "max_tokens": effective_max_tokens,
            "messages": wire_messages,
            "stream": stream,
        }
        if extra_system:
            payload["system"] = "\n\n".join(extra_system)

        if tools:
            payload["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": t.parameters,
                }
                for t in tools
            ]

        if model.supports_thinking:
            mid_lower = model.model_id.lower()
            supports_max_effort = "opus" in mid_lower and ("4-6" in mid_lower or "4.6" in mid_lower)
            if thinking_level == "off":
                # Explicitly disable thinking; sampling params allowed
                if temperature is not None:
                    payload["temperature"] = temperature
            elif thinking_level == "auto":
                payload["thinking"] = {"type": "adaptive"}
            elif thinking_level in ("minimal", "low"):
                payload["thinking"] = {"type": "adaptive"}
                payload["output_config"] = {"effort": "low"}
            elif thinking_level == "medium":
                payload["thinking"] = {"type": "adaptive"}
                payload["output_config"] = {"effort": "medium"}
            elif thinking_level == "high":
                payload["thinking"] = {"type": "adaptive"}
                payload["output_config"] = {"effort": "high"}
            elif thinking_level == "max":
                payload["thinking"] = {"type": "adaptive"}
                payload["output_config"] = {
                    "effort": "max" if supports_max_effort else "high"
                }
        else:
            if temperature is not None:
                payload["temperature"] = temperature

        return url, headers, payload

    # ------------------------------------------------------------------
    # 4. Google Gemini Native API (generateContent / streamGenerateContent)
    # ------------------------------------------------------------------
    def _build_gemini_request(
        self,
        *,
        base_url: str,
        model: ResolvedModel,
        messages: list[UnifiedMessage],
        system_prompt: str,
        tools: list[ToolDefinition],
        thinking_level: ThinkingLevel,
        temperature: Optional[float],
        max_tokens: int,
        stream: bool,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        clean_model_id = model.model_id.removeprefix("models/")
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        url = _build_gemini_endpoint(base_url, f"models/{clean_model_id}:{action}")
        headers = {
            "x-goog-api-key": model.api_key,
            "Content-Type": "application/json",
        }

        extra_system: list[str] = []
        if system_prompt.strip():
            extra_system.append(system_prompt.strip())

        contents: list[dict[str, Any]] = []
        pending_fn_responses: list[dict[str, Any]] = []

        def _flush_fn_responses() -> None:
            if pending_fn_responses:
                contents.append({"role": "user", "parts": list(pending_fn_responses)})
                pending_fn_responses.clear()

        for msg in messages:
            if msg.role == "system":
                if msg.content.strip():
                    extra_system.append(msg.content.strip())
                continue

            if msg.role == "tool":
                fn_name = msg.tool_name or _lookup_tool_name(messages, msg.tool_call_id)
                parsed_resp: dict[str, Any]
                try:
                    loaded = json.loads(msg.content) if msg.content.strip() else {}
                    parsed_resp = loaded if isinstance(loaded, dict) else {"result": loaded}
                except json.JSONDecodeError:
                    parsed_resp = {"result": msg.content}
                pending_fn_responses.append(
                    {
                        "functionResponse": {
                            "name": fn_name,
                            "response": parsed_resp,
                        }
                    }
                )
                continue

            _flush_fn_responses()

            if msg.role == "user":
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"text": msg.content})
                for img in msg.images:
                    parts.append(
                        {
                            "inlineData": {
                                "mimeType": img.media_type,
                                "data": img.data_base64,
                            }
                        }
                    )
                if not parts:
                    parts.append({"text": ""})
                contents.append({"role": "user", "parts": parts})
            elif msg.role == "assistant":
                state = msg.reasoning_state
                if (
                    state is not None
                    and state.protocol == "gemini"
                    and state.gemini_parts
                ):
                    parts = [dict(p) for p in state.gemini_parts if isinstance(p, dict)]
                else:
                    parts = []
                    if msg.content:
                        parts.append({"text": msg.content})
                    for tc in msg.tool_calls:
                        parts.append(
                            {
                                "functionCall": {
                                    "name": tc.name,
                                    "args": tc.arguments,
                                }
                            }
                        )
                if not parts:
                    parts.append({"text": ""})
                contents.append({"role": "model", "parts": parts})

        _flush_fn_responses()

        generation_config: dict[str, Any] = {
            "maxOutputTokens": max_tokens,
        }
        if model.supports_thinking:
            mid_lower = clean_model_id.lower()
            is_gemini_25 = "gemini-2.5" in mid_lower
            is_flash = "flash" in mid_lower
            if thinking_level == "off":
                if is_flash:
                    if is_gemini_25:
                        generation_config["thinkingConfig"] = {"thinkingBudget": 0}
                    else:
                        generation_config["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
                    if temperature is not None:
                        generation_config["temperature"] = temperature
                # Pro models cannot disable thinking completely; omit thinkingConfig to avoid 400
            elif thinking_level == "minimal":
                if is_gemini_25:
                    generation_config["thinkingConfig"] = {
                        "thinkingBudget": 512,
                        "includeThoughts": True,
                    }
                else:
                    generation_config["thinkingConfig"] = {
                        "thinkingLevel": "MINIMAL" if is_flash else "LOW",
                        "includeThoughts": True,
                    }
            elif thinking_level == "low":
                if is_gemini_25:
                    generation_config["thinkingConfig"] = {
                        "thinkingBudget": 1024,
                        "includeThoughts": True,
                    }
                else:
                    generation_config["thinkingConfig"] = {
                        "thinkingLevel": "LOW",
                        "includeThoughts": True,
                    }
            elif thinking_level == "medium":
                if is_gemini_25:
                    generation_config["thinkingConfig"] = {
                        "thinkingBudget": 8192,
                        "includeThoughts": True,
                    }
                else:
                    generation_config["thinkingConfig"] = {
                        "thinkingLevel": "MEDIUM",
                        "includeThoughts": True,
                    }
            elif thinking_level in ("high", "max"):
                if is_gemini_25:
                    generation_config["thinkingConfig"] = {
                        "thinkingBudget": 24576,
                        "includeThoughts": True,
                    }
                else:
                    generation_config["thinkingConfig"] = {
                        "thinkingLevel": "HIGH",
                        "includeThoughts": True,
                    }
            # auto -> omit thinkingConfig so model uses default; omit temperature/topP
        else:
            if temperature is not None:
                generation_config["temperature"] = temperature

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }
        if extra_system:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(extra_system)}]}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": _sanitize_gemini_schema(t.parameters),
                        }
                        for t in tools
                    ]
                }
            ]

        return url, headers, payload

    # ------------------------------------------------------------------
    # Streaming & Non-Streaming Turn Execution
    # ------------------------------------------------------------------
    async def stream_turn(
        self,
        model: ResolvedModel,
        messages: list[UnifiedMessage],
        *,
        system_prompt: str = "",
        tools: Optional[list[ToolDefinition]] = None,
        thinking_level: str = "auto",
        temperature: Optional[float] = None,
        max_tokens: int = 4096,
    ) -> AsyncIterator[GatewayEvent]:
        """Execute a single streaming LLM turn across any of the 4 native protocols."""
        url, headers, payload = self.build_request(
            model,
            messages,
            system_prompt=system_prompt,
            tools=tools,
            thinking_level=thinking_level,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=True,
        )

        async with self._client_ctx(model.timeout_seconds) as client:
            try:
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code >= 400:
                        await resp.aread()
                        raise _format_http_error(resp)

                    content_type = (resp.headers.get("content-type") or "").lower()
                    if "application/json" in content_type and "text/event-stream" not in content_type:
                        raw_body = await resp.aread()
                        data = json.loads(raw_body.decode("utf-8"))
                        result = self._parse_non_stream_response(model, data)
                        if result.reasoning_text:
                            yield GatewayEvent(type="reasoning_delta", delta=result.reasoning_text)
                        if result.text:
                            yield GatewayEvent(type="text_delta", delta=result.text)
                        for tc in result.tool_calls:
                            yield GatewayEvent(type="tool_call", tool_call=tc)
                        yield GatewayEvent(type="done", result=result)
                        return

                    if model.protocol == "openai_responses":
                        async for ev in self._consume_openai_responses_sse(model, resp):
                            yield ev
                    elif model.protocol == "openai_compatible":
                        async for ev in self._consume_openai_compatible_sse(model, resp):
                            yield ev
                    elif model.protocol == "anthropic":
                        async for ev in self._consume_anthropic_sse(model, resp):
                            yield ev
                    elif model.protocol == "gemini":
                        async for ev in self._consume_gemini_sse(model, resp):
                            yield ev
            except GatewayError:
                raise
            except httpx.HTTPError as exc:
                raise GatewayError(f"模型服务连接失败: {type(exc).__name__}") from exc

    async def complete_turn(
        self,
        model: ResolvedModel,
        messages: list[UnifiedMessage],
        *,
        system_prompt: str = "",
        tools: Optional[list[ToolDefinition]] = None,
        thinking_level: str = "auto",
        temperature: Optional[float] = None,
        max_tokens: int = 4096,
    ) -> GatewayTurnResult:
        """Execute a single non-streaming LLM turn and return the aggregated result."""
        url, headers, payload = self.build_request(
            model,
            messages,
            system_prompt=system_prompt,
            tools=tools,
            thinking_level=thinking_level,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=False,
        )
        async with self._client_ctx(model.timeout_seconds) as client:
            try:
                resp = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                raise GatewayError(f"模型服务连接失败: {type(exc).__name__}") from exc
            if resp.status_code >= 400:
                raise _format_http_error(resp)
            data = resp.json()
        return self._parse_non_stream_response(model, data)

    # ------------------------------------------------------------------
    # SSE Line Iterator
    # ------------------------------------------------------------------
    @staticmethod
    async def _iter_sse_json(resp: httpx.Response) -> AsyncIterator[tuple[Optional[str], dict[str, Any]]]:
        event_name: Optional[str] = None
        data_lines: list[str] = []

        async for raw_line in resp.aiter_lines():
            line = raw_line.rstrip("\r")
            if not line:
                if data_lines:
                    raw_data = "\n".join(data_lines).strip()
                    current_event = event_name
                    event_name = None
                    data_lines.clear()
                    if not raw_data or raw_data == "[DONE]":
                        continue
                    try:
                        parsed = json.loads(raw_data)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        yield current_event, parsed
                else:
                    event_name = None
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())

        if data_lines:
            raw_data = "\n".join(data_lines).strip()
            if raw_data and raw_data != "[DONE]":
                try:
                    parsed = json.loads(raw_data)
                    if isinstance(parsed, dict):
                        yield event_name, parsed
                except json.JSONDecodeError:
                    pass

    # ------------------------------------------------------------------
    # Protocol SSE Consumers
    # ------------------------------------------------------------------
    async def _consume_openai_responses_sse(
        self, model: ResolvedModel, resp: httpx.Response
    ) -> AsyncIterator[GatewayEvent]:
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        output_by_idx: dict[int, dict[str, Any]] = {}
        emitted_call_ids: set[str] = set()
        tool_calls: list[ToolCallItem] = []
        completed_response: Optional[dict[str, Any]] = None
        usage: dict[str, Any] = {}
        finish_reason: Optional[str] = None

        async for sse_event, payload in self._iter_sse_json(resp):
            ev_type = str(payload.get("type") or sse_event or "")

            if ev_type in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
                delta = str(payload.get("delta") or "")
                if delta:
                    reasoning_parts.append(delta)
                    yield GatewayEvent(type="reasoning_delta", delta=delta)
            elif ev_type == "response.output_text.delta":
                delta = str(payload.get("delta") or "")
                if delta:
                    text_parts.append(delta)
                    yield GatewayEvent(type="text_delta", delta=delta)
            elif ev_type == "response.output_item.done":
                idx = int(payload.get("output_index", len(output_by_idx)))
                item = payload.get("item")
                if isinstance(item, dict):
                    output_by_idx[idx] = item
                    if item.get("type") == "function_call":
                        call_id = str(item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:10]}")
                        if call_id not in emitted_call_ids:
                            emitted_call_ids.add(call_id)
                            raw_args = str(item.get("arguments") or "")
                            tc = ToolCallItem(
                                id=call_id,
                                name=str(item.get("name") or ""),
                                arguments=_safe_json_loads(raw_args),
                                raw_arguments=raw_args,
                            )
                            tool_calls.append(tc)
                            yield GatewayEvent(type="tool_call", tool_call=tc)
            elif ev_type == "response.completed":
                resp_obj = payload.get("response")
                if isinstance(resp_obj, dict):
                    completed_response = resp_obj
                    finish_reason = str(resp_obj.get("status") or "completed")
                    if isinstance(resp_obj.get("usage"), dict):
                        usage = resp_obj["usage"]
            elif ev_type == "response.failed":
                err = payload.get("response", {}).get("error") or payload.get("error") or {}
                msg = err.get("message") if isinstance(err, dict) else str(err)
                raise GatewayError(f"模型服务返回失败: {msg or 'unknown error'}")

        final_output: list[dict[str, Any]] = []
        response_id: Optional[str] = None
        if completed_response is not None:
            response_id = str(completed_response.get("id") or "") or None
            raw_out = completed_response.get("output")
            if isinstance(raw_out, list):
                final_output = [item for item in raw_out if isinstance(item, dict)]
        if not final_output and output_by_idx:
            final_output = [output_by_idx[i] for i in sorted(output_by_idx)]

        # Backfill any function calls or text present only in completed output
        for item in final_output:
            if item.get("type") == "function_call":
                call_id = str(item.get("call_id") or item.get("id") or "")
                if call_id and call_id not in emitted_call_ids:
                    emitted_call_ids.add(call_id)
                    raw_args = str(item.get("arguments") or "")
                    tc = ToolCallItem(
                        id=call_id,
                        name=str(item.get("name") or ""),
                        arguments=_safe_json_loads(raw_args),
                        raw_arguments=raw_args,
                    )
                    tool_calls.append(tc)
                    yield GatewayEvent(type="tool_call", tool_call=tc)
            elif item.get("type") == "message" and not text_parts:
                for content_part in item.get("content") or []:
                    if isinstance(content_part, dict) and content_part.get("type") == "output_text":
                        txt = str(content_part.get("text") or "")
                        if txt:
                            text_parts.append(txt)
                            yield GatewayEvent(type="text_delta", delta=txt)
            elif item.get("type") == "reasoning" and not reasoning_parts:
                for summary_part in item.get("summary") or []:
                    if isinstance(summary_part, dict) and summary_part.get("text"):
                        rtxt = str(summary_part["text"])
                        reasoning_parts.append(rtxt)
                        yield GatewayEvent(type="reasoning_delta", delta=rtxt)

        reasoning_state: Optional[ReasoningState] = None
        if final_output:
            reasoning_state = ReasoningState(
                protocol="openai_responses",
                model_id=model.model_id,
                openai_response_output=final_output,
                openai_response_id=response_id,
            )

        yield GatewayEvent(
            type="done",
            result=GatewayTurnResult(
                text="".join(text_parts),
                reasoning_text="".join(reasoning_parts),
                tool_calls=tool_calls,
                reasoning_state=reasoning_state,
                protocol="openai_responses",
                model_id=model.model_id,
                finish_reason=finish_reason,
                usage=usage,
            ),
        )

    async def _consume_openai_compatible_sse(
        self, model: ResolvedModel, resp: httpx.Response
    ) -> AsyncIterator[GatewayEvent]:
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        seen_reasoning_field = False
        tool_call_acc: dict[int, dict[str, str]] = {}
        finish_reason: Optional[str] = None
        usage: dict[str, Any] = {}

        async for _sse_event, payload in self._iter_sse_json(resp):
            if isinstance(payload.get("usage"), dict):
                usage = payload["usage"]
            choices = payload.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue

            rc = delta.get("reasoning_content")
            if rc is None:
                rc = delta.get("reasoning")
            if rc is not None:
                seen_reasoning_field = True
                rc_str = str(rc)
                if rc_str:
                    reasoning_parts.append(rc_str)
                    yield GatewayEvent(type="reasoning_delta", delta=rc_str)

            content = delta.get("content")
            if isinstance(content, str) and content:
                text_parts.append(content)
                yield GatewayEvent(type="text_delta", delta=content)

            tc_deltas = delta.get("tool_calls")
            if isinstance(tc_deltas, list):
                for tc_delta in tc_deltas:
                    if not isinstance(tc_delta, dict):
                        continue
                    idx = int(tc_delta.get("index", 0))
                    slot = tool_call_acc.setdefault(
                        idx, {"id": "", "name": "", "arguments": ""}
                    )
                    if tc_delta.get("id"):
                        slot["id"] = str(tc_delta["id"])
                    fn = tc_delta.get("function")
                    if isinstance(fn, dict):
                        if fn.get("name"):
                            slot["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            slot["arguments"] += str(fn["arguments"])

        tool_calls: list[ToolCallItem] = []
        for idx in sorted(tool_call_acc):
            slot = tool_call_acc[idx]
            if not slot["name"]:
                continue
            call_id = slot["id"] or f"call_{uuid.uuid4().hex[:10]}"
            raw_args = slot["arguments"]
            tc = ToolCallItem(
                id=call_id,
                name=slot["name"],
                arguments=_safe_json_loads(raw_args),
                raw_arguments=raw_args,
            )
            tool_calls.append(tc)
            yield GatewayEvent(type="tool_call", tool_call=tc)

        full_reasoning = "".join(reasoning_parts)
        reasoning_state: Optional[ReasoningState] = None
        if seen_reasoning_field or full_reasoning:
            reasoning_state = ReasoningState(
                protocol="openai_compatible",
                model_id=model.model_id,
                reasoning_content=full_reasoning,
            )

        yield GatewayEvent(
            type="done",
            result=GatewayTurnResult(
                text="".join(text_parts),
                reasoning_text=full_reasoning,
                tool_calls=tool_calls,
                reasoning_state=reasoning_state,
                protocol="openai_compatible",
                model_id=model.model_id,
                finish_reason=finish_reason,
                usage=usage,
            ),
        )

    async def _consume_anthropic_sse(
        self, model: ResolvedModel, resp: httpx.Response
    ) -> AsyncIterator[GatewayEvent]:
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        active_blocks: dict[int, dict[str, Any]] = {}
        anthropic_reasoning_blocks: list[dict[str, Any]] = []
        tool_calls: list[ToolCallItem] = []
        finish_reason: Optional[str] = None
        usage: dict[str, Any] = {}

        async for sse_event, payload in self._iter_sse_json(resp):
            ev_type = str(payload.get("type") or sse_event or "")

            if ev_type == "error":
                err = payload.get("error") or {}
                msg = err.get("message") if isinstance(err, dict) else str(err)
                raise GatewayError(f"Anthropic 返回错误: {msg}")

            if ev_type == "message_start":
                msg_obj = payload.get("message")
                if isinstance(msg_obj, dict) and isinstance(msg_obj.get("usage"), dict):
                    usage.update(msg_obj["usage"])
            elif ev_type == "content_block_start":
                idx = int(payload.get("index", 0))
                cb = payload.get("content_block")
                if isinstance(cb, dict):
                    btype = cb.get("type")
                    if btype == "thinking":
                        active_blocks[idx] = {
                            "type": "thinking",
                            "thinking": str(cb.get("thinking") or ""),
                            "signature": str(cb.get("signature") or ""),
                        }
                    elif btype == "redacted_thinking":
                        active_blocks[idx] = {
                            "type": "redacted_thinking",
                            "data": str(cb.get("data") or ""),
                        }
                    elif btype == "tool_use":
                        active_blocks[idx] = {
                            "type": "tool_use",
                            "id": str(cb.get("id") or f"toolu_{uuid.uuid4().hex[:10]}"),
                            "name": str(cb.get("name") or ""),
                            "raw_json": "",
                            "input": cb.get("input") if isinstance(cb.get("input"), dict) else {},
                        }
                    elif btype == "text":
                        initial_text = str(cb.get("text") or "")
                        active_blocks[idx] = {"type": "text"}
                        if initial_text:
                            text_parts.append(initial_text)
                            yield GatewayEvent(type="text_delta", delta=initial_text)
            elif ev_type == "content_block_delta":
                idx = int(payload.get("index", 0))
                delta = payload.get("delta")
                if not isinstance(delta, dict):
                    continue
                dtype = delta.get("type")
                if dtype == "thinking_delta":
                    chunk = str(delta.get("thinking") or "")
                    if chunk:
                        reasoning_parts.append(chunk)
                        if idx in active_blocks and active_blocks[idx].get("type") == "thinking":
                            active_blocks[idx]["thinking"] += chunk
                        yield GatewayEvent(type="reasoning_delta", delta=chunk)
                elif dtype == "signature_delta":
                    sig = str(delta.get("signature") or "")
                    if sig and idx in active_blocks and active_blocks[idx].get("type") == "thinking":
                        active_blocks[idx]["signature"] += sig
                elif dtype == "text_delta":
                    chunk = str(delta.get("text") or "")
                    if chunk:
                        text_parts.append(chunk)
                        yield GatewayEvent(type="text_delta", delta=chunk)
                elif dtype == "input_json_delta":
                    chunk = str(delta.get("partial_json") or "")
                    if chunk and idx in active_blocks and active_blocks[idx].get("type") == "tool_use":
                        active_blocks[idx]["raw_json"] += chunk
            elif ev_type == "content_block_stop":
                idx = int(payload.get("index", 0))
                blk = active_blocks.pop(idx, None)
                if not blk:
                    continue
                btype = blk.get("type")
                if btype == "thinking":
                    anthropic_reasoning_blocks.append(
                        {
                            "type": "thinking",
                            "thinking": blk["thinking"],
                            "signature": blk["signature"],
                        }
                    )
                elif btype == "redacted_thinking":
                    anthropic_reasoning_blocks.append(
                        {
                            "type": "redacted_thinking",
                            "data": blk["data"],
                        }
                    )
                elif btype == "tool_use":
                    raw_json = str(blk.get("raw_json") or "")
                    args = _safe_json_loads(raw_json) if raw_json.strip() else blk.get("input", {})
                    tc = ToolCallItem(
                        id=str(blk["id"]),
                        name=str(blk["name"]),
                        arguments=args if isinstance(args, dict) else {},
                        raw_arguments=raw_json or None,
                    )
                    tool_calls.append(tc)
                    yield GatewayEvent(type="tool_call", tool_call=tc)
            elif ev_type == "message_delta":
                delta = payload.get("delta")
                if isinstance(delta, dict) and delta.get("stop_reason"):
                    finish_reason = str(delta["stop_reason"])
                if isinstance(payload.get("usage"), dict):
                    usage.update(payload["usage"])

        reasoning_state: Optional[ReasoningState] = None
        if anthropic_reasoning_blocks:
            reasoning_state = ReasoningState(
                protocol="anthropic",
                model_id=model.model_id,
                anthropic_blocks=anthropic_reasoning_blocks,
            )

        yield GatewayEvent(
            type="done",
            result=GatewayTurnResult(
                text="".join(text_parts),
                reasoning_text="".join(reasoning_parts),
                tool_calls=tool_calls,
                reasoning_state=reasoning_state,
                protocol="anthropic",
                model_id=model.model_id,
                finish_reason=finish_reason,
                usage=usage,
            ),
        )

    async def _consume_gemini_sse(
        self, model: ResolvedModel, resp: httpx.Response
    ) -> AsyncIterator[GatewayEvent]:
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        collected_parts: list[dict[str, Any]] = []
        tool_calls: list[ToolCallItem] = []
        finish_reason: Optional[str] = None
        usage: dict[str, Any] = {}

        def _append_gemini_part(raw_part: dict[str, Any]) -> None:
            part = dict(raw_part)
            # Merge adjacent plain text/thought chunks ONLY if neither carries thoughtSignature or functionCall
            if (
                collected_parts
                and "text" in part
                and "functionCall" not in part
                and "thoughtSignature" not in part
                and "functionCall" not in collected_parts[-1]
                and "thoughtSignature" not in collected_parts[-1]
                and "text" in collected_parts[-1]
                and bool(collected_parts[-1].get("thought")) == bool(part.get("thought"))
            ):
                collected_parts[-1]["text"] += str(part["text"])
            else:
                collected_parts.append(part)

        async for _sse_event, payload in self._iter_sse_json(resp):
            if isinstance(payload.get("usageMetadata"), dict):
                usage = payload["usageMetadata"]
            candidates = payload.get("candidates")
            if not isinstance(candidates, list) or not candidates:
                continue
            cand = candidates[0]
            if not isinstance(cand, dict):
                continue
            if cand.get("finishReason"):
                finish_reason = str(cand["finishReason"])
            content = cand.get("content")
            if not isinstance(content, dict):
                continue
            parts = content.get("parts")
            if not isinstance(parts, list):
                continue

            for part in parts:
                if not isinstance(part, dict):
                    continue
                _append_gemini_part(part)

                if part.get("thought") is True and "text" in part:
                    chunk = str(part.get("text") or "")
                    if chunk:
                        reasoning_parts.append(chunk)
                        yield GatewayEvent(type="reasoning_delta", delta=chunk)
                elif "text" in part:
                    chunk = str(part.get("text") or "")
                    if chunk:
                        text_parts.append(chunk)
                        yield GatewayEvent(type="text_delta", delta=chunk)

                fc = part.get("functionCall")
                if isinstance(fc, dict) and fc.get("name"):
                    call_id = str(fc.get("id") or f"gemini_call_{uuid.uuid4().hex[:10]}")
                    args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    tc = ToolCallItem(
                        id=call_id,
                        name=str(fc["name"]),
                        arguments=args,
                        raw_arguments=json.dumps(args, ensure_ascii=False),
                    )
                    tool_calls.append(tc)
                    yield GatewayEvent(type="tool_call", tool_call=tc)

        has_vendor_state = any(
            "thoughtSignature" in p or p.get("thought") is True or "functionCall" in p
            for p in collected_parts
        )
        reasoning_state = (
            ReasoningState(
                protocol="gemini",
                model_id=model.model_id,
                gemini_parts=collected_parts,
            )
            if has_vendor_state
            else None
        )

        yield GatewayEvent(
            type="done",
            result=GatewayTurnResult(
                text="".join(text_parts),
                reasoning_text="".join(reasoning_parts),
                tool_calls=tool_calls,
                reasoning_state=reasoning_state,
                protocol="gemini",
                model_id=model.model_id,
                finish_reason=finish_reason,
                usage=usage,
            ),
        )

    # ------------------------------------------------------------------
    # Non-Streaming Response Parsers (for complete_turn & JSON fallback)
    # ------------------------------------------------------------------
    def _parse_non_stream_response(
        self, model: ResolvedModel, data: dict[str, Any]
    ) -> GatewayTurnResult:
        if model.protocol == "openai_responses":
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            tool_calls: list[ToolCallItem] = []
            raw_out_val = data.get("output")
            raw_out = raw_out_val if isinstance(raw_out_val, list) else []
            output_items = [item for item in raw_out if isinstance(item, dict)]
            for item in output_items:
                itype = item.get("type")
                if itype == "message":
                    for cp in item.get("content") or []:
                        if isinstance(cp, dict) and cp.get("type") == "output_text":
                            text_parts.append(str(cp.get("text") or ""))
                elif itype == "reasoning":
                    for sp in item.get("summary") or []:
                        if isinstance(sp, dict) and sp.get("text"):
                            reasoning_parts.append(str(sp["text"]))
                elif itype == "function_call":
                    raw_args = str(item.get("arguments") or "")
                    tool_calls.append(
                        ToolCallItem(
                            id=str(
                                item.get("call_id")
                                or item.get("id")
                                or f"call_{uuid.uuid4().hex[:10]}"
                            ),
                            name=str(item.get("name") or ""),
                            arguments=_safe_json_loads(raw_args),
                            raw_arguments=raw_args,
                        )
                    )
            if not text_parts and isinstance(data.get("output_text"), str):
                text_parts.append(data["output_text"])
            reasoning_state = (
                ReasoningState(
                    protocol="openai_responses",
                    model_id=model.model_id,
                    openai_response_output=output_items,
                    openai_response_id=str(data.get("id") or "") or None,
                )
                if output_items
                else None
            )
            return GatewayTurnResult(
                text="".join(text_parts),
                reasoning_text="".join(reasoning_parts),
                tool_calls=tool_calls,
                reasoning_state=reasoning_state,
                protocol="openai_responses",
                model_id=model.model_id,
                finish_reason=str(data.get("status") or "") or None,
                usage=data.get("usage") if isinstance(data.get("usage"), dict) else {},
            )

        if model.protocol == "openai_compatible":
            choices = data.get("choices") if isinstance(data.get("choices"), list) else []
            choice = choices[0] if choices and isinstance(choices[0], dict) else {}
            msg = choice.get("message") if isinstance(choice.get("message"), dict) else {}
            text = str(msg.get("content") or "")
            rc = msg.get("reasoning_content")
            if rc is None:
                rc = msg.get("reasoning")
            reasoning_text = str(rc) if rc is not None else ""
            tool_calls = []
            for tc_raw in msg.get("tool_calls") or []:
                if not isinstance(tc_raw, dict):
                    continue
                fn = tc_raw.get("function") if isinstance(tc_raw.get("function"), dict) else {}
                raw_args = str(fn.get("arguments") or "")
                tool_calls.append(
                    ToolCallItem(
                        id=str(tc_raw.get("id") or f"call_{uuid.uuid4().hex[:10]}"),
                        name=str(fn.get("name") or ""),
                        arguments=_safe_json_loads(raw_args),
                        raw_arguments=raw_args,
                    )
                )
            reasoning_state = (
                ReasoningState(
                    protocol="openai_compatible",
                    model_id=model.model_id,
                    reasoning_content=reasoning_text,
                )
                if rc is not None
                else None
            )
            return GatewayTurnResult(
                text=text,
                reasoning_text=reasoning_text,
                tool_calls=tool_calls,
                reasoning_state=reasoning_state,
                protocol="openai_compatible",
                model_id=model.model_id,
                finish_reason=str(choice.get("finish_reason") or "") or None,
                usage=data.get("usage") if isinstance(data.get("usage"), dict) else {},
            )

        if model.protocol == "anthropic":
            raw_blocks_val = data.get("content")
            blocks = raw_blocks_val if isinstance(raw_blocks_val, list) else []
            text_parts = []
            reasoning_parts = []
            anthropic_blocks: list[dict[str, Any]] = []
            tool_calls = []
            for blk in blocks:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "thinking":
                    reasoning_parts.append(str(blk.get("thinking") or ""))
                    anthropic_blocks.append(dict(blk))
                elif btype == "redacted_thinking":
                    anthropic_blocks.append(dict(blk))
                elif btype == "text":
                    text_parts.append(str(blk.get("text") or ""))
                elif btype == "tool_use":
                    args = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                    tool_calls.append(
                        ToolCallItem(
                            id=str(blk.get("id") or f"toolu_{uuid.uuid4().hex[:10]}"),
                            name=str(blk.get("name") or ""),
                            arguments=args,
                            raw_arguments=json.dumps(args, ensure_ascii=False),
                        )
                    )
            reasoning_state = (
                ReasoningState(
                    protocol="anthropic",
                    model_id=model.model_id,
                    anthropic_blocks=anthropic_blocks,
                )
                if anthropic_blocks
                else None
            )
            return GatewayTurnResult(
                text="\n".join(text_parts) if len(text_parts) > 1 else "".join(text_parts),
                reasoning_text="".join(reasoning_parts),
                tool_calls=tool_calls,
                reasoning_state=reasoning_state,
                protocol="anthropic",
                model_id=model.model_id,
                finish_reason=str(data.get("stop_reason") or "") or None,
                usage=data.get("usage") if isinstance(data.get("usage"), dict) else {},
            )

        if model.protocol == "gemini":
            candidates = data.get("candidates") if isinstance(data.get("candidates"), list) else []
            cand = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
            content = cand.get("content") if isinstance(cand.get("content"), dict) else {}
            raw_parts_val = content.get("parts")
            parts = raw_parts_val if isinstance(raw_parts_val, list) else []
            text_parts = []
            reasoning_parts = []
            tool_calls = []
            raw_parts = [dict(p) for p in parts if isinstance(p, dict)]
            for part in raw_parts:
                if part.get("thought") is True and "text" in part:
                    reasoning_parts.append(str(part.get("text") or ""))
                elif "text" in part:
                    text_parts.append(str(part.get("text") or ""))
                fc = part.get("functionCall")
                if isinstance(fc, dict) and fc.get("name"):
                    args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    tool_calls.append(
                        ToolCallItem(
                            id=str(fc.get("id") or f"gemini_call_{uuid.uuid4().hex[:10]}"),
                            name=str(fc["name"]),
                            arguments=args,
                            raw_arguments=json.dumps(args, ensure_ascii=False),
                        )
                    )
            has_state = any(
                "thoughtSignature" in p or p.get("thought") is True or "functionCall" in p
                for p in raw_parts
            )
            reasoning_state = (
                ReasoningState(
                    protocol="gemini",
                    model_id=model.model_id,
                    gemini_parts=raw_parts,
                )
                if has_state
                else None
            )
            return GatewayTurnResult(
                text="".join(text_parts),
                reasoning_text="".join(reasoning_parts),
                tool_calls=tool_calls,
                reasoning_state=reasoning_state,
                protocol="gemini",
                model_id=model.model_id,
                finish_reason=str(cand.get("finishReason") or "") or None,
                usage=(
                    data.get("usageMetadata")
                    if isinstance(data.get("usageMetadata"), dict)
                    else {}
                ),
            )

        raise GatewayError(f"不支持的模型协议: {model.protocol}")

    # ------------------------------------------------------------------
    # Admin Helpers: Fetch Model List & Test Connectivity + Tool Calling
    # ------------------------------------------------------------------
    async def fetch_models(
        self,
        protocol: ProtocolType,
        base_url: str,
        api_key: str,
        *,
        timeout_seconds: float = 20.0,
    ) -> list[FetchedModelInfo]:
        """Fetch available models from the upstream provider's native list endpoint."""
        normalized_url = validate_provider_base_url(
            base_url, protocol, resolve_dns=(self._http_client is None)
        )
        if protocol in ("openai_responses", "openai_compatible"):
            url = _build_openai_endpoint(normalized_url, "models")
            headers = {"Authorization": f"Bearer {api_key}"}
        elif protocol == "anthropic":
            url = _build_anthropic_endpoint(normalized_url, "models")
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            }
        elif protocol == "gemini":
            url = _build_gemini_endpoint(normalized_url, "models")
            headers = {"x-goog-api-key": api_key}
        else:
            raise GatewayError(f"不支持的模型协议: {protocol}")

        async with self._client_ctx(timeout_seconds) as client:
            try:
                resp = await client.get(url, headers=headers)
            except httpx.HTTPError as exc:
                raise GatewayError(f"拉取模型列表失败: {type(exc).__name__}") from exc
            if resp.status_code >= 400:
                raise _format_http_error(resp)
            data = resp.json()

        results: list[FetchedModelInfo] = []
        seen: set[str] = set()

        if protocol == "gemini":
            items = data.get("models") if isinstance(data, dict) else []
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                methods = item.get("supportedGenerationMethods")
                if isinstance(methods, list) and "generateContent" not in methods:
                    continue
                raw_name = str(item.get("name") or "").strip()
                mid = raw_name.removeprefix("models/")
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                label = str(item.get("displayName") or mid).strip()
                st, sv = infer_model_capabilities(mid, protocol)
                results.append(
                    FetchedModelInfo(
                        id=mid,
                        label=label,
                        supports_thinking=st,
                        supports_vision=sv,
                        thinking_levels=infer_model_thinking_levels(mid, protocol, st),
                    )
                )
        else:
            items = data.get("data") if isinstance(data, dict) else []
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or "").strip()
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                label = str(item.get("display_name") or item.get("name") or mid).strip()
                st, sv = infer_model_capabilities(mid, protocol)
                results.append(
                    FetchedModelInfo(
                        id=mid,
                        label=label,
                        supports_thinking=st,
                        supports_vision=sv,
                        thinking_levels=infer_model_thinking_levels(mid, protocol, st),
                    )
                )

        results.sort(key=lambda m: m.id.lower())
        return results

    async def test_connection_and_tools(
        self,
        protocol: ProtocolType,
        base_url: str,
        api_key: str,
        model_id: str,
        *,
        supports_thinking: bool = False,
        timeout_seconds: float = 30.0,
    ) -> ProviderTestResult:
        """Probe provider connectivity and native tool calling in a single lightweight turn."""
        t0 = time.monotonic()
        try:
            normalized_url = validate_provider_base_url(
                base_url, protocol, resolve_dns=(self._http_client is None)
            )
            resolved = ResolvedModel(
                provider_id="probe",
                provider_label="probe",
                protocol=protocol,
                base_url=normalized_url,
                api_key=api_key,
                model_id=model_id.strip(),
                model_label=model_id.strip(),
                supports_thinking=supports_thinking,
                supports_vision=False,
                timeout_seconds=timeout_seconds,
            )
            probe_tool = ToolDefinition(
                name="ping_lawteam",
                description="Connectivity and tool-calling verification tool.",
                parameters={
                    "type": "object",
                    "properties": {
                        "message": {
                            "type": "string",
                            "description": "Short confirmation word such as ok",
                        }
                    },
                    "required": ["message"],
                },
            )
            result = await self.complete_turn(
                resolved,
                [
                    UnifiedMessage(
                        role="user",
                        content="请调用 ping_lawteam 工具并传入 message='ok'；如不支持工具调用请回复 OK。",
                    )
                ],
                system_prompt="你正在接受连接与工具调用连通性测试。",
                tools=[probe_tool],
                thinking_level="auto",
                max_tokens=256,
            )
            latency_ms = int((time.monotonic() - t0) * 1000)
            tool_ok = any(tc.name == "ping_lawteam" for tc in result.tool_calls)
            preview = (
                "连通成功，原生工具调用正常"
                if tool_ok
                else (result.text.strip()[:120] or "连通成功（未触发工具调用）")
            )
            return ProviderTestResult(
                ok=True,
                latency_ms=latency_ms,
                chat_ok=True,
                tool_calling_ok=tool_ok,
                reply_preview=preview,
                error=None,
            )
        except Exception as exc:  # noqa: BLE001
            latency_ms = int((time.monotonic() - t0) * 1000)
            return ProviderTestResult(
                ok=False,
                latency_ms=latency_ms,
                chat_ok=False,
                tool_calling_ok=False,
                reply_preview="",
                error=str(exc)[:300],
            )
