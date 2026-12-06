"""Unit tests for local-first OCR with vision-LLM fallback (100% mocked, zero real API calls)."""

from __future__ import annotations

from typing import Any

import pytest
from sqlmodel import Session, select

from app.agent.config_service import resolve_vision_model, update_agent_config
from app.agent.gateway import AgentLLMGateway
from app.agent.schemas import (
    GatewayTurnResult,
    ModelConfig,
    ProviderConfigInput,
)
from app.config import get_settings
from app.database import engine
from app.models.entities import AgentConfig
from app.services import ocr_service
from app.services.ocr_service import is_local_ocr_usable, ocr_images_local_first


@pytest.fixture
def clean_agent_config_and_env(monkeypatch: pytest.MonkeyPatch):
    """Isolate AgentConfig DB row and ensure .env LLM fallback is off unless explicitly enabled."""
    monkeypatch.setenv("LLM_PROVIDER", "none")
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("LLM_MODEL", "")
    get_settings.cache_clear()

    with Session(engine) as session:
        for row in session.exec(select(AgentConfig)).all():
            session.delete(row)
        session.commit()

    yield

    with Session(engine) as session:
        for row in session.exec(select(AgentConfig)).all():
            session.delete(row)
        session.commit()
    get_settings.cache_clear()


def test_is_local_ocr_usable_thresholds() -> None:
    # Clear legal document text -> usable
    assert is_local_ocr_usable("上海市浦东新区人民法院\n传票\n（2026）沪0115民初1001号") is True
    # Empty / whitespace -> unusable
    assert is_local_ocr_usable("") is False
    assert is_local_ocr_usable("   \n\t  ") is False
    # Too few valid characters (< 15) -> unusable
    assert is_local_ocr_usable("手写收据一二三") is False
    # >= 15 valid chars, but heavy symbol/garbled noise (valid ratio < 0.45) -> unusable
    garbled = "@@@###$$$%%%^^^&&&***(((中文测试一二三四五六七八九十甲乙)))~~~!!!@@@###$$$%%%"
    assert is_local_ocr_usable(garbled) is False


def test_resolve_vision_model_respects_switches_and_vision_flag(
    clean_agent_config_and_env: None,
) -> None:
    with Session(engine) as session:
        update_agent_config(
            session,
            assistant_enabled=False,
            proactive_enabled=False,
            default_model_id="text-only-model",
            providers=[
                ProviderConfigInput(
                    id="prov-ocr",
                    label="多模型测试",
                    protocol="openai_compatible",
                    base_url="https://api.example.com/v1",
                    api_key="sk-vision-test-key",
                    models=[
                        ModelConfig(
                            id="text-only-model",
                            label="纯文本模型",
                            supports_thinking=False,
                            supports_vision=False,
                        ),
                        ModelConfig(
                            id="vision-backup-model",
                            label="识图兜底模型",
                            supports_thinking=False,
                            supports_vision=True,
                        ),
                        ModelConfig(
                            id="vision-preferred-model",
                            label="指定识图模型",
                            supports_thinking=True,
                            supports_vision=True,
                        ),
                    ],
                )
            ],
        )

        # Both AI switches OFF -> must return None when require_ai_enabled=True
        assert resolve_vision_model(session, require_ai_enabled=True) is None

        # Turn on proactive_enabled -> skips non-vision default and picks first vision model
        update_agent_config(session, proactive_enabled=True)
        picked = resolve_vision_model(session, require_ai_enabled=True)
        assert picked is not None
        assert picked.model_id == "vision-backup-model"
        assert picked.supports_vision is True

        # Preferred vision model takes priority
        preferred = resolve_vision_model(
            session,
            preferred_model_id="vision-preferred-model",
            require_ai_enabled=True,
        )
        assert preferred is not None
        assert preferred.model_id == "vision-preferred-model"

        # Preferred non-vision model is never returned; falls back to first vision model
        fallback = resolve_vision_model(
            session,
            preferred_model_id="text-only-model",
            require_ai_enabled=True,
        )
        assert fallback is not None
        assert fallback.model_id == "vision-backup-model"

        # If ONLY non-vision models are configured -> returns None
        update_agent_config(
            session,
            assistant_enabled=True,
            providers=[
                ProviderConfigInput(
                    id="prov-text-only",
                    label="纯文本服务商",
                    protocol="openai_compatible",
                    base_url="https://api.example.com/v1",
                    api_key="sk-text-only-key",
                    models=[
                        ModelConfig(
                            id="only-text",
                            label="仅文本",
                            supports_vision=False,
                        )
                    ],
                )
            ],
        )
        assert resolve_vision_model(session, require_ai_enabled=True) is None


