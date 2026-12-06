"""Comprehensive unit and integration tests for Agent data layer, crypto, config, and 4-protocol LLM gateway."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from sqlmodel import Session, select

from app.agent.config_service import (
    coerce_thinking_level_for_model,
    get_agent_config,
    infer_model_thinking_levels,
    resolve_model,
    resolve_provider_credentials,
    serialize_admin_config,
    serialize_public_status,
    update_agent_config,
    validate_provider_base_url,
)
from app.agent.crypto import (
    ApiKeyCryptoError,
    decrypt_api_key,
    encrypt_api_key,
    is_encrypted_api_key,
    mask_api_key,
)
from app.agent.gateway import AgentLLMGateway, GatewayError
from app.agent.schemas import (
    ModelConfig,
    ProtocolType,
    ProviderConfigInput,
    ReasoningState,
    ResolvedModel,
    ToolCallItem,
    ToolDefinition,
    UnifiedMessage,
    normalize_thinking_level,
)
from app.api.cases import _delete_cases_cascade
from app.config import Settings
from app.database import engine
from app.models.entities import (
    AgentConfig,
    AgentMessage,
    AgentProposal,
    AgentSession,
    AuditLog,
    Case,
    CaseCategory,
    CaseVisibility,
    SystemRole,
    User,
)
from app.services.llm_client import UniversalLLMClient


def _make_resolved(
    protocol: ProtocolType,
    *,
    model_id: str,
    supports_thinking: bool = True,
    base_url: str = "",
) -> ResolvedModel:
    urls: dict[ProtocolType, str] = {
        "openai_responses": "https://api.openai.com/v1",
        "openai_compatible": "https://api.deepseek.com/v1",
        "anthropic": "https://api.anthropic.com",
        "gemini": "https://generativelanguage.googleapis.com",
    }
    return ResolvedModel(
        provider_id=f"prov-{protocol}",
        provider_label=f"Provider {protocol}",
        protocol=protocol,
        base_url=base_url or urls[protocol],
        api_key="sk-secret-unit-test-key",
        model_id=model_id,
        model_label=model_id,
        supports_thinking=supports_thinking,
        supports_vision=True,
        timeout_seconds=30.0,
    )


SAMPLE_TOOL = ToolDefinition(
    name="search_cases",
    description="Search accessible legal cases",
    parameters={
        "type": "object",
        "properties": {"keyword": {"type": "string"}},
        "required": ["keyword"],
        "additionalProperties": False,
    },
)


# ---------------------------------------------------------------------------
# 1. Crypto & URL SSRF Tests
# ---------------------------------------------------------------------------
def test_api_key_fernet_roundtrip_and_isolation() -> None:
    s1 = Settings(jwt_secret_key="super-secret-key-alpha-1234567890")
    s2 = Settings(jwt_secret_key="different-secret-key-beta-9876543210")

    plaintext = "sk-ant-api03-live-secret-token-998877"
    cipher = encrypt_api_key(plaintext, settings=s1)
    assert is_encrypted_api_key(cipher)
    assert plaintext not in cipher
    assert decrypt_api_key(cipher, settings=s1) == plaintext

    with pytest.raises(ApiKeyCryptoError):
        decrypt_api_key(cipher, settings=s2)

    with pytest.raises(ApiKeyCryptoError):
        decrypt_api_key("enc:v1:not-a-valid-fernet-token", settings=s1)

    assert mask_api_key(plaintext) == "sk-a****8877"
    assert mask_api_key("short") == "****"
    assert mask_api_key("") == ""


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://169.254.170.2/v2/credentials",
        "http://100.100.100.200/latest/meta-data",
        "http://metadata.google.internal/computeMetadata/v1",
        "ftp://api.openai.com/v1",
        "https://user:pass@api.openai.com/v1",
    ],
)
def test_validate_provider_base_url_blocks_metadata_ssrf(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_provider_base_url(bad_url, "openai_compatible", resolve_dns=False)


# ---------------------------------------------------------------------------
# 2. Config Service (DB encryption, key preservation, .env fallback, masking)
# ---------------------------------------------------------------------------
def test_config_service_encryption_key_preservation_and_env_fallback() -> None:
    env_settings = Settings(
        jwt_secret_key="unit-test-secret-for-agent-config-1234",
        llm_provider="openai_compatible",
        llm_base_url="https://api.deepseek.com/v1",
        llm_api_key="sk-env-fallback-9999",
        llm_model="deepseek-reasoner",
    )

    with Session(engine) as session:
        # Clean existing agent_config rows for isolated assertion
        for existing in session.exec(select(AgentConfig)).all():
            session.delete(existing)
        session.commit()

        # .env fallback works when table is empty
        fallback_cfg = get_agent_config(session, settings=env_settings)
        assert fallback_cfg.id is None
        assert fallback_cfg.assistant_enabled is False
        assert fallback_cfg.proactive_enabled is False
        resolved_env = resolve_model(session, settings=env_settings)
        assert resolved_env is not None
        assert resolved_env.model_id == "deepseek-reasoner"
        assert resolved_env.api_key == "sk-env-fallback-9999"
        assert resolved_env.supports_thinking is True

        # Persist admin config with plaintext key -> stored encrypted
        saved = update_agent_config(
            session,
            assistant_enabled=True,
            proactive_enabled=False,
            default_model_id="claude-sonnet-4-6",
            providers=[
                ProviderConfigInput(
                    id="anthropic-main",
                    label="Anthropic 官方",
                    protocol="anthropic",
                    base_url="https://api.anthropic.com",
                    api_key="sk-ant-real-secret-1234",
                    models=[
                        ModelConfig(
                            id="claude-sonnet-4-6",
                            label="Claude Sonnet 4.6",
                            supports_thinking=True,
                            supports_vision=True,
                        )
                    ],
                )
            ],
            settings=env_settings,
        )
        assert saved.id is not None
        raw_stored = json.dumps(saved.providers_json)
        assert "sk-ant-real-secret-1234" not in raw_stored
        assert is_encrypted_api_key(saved.providers_json[0]["api_key_encrypted"])

        # Masked admin view & public status never leak secret
        admin_view = serialize_admin_config(saved, settings=env_settings)
        assert admin_view.providers[0].has_api_key is True
        assert admin_view.providers[0].api_key_masked == "sk-a****1234"
        assert "sk-ant-real-secret-1234" not in admin_view.model_dump_json()

        public_status = serialize_public_status(saved, settings=env_settings)
        assert public_status.assistant_enabled is True
        assert public_status.default_model_id == "claude-sonnet-4-6"
        assert len(public_status.models) == 1
        assert "api_key" not in public_status.model_dump_json()

        # Updating provider with blank api_key preserves existing encrypted key
        updated = update_agent_config(
            session,
            providers=[
                ProviderConfigInput(
                    id="anthropic-main",
                    label="Anthropic 主线路",
                    protocol="anthropic",
                    base_url="https://api.anthropic.com",
                    api_key="",
                    models=[
                        ModelConfig(
                            id="claude-sonnet-4-6",
                            label="Claude Sonnet 4.6",
                            supports_thinking=True,
                            supports_vision=True,
                        )
                    ],
                )
            ],
            settings=env_settings,
        )
        resolved_db = resolve_model(session, "claude-sonnet-4-6", settings=env_settings)
        assert resolved_db is not None
        assert resolved_db.api_key == "sk-ant-real-secret-1234"
        assert resolved_db.protocol == "anthropic"

        # resolve_provider_credentials decrypts stored key when admin omits key
        url, key = resolve_provider_credentials(
            session,
            provider_id="anthropic-main",
            protocol="anthropic",
            base_url="https://api.anthropic.com",
            api_key=None,
            settings=env_settings,
        )
        assert url == "https://api.anthropic.com"
        assert key == "sk-ant-real-secret-1234"

        # Cleanup
        session.delete(updated)
        session.commit()


# ---------------------------------------------------------------------------
# 3. Four-Protocol Request Construction, Thinking Levels & Temperature Omission
# ---------------------------------------------------------------------------
def test_openai_responses_thinking_levels_and_temperature_omission() -> None:
    gw = AgentLLMGateway()
    thinking_model = _make_resolved("openai_responses", model_id="gpt-5.4", supports_thinking=True)
    plain_model = _make_resolved("openai_responses", model_id="gpt-4.1", supports_thinking=False)
    msgs = [UnifiedMessage(role="user", content="查一下明天开庭")]

    url, headers, p_auto = gw.build_request(
        thinking_model, msgs, system_prompt="你是律师助手", tools=[SAMPLE_TOOL], thinking_level="auto", temperature=0.3
    )
    assert url == "https://api.openai.com/v1/responses"
    assert headers["Authorization"] == "Bearer sk-secret-unit-test-key"
    assert p_auto["instructions"] == "你是律师助手"
    assert "reasoning" not in p_auto
    assert "temperature" not in p_auto
    assert "top_p" not in p_auto

    for level, expected_effort in [
        ("fast", "low"),
        ("low", "low"),
        ("balanced", "medium"),
        ("medium", "medium"),
        ("deep", "high"),
        ("high", "high"),
        ("max", "xhigh"),
    ]:
        _, _, payload = gw.build_request(
            thinking_model, msgs, thinking_level=level, temperature=0.5
        )
        assert payload["reasoning"] == {"effort": expected_effort}
        assert "temperature" not in payload

    _, _, p_off = gw.build_request(thinking_model, msgs, thinking_level="off", temperature=0.3)
    assert p_off["reasoning"] == {"effort": "none"}
    assert p_off["temperature"] == 0.3

    _, _, p_plain = gw.build_request(
        plain_model, msgs, thinking_level="deep", temperature=0.2
    )
    assert "reasoning" not in p_plain
    assert p_plain["temperature"] == 0.2


def test_openai_compatible_thinking_and_turn_scoped_reasoning_content() -> None:
    gw = AgentLLMGateway()
    fixed_model = _make_resolved("openai_compatible", model_id="deepseek-reasoner", supports_thinking=True)
    hybrid_ds = _make_resolved("openai_compatible", model_id="deepseek-flash", supports_thinking=True)
    hybrid_qwen = _make_resolved("openai_compatible", model_id="qwen3-32b", supports_thinking=True)
    generic_model = _make_resolved("openai_compatible", model_id="o3", supports_thinking=True)

    # Multi-turn history: old user turn had reasoning_content (must be stripped),
    # active user turn's tool loop assistant message has reasoning_content (must be passed back!)
    msgs = [
        UnifiedMessage(role="user", content="第一轮问题"),
        UnifiedMessage(
            role="assistant",
            content="第一轮回答",
            protocol="openai_compatible",
            reasoning_state=ReasoningState(
                protocol="openai_compatible", reasoning_content="第一轮旧思考链应被剥离"
            ),
        ),
        UnifiedMessage(role="user", content="第二轮问题：查询案件"),
        UnifiedMessage(
            role="assistant",
            content="",
            protocol="openai_compatible",
            tool_calls=[ToolCallItem(id="call_1", name="search_cases", arguments={"keyword": "张三"})],
            reasoning_state=ReasoningState(
                protocol="openai_compatible", reasoning_content="当前回合思考链必须原样回传"
            ),
        ),
        UnifiedMessage(role="tool", tool_call_id="call_1", content='{"items": []}'),
    ]

    # Fixed always-on reasoning model: never sends reasoning_effort, omits temperature
    url, _, payload = gw.build_request(
        fixed_model, msgs, tools=[SAMPLE_TOOL], thinking_level="deep", temperature=0.7
    )
    assert url == "https://api.deepseek.com/v1/chat/completions"
    assert "reasoning_effort" not in payload
    assert "thinking" not in payload
    assert "temperature" not in payload

    wire_msgs = payload["messages"]
    assert wire_msgs[1]["role"] == "assistant"
    assert "reasoning_content" not in wire_msgs[1]  # Old turn stripped
    assert wire_msgs[3]["role"] == "assistant"
    assert wire_msgs[3]["reasoning_content"] == "当前回合思考链必须原样回传"  # Same turn preserved

    # Hybrid DeepSeek (deepseek-flash): auto omits param, off disables thinking & allows temperature, high enables thinking
    _, _, ds_auto = gw.build_request(hybrid_ds, [UnifiedMessage(role="user", content="hi")], thinking_level="auto", temperature=0.3)
    assert "thinking" not in ds_auto
    assert "temperature" not in ds_auto
    _, _, ds_off = gw.build_request(hybrid_ds, [UnifiedMessage(role="user", content="hi")], thinking_level="off", temperature=0.3)
    assert ds_off["thinking"] == {"type": "disabled"}
    assert ds_off["temperature"] == 0.3
    _, _, ds_high = gw.build_request(hybrid_ds, [UnifiedMessage(role="user", content="hi")], thinking_level="high", temperature=0.3)
    assert ds_high["thinking"] == {"type": "enabled"}
    assert "temperature" not in ds_high

    # Hybrid Qwen3: enable_thinking toggle
    _, _, q_off = gw.build_request(hybrid_qwen, [UnifiedMessage(role="user", content="hi")], thinking_level="off", temperature=0.2)
    assert q_off["enable_thinking"] is False
    assert q_off["temperature"] == 0.2
    _, _, q_high = gw.build_request(hybrid_qwen, [UnifiedMessage(role="user", content="hi")], thinking_level="high", temperature=0.2)
    assert q_high["enable_thinking"] is True
    assert "temperature" not in q_high

    # Standard OpenAI-compat reasoning model (o3): reasoning_effort mapped cleanly
    _, _, o3_high = gw.build_request(generic_model, [UnifiedMessage(role="user", content="hi")], thinking_level="deep", temperature=0.5)
    assert o3_high["reasoning_effort"] == "high"
    assert "temperature" not in o3_high


def test_anthropic_adaptive_thinking_max_tokens_and_block_preservation() -> None:
    gw = AgentLLMGateway()
    model = _make_resolved("anthropic", model_id="claude-sonnet-4-6", supports_thinking=True)
    msgs = [
        UnifiedMessage(role="user", content="查询日程"),
        UnifiedMessage(
            role="assistant",
            content="",
            protocol="anthropic",
            tool_calls=[
                ToolCallItem(id="toolu_1", name="search_cases", arguments={"keyword": "合同"}),
                ToolCallItem(id="toolu_2", name="search_cases", arguments={"keyword": "侵权"}),
            ],
            reasoning_state=ReasoningState(
                protocol="anthropic",
                anthropic_blocks=[
                    {"type": "thinking", "thinking": "先检索案件", "signature": "sig_enc_abc"},
                    {"type": "redacted_thinking", "data": "redacted_blob_xyz"},
                ],
            ),
        ),
        UnifiedMessage(role="tool", tool_call_id="toolu_1", content='{"ok": true}'),
        UnifiedMessage(role="tool", tool_call_id="toolu_2", content='{"ok": true}'),
    ]

    url, headers, p_auto = gw.build_request(
        model, msgs, system_prompt="系统提示", tools=[SAMPLE_TOOL], thinking_level="auto", temperature=0.4, max_tokens=2048
    )
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers["x-api-key"] == "sk-secret-unit-test-key"
    assert p_auto["thinking"] == {"type": "adaptive"}
    assert "output_config" not in p_auto
    assert p_auto["max_tokens"] >= 16000
    assert "temperature" not in p_auto

    # Consecutive tool results merged into a single user message
    assert len(p_auto["messages"]) == 3
    assistant_blocks = p_auto["messages"][1]["content"]
    assert assistant_blocks[0] == {
        "type": "thinking",
        "thinking": "先检索案件",
        "signature": "sig_enc_abc",
    }
    assert assistant_blocks[1] == {"type": "redacted_thinking", "data": "redacted_blob_xyz"}
    assert assistant_blocks[2]["type"] == "tool_use"
    assert p_auto["messages"][2]["role"] == "user"
    assert len(p_auto["messages"][2]["content"]) == 2
    assert p_auto["messages"][2]["content"][0]["type"] == "tool_result"

    _, _, p_off = gw.build_request(model, msgs, thinking_level="off", temperature=0.4, max_tokens=2048)
    assert "thinking" not in p_off
    assert p_off["max_tokens"] == 2048
    assert p_off["temperature"] == 0.4

    # Legacy alias "fast" normalizes to "low"
    _, _, p_fast = gw.build_request(model, msgs, thinking_level="fast", max_tokens=2048)
    assert p_fast["thinking"] == {"type": "adaptive"}
    assert p_fast["output_config"] == {"effort": "low"}
    assert p_fast["max_tokens"] >= 16000

    _, _, p_bal = gw.build_request(model, msgs, thinking_level="balanced", max_tokens=2048)
    assert p_bal["thinking"] == {"type": "adaptive"}
    assert p_bal["output_config"] == {"effort": "medium"}
    assert p_bal["max_tokens"] >= 16000

    _, _, p_deep = gw.build_request(model, msgs, thinking_level="deep", max_tokens=2048)
    assert p_deep["output_config"] == {"effort": "high"}

    opus_46 = _make_resolved("anthropic", model_id="claude-opus-4-6", supports_thinking=True)
    _, _, p_max = gw.build_request(opus_46, msgs, thinking_level="max", max_tokens=2048)
    assert p_max["output_config"] == {"effort": "max"}
    assert p_max["max_tokens"] >= 16000


def test_gemini_thinking_config_and_thought_signature_preservation() -> None:
    gw = AgentLLMGateway()
    gem3 = _make_resolved("gemini", model_id="gemini-3-pro", supports_thinking=True)
    gem25 = _make_resolved("gemini", model_id="gemini-2.5-pro", supports_thinking=True)

    msgs = [
        UnifiedMessage(role="user", content="帮我查案子"),
        UnifiedMessage(
            role="assistant",
            content="",
            protocol="gemini",
            tool_calls=[ToolCallItem(id="g1", name="search_cases", arguments={"keyword": "借款"})],
            reasoning_state=ReasoningState(
                protocol="gemini",
                gemini_parts=[
                    {"thought": True, "text": "需要调用搜索工具"},
                    {
                        "functionCall": {"name": "search_cases", "args": {"keyword": "借款"}},
                        "thoughtSignature": "gem_sig_opaque_12345",
                    },
                ],
            ),
        ),
        UnifiedMessage(role="tool", tool_call_id="g1", tool_name="search_cases", content='{"count": 1}'),
    ]

    url, headers, p_deep = gw.build_request(
        gem3, msgs, tools=[SAMPLE_TOOL], thinking_level="deep", temperature=0.6
    )
    assert ":streamGenerateContent?alt=sse" in url
    assert headers["x-goog-api-key"] == "sk-secret-unit-test-key"
    assert p_deep["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "HIGH"
    assert "temperature" not in p_deep["generationConfig"]
    # additionalProperties stripped from Gemini schema
    fn_params = p_deep["tools"][0]["functionDeclarations"][0]["parameters"]
    assert "additionalProperties" not in fn_params
    # thoughtSignature preserved verbatim
    model_parts = p_deep["contents"][1]["parts"]
    assert model_parts[1]["thoughtSignature"] == "gem_sig_opaque_12345"

    _, _, p_gem25 = gw.build_request(gem25, msgs, thinking_level="balanced")
    assert p_gem25["generationConfig"]["thinkingConfig"]["thinkingBudget"] == 8192

    gem25_flash = _make_resolved("gemini", model_id="gemini-2.5-flash", supports_thinking=True)
    _, _, p_flash_off = gw.build_request(gem25_flash, msgs, thinking_level="off", temperature=0.2)
    assert p_flash_off["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    assert p_flash_off["generationConfig"]["temperature"] == 0.2

    gem3_flash = _make_resolved("gemini", model_id="gemini-3-flash", supports_thinking=True)
    _, _, p_flash_min = gw.build_request(gem3_flash, msgs, thinking_level="minimal")
    assert p_flash_min["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "MINIMAL"


def test_dynamic_thinking_level_inference_and_normalization() -> None:
    # Legacy alias & invalid value normalization
    assert normalize_thinking_level("fast") == "low"
    assert normalize_thinking_level("balanced") == "medium"
    assert normalize_thinking_level("deep") == "high"
    assert normalize_thinking_level("MAX") == "max"
    assert normalize_thinking_level("unknown-level") == "auto"

    # Model-family dynamic inference
    assert infer_model_thinking_levels("gpt-4.1", "openai_responses", False) == []
    assert infer_model_thinking_levels("deepseek-reasoner", "openai_compatible", True) == ["auto"]
    assert infer_model_thinking_levels("deepseek-r1", "openai_compatible", True) == ["auto"]
    assert infer_model_thinking_levels("qwq-32b", "openai_compatible", True) == ["auto"]
    assert infer_model_thinking_levels("deepseek-flash", "openai_compatible", True) == ["auto", "off", "high"]
    assert infer_model_thinking_levels("deepseek-chat", "openai_compatible", True) == ["auto", "off", "high"]
    assert infer_model_thinking_levels("qwen3-32b", "openai_compatible", True) == ["auto", "off", "high"]
    assert infer_model_thinking_levels("gpt-5.4", "openai_responses", True) == [
        "auto", "low", "medium", "high", "max"
    ]
    assert infer_model_thinking_levels("gpt-5", "openai_responses", True) == [
        "auto", "minimal", "low", "medium", "high"
    ]
    assert infer_model_thinking_levels("o3", "openai_responses", True) == [
        "auto", "low", "medium", "high"
    ]
    assert infer_model_thinking_levels("claude-opus-4-6", "anthropic", True) == [
        "auto", "off", "low", "medium", "high", "max"
    ]
    assert infer_model_thinking_levels("claude-sonnet-4-6", "anthropic", True) == [
        "auto", "off", "low", "medium", "high"
    ]
    assert infer_model_thinking_levels("gemini-3-flash", "gemini", True) == [
        "auto", "off", "minimal", "low", "medium", "high"
    ]
    assert infer_model_thinking_levels("gemini-2.5-pro", "gemini", True) == [
        "auto", "low", "medium", "high"
    ]
    assert infer_model_thinking_levels("custom-thinker", "openai_compatible", True) == [
        "auto", "low", "medium", "high"
    ]

    # Coercion gracefully falls back when requested level is not supported by model
    assert coerce_thinking_level_for_model("deep", ["auto"]) == "auto"
    assert coerce_thinking_level_for_model("max", ["auto", "off", "high"]) == "auto"
    assert coerce_thinking_level_for_model("deep", ["auto", "off", "high"]) == "high"
    assert coerce_thinking_level_for_model("low", ["off", "high"]) == "off"


def test_cross_protocol_switch_strips_vendor_reasoning_blocks() -> None:
    gw = AgentLLMGateway()
    anthropic_history = [
        UnifiedMessage(role="user", content="请检索合同纠纷案件"),
        UnifiedMessage(
            role="assistant",
            content="我来查一下",
            protocol="anthropic",
            tool_calls=[ToolCallItem(id="toolu_99", name="search_cases", arguments={"keyword": "合同"})],
            reasoning_state=ReasoningState(
                protocol="anthropic",
                anthropic_blocks=[
                    {"type": "thinking", "thinking": "Claude 内部思考", "signature": "sig_claude_only"},
                    {"type": "redacted_thinking", "data": "encrypted_blob"},
                ],
            ),
        ),
        UnifiedMessage(role="tool", tool_call_id="toolu_99", tool_name="search_cases", content='{"cases": []}'),
    ]

    # Switch to OpenAI Compatible (DeepSeek) -> no anthropic blocks, no reasoning_content
    _, _, ds_payload = gw.build_request(
        _make_resolved("openai_compatible", model_id="deepseek-reasoner"),
        anthropic_history,
    )
    assert "sig_claude_only" not in json.dumps(ds_payload)
    assert "reasoning_content" not in ds_payload["messages"][1]
    assert ds_payload["messages"][1]["tool_calls"][0]["id"] == "toolu_99"

    # Switch to OpenAI Responses -> emits standard message + function_call, strips Claude signature
    _, _, resp_payload = gw.build_request(
        _make_resolved("openai_responses", model_id="gpt-5.4"),
        anthropic_history,
    )
    assert "sig_claude_only" not in json.dumps(resp_payload)
    assert any(item.get("type") == "function_call" for item in resp_payload["input"])

    # Switch to Gemini -> emits standard text + functionCall without thoughtSignature
    _, _, gem_payload = gw.build_request(
        _make_resolved("gemini", model_id="gemini-3-pro"),
        anthropic_history,
    )
    assert "sig_claude_only" not in json.dumps(gem_payload)
    assert any("functionCall" in p for p in gem_payload["contents"][1]["parts"])


# ---------------------------------------------------------------------------
# 4. Mock HTTP Streaming SSE Tests for All 4 Protocols
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_stream_openai_responses_sse() -> None:
    sse_body = "\n".join(
        [
            'event: response.reasoning_summary_text.delta',
            'data: {"type":"response.reasoning_summary_text.delta","delta":"分析案件中..."}',
            "",
            'event: response.output_item.done',
            'data: {"type":"response.output_item.done","output_index":0,"item":{"type":"reasoning","id":"rs_1","summary":[{"type":"summary_text","text":"分析案件中..."}],"encrypted_content":"enc_rs_blob"}}',
            "",
            'event: response.output_item.done',
            'data: {"type":"response.output_item.done","output_index":1,"item":{"type":"function_call","call_id":"fc_1","name":"search_cases","arguments":"{\\"keyword\\":\\"甲公司\\"}"}}',
            "",
            'event: response.output_text.delta',
            'data: {"type":"response.output_text.delta","delta":"正在查询"}',
            "",
            'event: response.completed',
            'data: {"type":"response.completed","response":{"id":"resp_123","status":"completed","output":[{"type":"reasoning","id":"rs_1","summary":[{"type":"summary_text","text":"分析案件中..."}],"encrypted_content":"enc_rs_blob"},{"type":"function_call","call_id":"fc_1","name":"search_cases","arguments":"{\\"keyword\\":\\"甲公司\\"}"}]}}',
            "",
        ]
    )

    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse_body)
    )
    async with httpx.AsyncClient(transport=transport) as client:
        gw = AgentLLMGateway(http_client=client)
        model = _make_resolved("openai_responses", model_id="gpt-5.4")
        events = [
            ev
            async for ev in gw.stream_turn(
                model, [UnifiedMessage(role="user", content="查甲公司")], tools=[SAMPLE_TOOL]
            )
        ]

    assert any(e.type == "reasoning_delta" and "分析案件" in e.delta for e in events)
    assert any(e.type == "text_delta" and e.delta == "正在查询" for e in events)
    assert any(e.type == "tool_call" and e.tool_call and e.tool_call.name == "search_cases" for e in events)
    done = events[-1]
    assert done.type == "done" and done.result is not None
    assert done.result.reasoning_state is not None
    assert done.result.reasoning_state.protocol == "openai_responses"
    assert done.result.reasoning_state.openai_response_output[0]["encrypted_content"] == "enc_rs_blob"


@pytest.mark.asyncio
async def test_stream_openai_compatible_sse() -> None:
    sse_body = "\n".join(
        [
            'data: {"choices":[{"delta":{"reasoning_content":"先查"},"finish_reason":null}]}',
            "",
            'data: {"choices":[{"delta":{"reasoning_content":"案件"},"finish_reason":null}]}',
            "",
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_ds1","function":{"name":"search_cases","arguments":"{\\"keyword\\":"}}]},"finish_reason":null}]}',
            "",
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"乙公司\\"}"}}]},"finish_reason":"tool_calls"}]}',
            "",
            "data: [DONE]",
            "",
        ]
    )

    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse_body)
    )
    async with httpx.AsyncClient(transport=transport) as client:
        gw = AgentLLMGateway(http_client=client)
        model = _make_resolved("openai_compatible", model_id="deepseek-reasoner")
        events = [
            ev
            async for ev in gw.stream_turn(
                model, [UnifiedMessage(role="user", content="查乙公司")], tools=[SAMPLE_TOOL]
            )
        ]

    done = events[-1]
    assert done.type == "done" and done.result is not None
    assert done.result.reasoning_text == "先查案件"
    assert done.result.reasoning_state is not None
    assert done.result.reasoning_state.reasoning_content == "先查案件"
    assert len(done.result.tool_calls) == 1
    assert done.result.tool_calls[0].arguments == {"keyword": "乙公司"}


@pytest.mark.asyncio
async def test_stream_anthropic_sse_preserves_signature_and_redacted_thinking() -> None:
    sse_body = "\n".join(
        [
            'event: content_block_start',
            'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}',
            "",
            'event: content_block_delta',
            'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"检查权限"}}',
            "",
            'event: content_block_delta',
            'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig_part1_"}}',
            "",
            'event: content_block_delta',
            'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"part2"}}',
            "",
            'event: content_block_stop',
            'data: {"type":"content_block_stop","index":0}',
            "",
            'event: content_block_start',
            'data: {"type":"content_block_start","index":1,"content_block":{"type":"redacted_thinking","data":"redacted_secret"}}',
            "",
            'event: content_block_stop',
            'data: {"type":"content_block_stop","index":1}',
            "",
            'event: content_block_start',
            'data: {"type":"content_block_start","index":2,"content_block":{"type":"tool_use","id":"toolu_abc","name":"search_cases","input":{}}}',
            "",
            'event: content_block_delta',
            'data: {"type":"content_block_delta","index":2,"delta":{"type":"input_json_delta","partial_json":"{\\"keyword\\":\\"丙\\"}"}}',
            "",
            'event: content_block_stop',
            'data: {"type":"content_block_stop","index":2}',
            "",
            'event: message_delta',
            'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"}}',
            "",
        ]
    )

    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse_body)
    )
    async with httpx.AsyncClient(transport=transport) as client:
        gw = AgentLLMGateway(http_client=client)
        model = _make_resolved("anthropic", model_id="claude-sonnet-4-6")
        events = [
            ev
            async for ev in gw.stream_turn(
                model, [UnifiedMessage(role="user", content="查丙")], tools=[SAMPLE_TOOL]
            )
        ]

    done = events[-1]
    assert done.type == "done" and done.result is not None
    assert done.result.reasoning_text == "检查权限"
    assert done.result.reasoning_state is not None
    blocks = done.result.reasoning_state.anthropic_blocks
    assert blocks[0] == {"type": "thinking", "thinking": "检查权限", "signature": "sig_part1_part2"}
    assert blocks[1] == {"type": "redacted_thinking", "data": "redacted_secret"}
    assert done.result.tool_calls[0].id == "toolu_abc"
    assert done.result.tool_calls[0].arguments == {"keyword": "丙"}


@pytest.mark.asyncio
async def test_stream_gemini_sse_preserves_thought_signature() -> None:
    sse_body = "\n".join(
        [
            'data: {"candidates":[{"content":{"role":"model","parts":[{"thought":true,"text":"准备调用搜索"}]}}]}',
            "",
            'data: {"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"search_cases","args":{"keyword":"丁"}},"thoughtSignature":"sig_gemini_999"}]},"finishReason":"STOP"}]}',
            "",
        ]
    )

    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse_body)
    )
    async with httpx.AsyncClient(transport=transport) as client:
        gw = AgentLLMGateway(http_client=client)
        model = _make_resolved("gemini", model_id="gemini-3-pro")
        events = [
            ev
            async for ev in gw.stream_turn(
                model, [UnifiedMessage(role="user", content="查丁")], tools=[SAMPLE_TOOL]
            )
        ]

    done = events[-1]
    assert done.type == "done" and done.result is not None
    assert done.result.reasoning_text == "准备调用搜索"
    assert done.result.reasoning_state is not None
    assert done.result.reasoning_state.gemini_parts[1]["thoughtSignature"] == "sig_gemini_999"
    assert done.result.tool_calls[0].name == "search_cases"


@pytest.mark.asyncio
async def test_fetch_models_and_test_connection_and_tools() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path.endswith("/models"):
            if "googleapis.com" in str(req.url):
                return httpx.Response(
                    200,
                    json={
                        "models": [
                            {
                                "name": "models/gemini-2.5-pro",
                                "displayName": "Gemini 2.5 Pro",
                                "supportedGenerationMethods": ["generateContent"],
                            },
                            {
                                "name": "models/embedding-001",
                                "displayName": "Embedding",
                                "supportedGenerationMethods": ["embedContent"],
                            },
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={"data": [{"id": "deepseek-reasoner"}, {"id": "deepseek-chat"}]},
            )
        if req.method == "POST" and req.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_ping",
                                        "type": "function",
                                        "function": {
                                            "name": "ping_lawteam",
                                            "arguments": '{"message":"ok"}',
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            )
        return httpx.Response(401, json={"error": {"message": "Invalid API key"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gw = AgentLLMGateway(http_client=client)
        ds_models = await gw.fetch_models("openai_compatible", "https://api.deepseek.com/v1", "sk-x")
        assert [m.id for m in ds_models] == ["deepseek-chat", "deepseek-reasoner"]
        assert next(m for m in ds_models if m.id == "deepseek-reasoner").supports_thinking is True

        gem_models = await gw.fetch_models(
            "gemini", "https://generativelanguage.googleapis.com", "gm-x"
        )
        assert [m.id for m in gem_models] == ["gemini-2.5-pro"]

        probe_ok = await gw.test_connection_and_tools(
            "openai_compatible", "https://api.deepseek.com/v1", "sk-x", "deepseek-chat"
        )
        assert probe_ok.ok is True
        assert probe_ok.chat_ok is True
        assert probe_ok.tool_calling_ok is True

        probe_err = await gw.test_connection_and_tools(
            "anthropic", "https://api.anthropic.com", "sk-bad", "claude-sonnet-4-6"
        )
        assert probe_err.ok is False
        assert probe_err.error and "401" in probe_err.error


@pytest.mark.asyncio
async def test_gateway_http_error_sanitizes_api_key() -> None:
    transport = httpx.MockTransport(
        lambda req: httpx.Response(403, json={"error": {"message": "Forbidden"}})
    )
    async with httpx.AsyncClient(transport=transport) as client:
        gw = AgentLLMGateway(http_client=client)
        model = _make_resolved("anthropic", model_id="claude-sonnet-4-6")
        with pytest.raises(GatewayError) as exc_info:
            await gw.complete_turn(model, [UnifiedMessage(role="user", content="hi")])
        assert exc_info.value.status_code == 403
        assert model.api_key not in str(exc_info.value)


# ---------------------------------------------------------------------------
# 5. UniversalLLMClient Backwards-Compatible Gateway Integration
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_universal_llm_client_delegates_to_gateway() -> None:
    transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"text": '```json\n{"case_number": "（2026）京01民初1号"}\n```'}],
                        }
                    }
                ]
            },
        )
    )
    async with httpx.AsyncClient(transport=transport) as http_client:
        gw = AgentLLMGateway(http_client=http_client)
        client = UniversalLLMClient(
            resolved_model=_make_resolved("gemini", model_id="gemini-2.5-flash", supports_thinking=False),
            gateway=gw,
        )
        assert client.is_enabled is True
        parsed = await client.extract_json("sys", "user")
        assert parsed == {"case_number": "（2026）京01民初1号"}


# ---------------------------------------------------------------------------
# 6. Case Deletion Cascade Unbinds AgentSession.bound_case_id
# ---------------------------------------------------------------------------
def test_delete_case_cascade_unbinds_agent_session_bound_case_id() -> None:
    suffix = uuid.uuid4().hex[:8]
    with Session(engine) as session:
        user = User(
            username=f"agent_del_tester_{suffix}",
            full_name="删案解绑测试员",
            hashed_password="x",
            system_role=SystemRole.ADMIN,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        assert user.id is not None

        case = Case(
            case_title=f"待删测试案-{suffix}",
            case_number=f"（2026）沪01民初{suffix}号",
            case_category=CaseCategory.CIVIL,
            visibility=CaseVisibility.TEAM,
            owner_id=user.id,
            client_name="测试委托人",
            folder_rel_path=f"test_agent_del_{suffix}",
        )
        session.add(case)
        session.commit()
        session.refresh(case)
        assert case.id is not None

        agent_sess = AgentSession(
            user_id=user.id,
            title="绑定测试案的会话",
            bound_case_id=case.id,
            thinking_level="balanced",
        )
        session.add(agent_sess)
        session.commit()
        session.refresh(agent_sess)
        assert agent_sess.id is not None

        msg = AgentMessage(
            session_id=agent_sess.id,
            role="assistant",
            content="已检索",
            reasoning_text="思考过程",
            reasoning_state_json={"protocol": "anthropic", "anthropic_blocks": []},
            protocol="anthropic",
            model_id="claude-sonnet-4-6",
        )
        prop = AgentProposal(
            user_id=user.id,
            session_id=agent_sess.id,
            action_type="create_or_update_case",
            risk_level="normal",
            title="修改案件",
            summary="测试提案",
            payload_json={"case_id": case.id},
        )
        session.add(msg)
        session.add(prop)
        session.commit()

        deleted_ids = _delete_cases_cascade(session, [case], user)
        assert deleted_ids == [case.id]

        # Session must remain intact with bound_case_id cleared to None
        session.expire_all()
        reloaded_sess = session.get(AgentSession, agent_sess.id)
        assert reloaded_sess is not None
        assert reloaded_sess.bound_case_id is None

        # Cleanup test rows
        for p in session.exec(select(AgentProposal).where(AgentProposal.session_id == agent_sess.id)).all():
            session.delete(p)
        for m in session.exec(select(AgentMessage).where(AgentMessage.session_id == agent_sess.id)).all():
            session.delete(m)
        session.delete(reloaded_sess)
        for al in session.exec(select(AuditLog).where(AuditLog.actor_user_id == user.id)).all():
            session.delete(al)
        session.commit()
        session.delete(user)
        session.commit()
