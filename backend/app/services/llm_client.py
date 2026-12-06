"""Universal LLM extraction client integrated with AgentLLMGateway.

Iron Rule #1: This client may ONLY be used as an optional fallback for structured
factual extraction or verbatim OCR transcription.
It MUST NEVER compute statutory deadlines or write to the database.
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any, Optional

from sqlmodel import Session

from app.agent.config_service import (
    DEFAULT_BASE_URLS,
    infer_model_capabilities,
    resolve_model,
)
from app.agent.gateway import AgentLLMGateway
from app.agent.schemas import (
    ImageAttachment,
    ProtocolType,
    ResolvedModel,
    UnifiedMessage,
)
from app.config import Settings, get_settings

logger = logging.getLogger(__name__)


def _extract_images_and_text_from_openai_content(
    user_content: Any,
) -> tuple[str, list[ImageAttachment]]:
    if isinstance(user_content, str):
        return user_content, []
    text_parts: list[str] = []
    images: list[ImageAttachment] = []
    if isinstance(user_content, list):
        for part in user_content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                text_parts.append(str(part.get("text") or ""))
            elif ptype == "image_url":
                img_obj = part.get("image_url")
                url = str(img_obj.get("url") or "") if isinstance(img_obj, dict) else ""
                if url.startswith("data:") and ";base64," in url:
                    header, b64 = url.split(";base64,", 1)
                    media_type = header[5:] or "image/png"
                    images.append(ImageAttachment(media_type=media_type, data_base64=b64))
    return "\n".join(text_parts), images


def _extract_images_and_text_from_anthropic_content(
    user_content: Any,
) -> tuple[str, list[ImageAttachment]]:
    if isinstance(user_content, str):
        return user_content, []
    text_parts: list[str] = []
    images: list[ImageAttachment] = []
    if isinstance(user_content, list):
        for part in user_content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                text_parts.append(str(part.get("text") or ""))
            elif ptype == "image":
                src = part.get("source")
                if isinstance(src, dict) and src.get("data"):
                    images.append(
                        ImageAttachment(
                            media_type=str(src.get("media_type") or "image/png"),
                            data_base64=str(src["data"]),
                        )
                    )
    return "\n".join(text_parts), images


class UniversalLLMClient:
    """Thin async client backed by AgentLLMGateway while preserving legacy .env compatibility."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        *,
        session: Optional[Session] = None,
        resolved_model: Optional[ResolvedModel] = None,
        gateway: Optional[AgentLLMGateway] = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._session = session
        self._resolved_model = resolved_model
        self._gateway = gateway or AgentLLMGateway()

    def _get_resolved_model(self, model_id: Optional[str] = None) -> Optional[ResolvedModel]:
        if self._resolved_model is not None:
            return self._resolved_model
        if self._session is not None:
            resolved = resolve_model(self._session, model_id=model_id, settings=self.settings)
            if resolved is not None:
                return resolved
        return None

    @property
    def is_enabled(self) -> bool:
        if self._resolved_model is not None:
            return bool(self._resolved_model.api_key and self._resolved_model.model_id)
        if self._session is not None and self._get_resolved_model() is not None:
            return True
        return (
            self.settings.llm_provider != "none"
            and bool(self.settings.llm_api_key.strip())
            and bool(self.settings.llm_model.strip())
        )

    async def extract_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
        max_tokens: int = 1024,
    ) -> Optional[dict[str, Any]]:
        """Invoke configured LLM provider and parse a JSON object response."""
        raw_text = await self._dispatch_prompt(
            system_prompt=system_prompt,
            openai_user_content=user_prompt,
            anthropic_user_content=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if not raw_text:
            return None
        return self._parse_json_block(raw_text)

    async def transcribe_images(
        self,
        images_png: list[bytes],
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.0,
        max_tokens: int = 2400,
    ) -> Optional[str]:
        """Transcribe verbatim text from rendered PDF/image bytes via multimodal LLM."""
        if not images_png or not self.is_enabled:
            return None

        openai_content: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        anthropic_content: list[dict[str, Any]] = []
        for img_bytes in images_png:
            b64 = base64.b64encode(img_bytes).decode("ascii")
            openai_content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{b64}"},
                }
            )
            anthropic_content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": b64,
                    },
                }
            )
        anthropic_content.append({"type": "text", "text": user_prompt})

        raw_text = await self._dispatch_prompt(
            system_prompt=system_prompt,
            openai_user_content=openai_content,
            anthropic_user_content=anthropic_content,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if not raw_text:
            return None
        return self._strip_code_fences(raw_text)

    async def _dispatch_prompt(
        self,
        *,
        system_prompt: str,
        openai_user_content: Any,
        anthropic_user_content: Any,
        temperature: float,
        max_tokens: int,
    ) -> Optional[str]:
        if not self.is_enabled:
            return None
        resolved = self._get_resolved_model()
        if resolved is not None:
            try:
                text, images = _extract_images_and_text_from_openai_content(openai_user_content)
                res = await self._gateway.complete_turn(
                    resolved,
                    [UnifiedMessage(role="user", content=text, images=images)],
                    system_prompt=system_prompt,
                    thinking_level="auto",
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
                return res.text
            except Exception as exc:  # noqa: BLE001
                logger.warning("LLM gateway fallback failed (%s): %s", resolved.protocol, exc)
                return None

        provider = self.settings.llm_provider
        try:
            if provider == "openai_compatible":
                return await self._call_openai_compatible(
                    system_prompt=system_prompt,
                    user_content=openai_user_content,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
            if provider == "anthropic":
                return await self._call_anthropic(
                    system_prompt=system_prompt,
                    user_content=anthropic_user_content,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("LLM extraction fallback failed (%s): %s", provider, exc)
            return None

    def _build_env_resolved_model(self, protocol: ProtocolType) -> ResolvedModel:
        base_url = (self.settings.llm_base_url or DEFAULT_BASE_URLS[protocol]).rstrip("/")
        model_id = self.settings.llm_model.strip()
        supports_thinking, supports_vision = infer_model_capabilities(model_id, protocol)
        return ResolvedModel(
            provider_id="env-default",
            provider_label="环境变量默认模型",
            protocol=protocol,
            base_url=base_url,
            api_key=self.settings.llm_api_key,
            model_id=model_id,
            model_label=model_id,
            supports_thinking=supports_thinking,
            supports_vision=supports_vision,
            timeout_seconds=float(self.settings.llm_timeout_seconds),
        )

    async def _call_openai_compatible(
        self,
        system_prompt: str,
        user_content: Any,
        temperature: float,
        max_tokens: int,
    ) -> str:
        resolved = self._build_env_resolved_model("openai_compatible")
        text, images = _extract_images_and_text_from_openai_content(user_content)
        result = await self._gateway.complete_turn(
            resolved,
            [UnifiedMessage(role="user", content=text, images=images)],
            system_prompt=system_prompt,
            thinking_level="auto",
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return result.text

    async def _call_anthropic(
        self,
        system_prompt: str,
        user_content: Any,
        temperature: float,
        max_tokens: int,
    ) -> str:
        resolved = self._build_env_resolved_model("anthropic")
        text, images = _extract_images_and_text_from_anthropic_content(user_content)
        result = await self._gateway.complete_turn(
            resolved,
            [UnifiedMessage(role="user", content=text, images=images)],
            system_prompt=system_prompt,
            thinking_level="auto",
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return result.text

    @staticmethod
    def _strip_code_fences(raw_text: str) -> str:
        text = raw_text.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        return text

    @classmethod
    def _parse_json_block(cls, raw_text: str) -> Optional[dict[str, Any]]:
        text = cls._strip_code_fences(raw_text)
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            start = text.find("{")
            end = text.rfind("}")
            if start != -1 and end > start:
                try:
                    parsed = json.loads(text[start : end + 1])
                    return parsed if isinstance(parsed, dict) else None
                except json.JSONDecodeError:
                    return None
            return None