@pytest.mark.asyncio
async def test_ocr_local_first_clear_text_makes_zero_vlm_calls(
    clean_agent_config_and_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vlm_calls = 0

    async def fake_complete_turn(*args: Any, **kwargs: Any) -> GatewayTurnResult:
        nonlocal vlm_calls
        vlm_calls += 1
        return GatewayTurnResult(
            text="不应被调用",
            protocol="openai_compatible",
            model_id="vision-model",
        )

    with Session(engine) as session:
        update_agent_config(
            session,
            assistant_enabled=True,
            providers=[
                ProviderConfigInput(
                    id="prov-v",
                    label="识图服务",
                    protocol="openai_compatible",
                    base_url="https://api.example.com/v1",
                    api_key="sk-vision",
                    models=[ModelConfig(id="vision-model", label="识图", supports_vision=True)],
                )
            ],
        )

    clear_text = "上海市黄浦区人民法院\n民事裁定书\n（2026）沪0101民初8888号\n裁定准许原告撤诉。"
    monkeypatch.setattr(
        ocr_service,
        "_run_local_ocr_on_images",
        lambda imgs: (clear_text, "mac_vision"),
    )
    monkeypatch.setattr(AgentLLMGateway, "complete_turn", fake_complete_turn)

    text, source = await ocr_images_local_first([b"\x89PNG\r\n\x1a\nfake"])
    assert source == "mac_vision"
    assert text == clear_text
    assert vlm_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "poor_local_output",
    [
        ("", "none"),
        ("模糊字", "rapidocr"),
        ("@@@###$$$%%%^^^&&&***手写收条一二三四五六七八九十甲乙!!!@@@###$$$%%%", "rapidocr"),
    ],
)
async def test_ocr_poor_local_quality_falls_back_to_db_vision_model(
    poor_local_output: tuple[str, str],
    clean_agent_config_and_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called_models: list[str] = []

    async def fake_complete_turn(
        self: AgentLLMGateway,
        model: Any,
        messages: Any,
        **kwargs: Any,
    ) -> GatewayTurnResult:
        called_models.append(model.model_id)
        return GatewayTurnResult(
            text="上海市徐汇区人民法院\n手写收条\n今收到当事人补充证据原件三份，共人民币伍万元整。",
            protocol=model.protocol,
            model_id=model.model_id,
        )

    with Session(engine) as session:
        update_agent_config(
            session,
            assistant_enabled=True,
            default_model_id="deepseek-vision",
            providers=[
                ProviderConfigInput(
                    id="prov-v",
                    label="识图服务",
                    protocol="openai_compatible",
                    base_url="https://api.example.com/v1",
                    api_key="sk-vision-key",
                    models=[
                        ModelConfig(
                            id="deepseek-vision",
                            label="识图模型",
                            supports_vision=True,
                        )
                    ],
                )
            ],
        )

    monkeypatch.setattr(ocr_service, "_run_local_ocr_on_images", lambda imgs: poor_local_output)
    monkeypatch.setattr(AgentLLMGateway, "complete_turn", fake_complete_turn)

    text, source = await ocr_images_local_first([b"\x89PNG\r\n\x1a\nfake"])
    assert source == "vlm"
    assert "手写收条" in text
    assert called_models == ["deepseek-vision"]


@pytest.mark.asyncio
async def test_ocr_never_calls_non_vision_model_or_when_switches_off(
    clean_agent_config_and_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vlm_calls = 0

    async def fake_complete_turn(*args: Any, **kwargs: Any) -> GatewayTurnResult:
        nonlocal vlm_calls
        vlm_calls += 1
        return GatewayTurnResult(
            text="不应调用",
            protocol="openai_compatible",
            model_id="x",
        )

    monkeypatch.setattr(ocr_service, "_run_local_ocr_on_images", lambda imgs: ("残余短字", "rapidocr"))
    monkeypatch.setattr(AgentLLMGateway, "complete_turn", fake_complete_turn)

    # Case A: only non-vision model configured with switches ON -> must NOT call VLM
    with Session(engine) as session:
        update_agent_config(
            session,
            assistant_enabled=True,
            proactive_enabled=True,
            providers=[
                ProviderConfigInput(
                    id="prov-novis",
                    label="无识图",
                    protocol="openai_compatible",
                    base_url="https://api.example.com/v1",
                    api_key="sk-novis",
                    models=[ModelConfig(id="no-vision", label="无识图模型", supports_vision=False)],
                )
            ],
        )

    text_a, src_a = await ocr_images_local_first([b"\x89PNG\r\n\x1a\nfake"])
    assert vlm_calls == 0
    assert text_a == "残余短字"
    assert src_a == "rapidocr"

    # Case B: vision model configured, but BOTH switches OFF -> must NOT call DB model
    with Session(engine) as session:
        update_agent_config(
            session,
            assistant_enabled=False,
            proactive_enabled=False,
            providers=[
                ProviderConfigInput(
                    id="prov-vis-off",
                    label="关闭开关",
                    protocol="openai_compatible",
                    base_url="https://api.example.com/v1",
                    api_key="sk-vis-off",
                    models=[ModelConfig(id="vis-off", label="识图模型", supports_vision=True)],
                )
            ],
        )

    text_b, src_b = await ocr_images_local_first([b"\x89PNG\r\n\x1a\nfake"])
    assert vlm_calls == 0
    assert text_b == "残余短字"
    assert src_b == "rapidocr"


@pytest.mark.asyncio
async def test_ocr_vlm_exception_degrades_gracefully_to_local_residual(
    clean_agent_config_and_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing_complete_turn(*args: Any, **kwargs: Any) -> GatewayTurnResult:
        raise RuntimeError("Upstream 503 timeout")

    with Session(engine) as session:
        update_agent_config(
            session,
            assistant_enabled=True,
            providers=[
                ProviderConfigInput(
                    id="prov-err",
                    label="异常服务",
                    protocol="openai_compatible",
                    base_url="https://api.example.com/v1",
                    api_key="sk-err",
                    models=[ModelConfig(id="vis-err", label="识图", supports_vision=True)],
                )
            ],
        )

    monkeypatch.setattr(
        ocr_service,
        "_run_local_ocr_on_images",
        lambda imgs: ("残余手写字样", "rapidocr"),
    )
    monkeypatch.setattr(AgentLLMGateway, "complete_turn", failing_complete_turn)

    text, source = await ocr_images_local_first([b"\x89PNG\r\n\x1a\nfake"])
    assert text == "残余手写字样"
    assert source == "rapidocr"
