"""Comprehensive integration tests for Agent 14 tools, RBAC/PRIVATE isolation, proposals, and SSE loop."""

from __future__ import annotations

import io
import json
import secrets
from collections.abc import AsyncIterator, Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import Session, select

from app.agent.attachments import (
    AttachmentError,
    get_session_attachment,
    save_session_attachment,
)
from app.agent.config_service import get_agent_config, update_agent_config
from app.agent.crypto import decrypt_api_key
from app.agent.gateway import AgentLLMGateway
from app.agent.registry import ToolContext, build_default_registry
from app.agent.schemas import (
    FetchedModelInfo,
    GatewayEvent,
    GatewayTurnResult,
    ModelConfig,
    ProtocolType,
    ProviderConfigInput,
    ProviderTestResult,
    ReasoningState,
    ResolvedModel,
    ToolCallItem,
    ToolDefinition,
    UnifiedMessage,
)
from app.api.agent import get_agent_gateway
from app.core.security import hash_password
from app.database import engine
from app.main import app
from app.models.entities import (
    AgentConfig,
    AgentMessage,
    AgentProposal,
    AgentSession,
    AuditLog,
    AutoTriagePolicy,
    Case,
    CaseCategory,
    CaseEvent,
    CaseMember,
    CaseMemberRole,
    CaseVisibility,
    Deadline,
    Document,
    HolidayRollMode,
    InboxTriageItem,
    RiskLevel,
    ScheduleItem,
    SystemRole,
    TriageStatus,
    User,
    utcnow,
)
from app.services import file_bridge


def _make_sample_pdf_bytes() -> bytes:
    """Create a minimal valid single-page PDF using Pillow."""
    img = Image.new("RGB", (320, 200), color="white")
    buf = io.BytesIO()
    img.save(buf, format="PDF")
    return buf.getvalue()


def _make_sample_png_bytes() -> bytes:
    img = Image.new("RGB", (160, 120), color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _create_user(
    session: Session,
    *,
    role: SystemRole,
    prefix: str,
) -> tuple[User, str]:
    suffix = secrets.token_hex(4)
    username = f"agent_{prefix}_{suffix}"
    password = "TestPassword@2026"
    user = User(
        username=username,
        full_name=f"测试{prefix}_{suffix}",
        hashed_password=hash_password(password),
        system_role=role,
        notify_channel="webhook",
        notify_target="https://example.com/secret-hook",
        notify_targets={
            "webhook": "https://example.com/secret-hook",
            "wxpusher": "UID_SECRET_TOKEN_XYZ",
        },
        sms_webhook_secret="super-secret-hmac-key",
        phone_last4="8899",
        is_active=True,
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    return user, password


def _auth_headers(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _create_case_direct(
    session: Session,
    *,
    owner: User,
    title: str,
    visibility: CaseVisibility = CaseVisibility.TEAM,
    category: CaseCategory = CaseCategory.CIVIL,
    case_number: Optional[str] = None,
    co_counsel: Optional[User] = None,
) -> Case:
    assert owner.id is not None
    existing_paths = {p for p in session.exec(select(Case.folder_rel_path)).all() if p}
    folder_rel = file_bridge.build_case_folder_rel_path(
        case_number=case_number,
        client_name=f"{title}_委托人",
        case_title=title,
        existing_paths=existing_paths,
    )
    file_bridge.ensure_case_directories(folder_rel)
    c = Case(
        case_title=title,
        case_number=case_number,
        case_category=category,
        procedure_subtype="一审" if category == CaseCategory.CIVIL else "侦查",
        current_stage="起诉立案" if category == CaseCategory.CIVIL else "刑事拘留",
        visibility=visibility,
        owner_id=owner.id,
        client_name=f"{title}_委托人",
        crime_type="一般犯罪" if category == CaseCategory.CRIMINAL else None,
        folder_rel_path=folder_rel,
    )
    session.add(c)
    session.flush()
    assert c.id is not None
    session.add(CaseMember(case_id=c.id, user_id=owner.id, role_in_case=CaseMemberRole.LEAD))
    if co_counsel is not None and co_counsel.id is not None and visibility == CaseVisibility.TEAM:
        session.add(
            CaseMember(case_id=c.id, user_id=co_counsel.id, role_in_case=CaseMemberRole.CO_COUNSEL)
        )
    session.commit()
    session.refresh(c)
    return c


@pytest.fixture
def clean_agent_config() -> Iterator[None]:
    """Ensure AgentConfig starts clean and restores clean state after each test."""
    with Session(engine) as s:
        for row in s.exec(select(AgentConfig)).all():
            s.delete(row)
        inv_pol = s.exec(
            select(AutoTriagePolicy).where(AutoTriagePolicy.policy_key == "invoice_archive")
        ).first()
        orig_inv_mode = inv_pol.mode if inv_pol is not None else None
        s.commit()
    yield
    app.dependency_overrides.pop(get_agent_gateway, None)
    with Session(engine) as s:
        for row in s.exec(select(AgentConfig)).all():
            s.delete(row)
        if orig_inv_mode is not None:
            inv_pol_after = s.exec(
                select(AutoTriagePolicy).where(AutoTriagePolicy.policy_key == "invoice_archive")
            ).first()
            if inv_pol_after is not None:
                inv_pol_after.mode = orig_inv_mode
                s.add(inv_pol_after)
        s.commit()


def _enable_test_agent_config(session: Session) -> None:
    update_agent_config(
        session,
        assistant_enabled=True,
        proactive_enabled=False,
        default_model_id="claude-sonnet-4-5",
        default_model_id_provided=True,
        providers=[
            ProviderConfigInput(
                id="prov-anthropic",
                label="Anthropic 测试",
                protocol="anthropic",
                base_url="https://api.anthropic.com",
                api_key="sk-ant-secret-key-9999",
                models=[
                    ModelConfig(
                        id="claude-sonnet-4-5",
                        label="Claude Sonnet 4.5",
                        supports_thinking=True,
                        supports_vision=True,
                    )
                ],
            ),
            ProviderConfigInput(
                id="prov-openai",
                label="OpenAI 兼容测试",
                protocol="openai_compatible",
                base_url="https://api.deepseek.com/v1",
                api_key="sk-ds-secret-key-8888",
                models=[
                    ModelConfig(
                        id="deepseek-reasoner",
                        label="DeepSeek Reasoner",
                        supports_thinking=True,
                        supports_vision=False,
                    )
                ],
            ),
        ],
    )


class _ScriptedFakeGateway(AgentLLMGateway):
    """Deterministic fake AgentLLMGateway recording every call and emitting scripted turns."""

    def __init__(self, turns: list[list[GatewayEvent]]) -> None:
        super().__init__()
        self._turns = list(turns)
        self.recorded_calls: list[dict[str, Any]] = []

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
        self.recorded_calls.append(
            {
                "model_id": model.model_id,
                "protocol": model.protocol,
                "thinking_level": thinking_level,
                "messages": [m.model_dump() for m in messages],
                "tool_count": len(tools or []),
            }
        )
        events = self._turns.pop(0) if self._turns else [
            GatewayEvent(type="text_delta", delta="默认回复"),
            GatewayEvent(
                type="done",
                result=GatewayTurnResult(
                    text="默认回复",
                    protocol=model.protocol,
                    model_id=model.model_id,
                ),
            ),
        ]
        for ev in events:
            yield ev

    async def fetch_models(
        self,
        protocol: ProtocolType,
        base_url: str,
        api_key: str,
        *,
        timeout_seconds: float = 20.0,
    ) -> list[FetchedModelInfo]:
        return [
            FetchedModelInfo(
                id="gpt-5-mini",
                label="GPT-5 Mini",
                supports_thinking=True,
                supports_vision=True,
            )
        ]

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
        return ProviderTestResult(
            ok=True,
            latency_ms=42,
            chat_ok=True,
            tool_calling_ok=True,
            reply_preview="连通成功，原生工具调用正常",
        )


def _parse_sse_lines(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_event = "message"
    for line in raw_text.splitlines():
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            payload = line.split(":", 1)[1].strip()
            events.append((cur_event, json.loads(payload)))
    return events


# ---------------------------------------------------------------------------
# 1. Admin AI Config, Encryption, Redaction, SSRF & Non-Admin RBAC
# ---------------------------------------------------------------------------
def test_admin_config_rbac_encryption_and_ssrf(
    client: TestClient, clean_agent_config: None
) -> None:
    with Session(engine) as s:
        admin, admin_pw = _create_user(s, role=SystemRole.ADMIN, prefix="adm")
        lawyer, lawyer_pw = _create_user(s, role=SystemRole.LAWYER, prefix="law")
        admin_username = admin.username
        lawyer_username = lawyer.username

    admin_hdr = _auth_headers(client, admin_username, admin_pw)
    lawyer_hdr = _auth_headers(client, lawyer_username, lawyer_pw)

    # Non-admin strictly blocked from all admin config endpoints
    assert client.get("/api/agent/admin/config", headers=lawyer_hdr).status_code == 403
    assert client.put("/api/agent/admin/config", json={"assistant_enabled": True}, headers=lawyer_hdr).status_code == 403
    assert client.post(
        "/api/agent/admin/providers/fetch-models",
        json={"protocol": "openai_compatible", "base_url": "https://api.openai.com/v1", "api_key": "sk-1"},
        headers=lawyer_hdr,
    ).status_code == 403
    assert client.post(
        "/api/agent/admin/providers/test",
        json={"protocol": "openai_compatible", "base_url": "https://api.openai.com/v1", "api_key": "sk-1", "model_id": "gpt-4o"},
        headers=lawyer_hdr,
    ).status_code == 403

    # Disabled assistant blocks session creation
    assert client.post("/api/agent/sessions", json={}, headers=lawyer_hdr).status_code == 403

    # SSRF cloud metadata blocked on config update & fetch/test
    ssrf_resp = client.put(
        "/api/agent/admin/config",
        json={
            "providers": [
                {
                    "id": "evil",
                    "label": "SSRF",
                    "protocol": "openai_compatible",
                    "base_url": "http://169.254.169.254/latest/meta-data",
                    "api_key": "sk-evil",
                    "models": [{"id": "m1", "label": "M1"}],
                }
            ]
        },
        headers=admin_hdr,
    )
    assert ssrf_resp.status_code == 400
    assert client.post(
        "/api/agent/admin/providers/fetch-models",
        json={"protocol": "openai_compatible", "base_url": "http://169.254.169.254/v1", "api_key": "sk-x"},
        headers=admin_hdr,
    ).status_code == 400
    assert client.post(
        "/api/agent/admin/providers/test",
        json={
            "protocol": "openai_compatible",
            "base_url": "http://100.100.100.200/latest",
            "api_key": "sk-x",
            "model_id": "gpt-4o",
        },
        headers=admin_hdr,
    ).status_code == 400

    # Admin saves config -> key encrypted in DB, masked in response
    raw_secret = "sk-ant-super-secret-value-123456"
    save_resp = client.put(
        "/api/agent/admin/config",
        json={
            "assistant_enabled": True,
            "proactive_enabled": False,
            "default_model_id": "claude-sonnet-4-5",
            "providers": [
                {
                    "id": "p-main",
                    "label": "主服务商",
                    "protocol": "anthropic",
                    "base_url": "https://api.anthropic.com",
                    "api_key": raw_secret,
                    "models": [
                        {
                            "id": "claude-sonnet-4-5",
                            "label": "Claude Sonnet 4.5",
                            "supports_thinking": True,
                            "supports_vision": True,
                        }
                    ],
                }
            ],
        },
        headers=admin_hdr,
    )
    assert save_resp.status_code == 200, save_resp.text
    body = save_resp.json()
    assert raw_secret not in json.dumps(body)
    assert body["providers"][0]["has_api_key"] is True

    # Blank api_key preserves existing encrypted key
    resave = client.put(
        "/api/agent/admin/config",
        json={
            "providers": [
                {
                    "id": "p-main",
                    "label": "主服务商（改名）",
                    "protocol": "anthropic",
                    "base_url": "https://api.anthropic.com",
                    "api_key": "",
                    "models": [
                        {
                            "id": "claude-sonnet-4-5",
                            "label": "Claude Sonnet 4.5",
                            "supports_thinking": True,
                            "supports_vision": True,
                        }
                    ],
                }
            ]
        },
        headers=admin_hdr,
    )
    assert resave.status_code == 200
    with Session(engine) as s:
        cfg = get_agent_config(s)
        enc = cfg.providers_json[0]["api_key_encrypted"]
        assert enc and enc != raw_secret
        assert decrypt_api_key(enc) == raw_secret

    # Authenticated user status exposes models without any key field
    status_resp = client.get("/api/agent/status", headers=lawyer_hdr)
    assert status_resp.status_code == 200
    st_data = status_resp.json()
    assert st_data["assistant_enabled"] is True
    assert len(st_data["models"]) == 1
    assert raw_secret not in json.dumps(st_data)
    assert "api_key" not in json.dumps(st_data)

    # Fetch-models & test endpoints via mock gateway (using stored provider_id without re-entering key)
    fake_gw = _ScriptedFakeGateway([])
    app.dependency_overrides[get_agent_gateway] = lambda: fake_gw
    fm = client.post(
        "/api/agent/admin/providers/fetch-models",
        json={"provider_id": "p-main", "protocol": "anthropic", "base_url": "https://api.anthropic.com"},
        headers=admin_hdr,
    )
    assert fm.status_code == 200
    assert fm.json()["models"][0]["id"] == "gpt-5-mini"

    tr = client.post(
        "/api/agent/admin/providers/test",
        json={
            "provider_id": "p-main",
            "protocol": "anthropic",
            "base_url": "https://api.anthropic.com",
            "model_id": "claude-sonnet-4-5",
            "supports_thinking": True,
        },
        headers=admin_hdr,
    )
    assert tr.status_code == 200
    assert tr.json()["ok"] is True
    assert tr.json()["tool_calling_ok"] is True


# ---------------------------------------------------------------------------
# 2. Strict PRIVATE Isolation (Even ADMIN Cannot See/Touch Others' PRIVATE Cases)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_private_case_isolation_across_tools_even_for_admin(
    isolated_cases_root: Path, clean_agent_config: None
) -> None:
    with Session(engine) as s:
        admin, _ = _create_user(s, role=SystemRole.ADMIN, prefix="priv_adm")
        lawyer, _ = _create_user(s, role=SystemRole.LAWYER, prefix="priv_law")
        assert admin.id is not None and lawyer.id is not None

        priv_case = _create_case_direct(
            s,
            owner=lawyer,
            title="绝密私人辩护案",
            visibility=CaseVisibility.PRIVATE,
            case_number="(2026)粤01刑初999号",
        )
        assert priv_case.id is not None

        # Add deadline, schedule, document, and triage linked to PRIVATE case
        dl = Deadline(
            case_id=priv_case.id,
            rule_code="CUSTOM",
            title="私密案举证截止",
            base_date=date(2026, 6, 1),
            raw_due_date=date(2026, 6, 10),
            due_date=date(2026, 6, 10),
            holiday_roll_mode=HolidayRollMode.ROLL_FORWARD_WORKDAY,
            risk_level=RiskLevel.CRITICAL,
        )
        s.add(dl)
        sched = ScheduleItem(
            case_id=priv_case.id,
            owner_id=lawyer.id,
            category="hearing",
            title="私密案不公开开庭",
            start_time=datetime(2026, 6, 10, 1, 0, tzinfo=timezone.utc),
            end_time=datetime(2026, 6, 10, 3, 0, tzinfo=timezone.utc),
        )
        s.add(sched)
        _, doc_rel = file_bridge.save_to_case_subfolder(
            priv_case.folder_rel_path, "01_司法与程序文书", "secret.pdf", _make_sample_pdf_bytes()
        )
        doc = Document(
            case_id=priv_case.id,
            folder_category="01_司法与程序文书",
            file_name="secret.pdf",
            rel_file_path=doc_rel,
            uploaded_by=lawyer.id,
        )
        s.add(doc)
        triage = InboxTriageItem(
            owner_user_id=lawyer.id,
            matched_case_id=priv_case.id,
            item_type="judicial_stage_and_doc",
            status=TriageStatus.PENDING,
            extracted_payload={"doc_title_hint": "私密传票"},
            downloaded_files=[],
        )
        s.add(triage)
        # Also a personal (case_id=None) private schedule owned by lawyer
        personal_sched = ScheduleItem(
            case_id=None,
            owner_id=lawyer.id,
            category="meeting",
            title="律师私人会谈",
            start_time=datetime(2026, 6, 11, 2, 0, tzinfo=timezone.utc),
            end_time=datetime(2026, 6, 11, 3, 0, tzinfo=timezone.utc),
        )
        s.add(personal_sched)

        admin_sess = AgentSession(user_id=admin.id, title="admin会话")
        lawyer_sess = AgentSession(user_id=lawyer.id, title="lawyer会话")
        s.add(admin_sess)
        s.add(lawyer_sess)
        s.commit()
        s.refresh(dl)
        s.refresh(sched)
        s.refresh(doc)
        s.refresh(triage)
        s.refresh(personal_sched)
        s.refresh(admin_sess)
        s.refresh(lawyer_sess)

        registry = build_default_registry()
        admin_ctx = ToolContext(db=s, current_user=admin, agent_session_id=admin_sess.id or 0)
        lawyer_ctx = ToolContext(db=s, current_user=lawyer, agent_session_id=lawyer_sess.id or 0)

        # 1. search_cases: ADMIN must NOT see lawyer's PRIVATE case; lawyer sees it
        res_adm_search = await registry.execute("search_cases", admin_ctx, {"keyword": "绝密私人"})
        assert res_adm_search.ok is True
        assert res_adm_search.data["total"] == 0

        res_law_search = await registry.execute("search_cases", lawyer_ctx, {"keyword": "绝密私人"})
        assert res_law_search.ok is True
        assert res_law_search.data["total"] == 1

        # 2. get_case_detail: ADMIN denied
        res_adm_detail = await registry.execute("get_case_detail", admin_ctx, {"case_id": priv_case.id})
        assert res_adm_detail.ok is False
        assert res_adm_detail.data.get("status_code") == 403

        # 3. query_calendar_and_deadlines (even team scope): ADMIN must NOT see PRIVATE case items
        res_adm_cal = await registry.execute(
            "query_calendar_and_deadlines",
            admin_ctx,
            {"start_date": "2026-06-01", "end_date": "2026-06-30", "scope": "team"},
        )
        assert res_adm_cal.ok is True
        assert all(d["case_id"] != priv_case.id for d in res_adm_cal.data["deadlines"])
        assert all(sc["case_id"] != priv_case.id for sc in res_adm_cal.data["schedules"])
        assert all(sc["id"] != personal_sched.id for sc in res_adm_cal.data["schedules"])

        # 4. list_inbox_triage: ADMIN must NOT see triage matched to PRIVATE case
        res_adm_inbox = await registry.execute("list_inbox_triage", admin_ctx, {"status": "all"})
        assert res_adm_inbox.ok is True
        assert all(it["triage_id"] != triage.id for it in res_adm_inbox.data["items"])

        # 5. read_document_pages: ADMIN denied on PRIVATE case doc
        res_adm_doc = await registry.execute("read_document_pages", admin_ctx, {"doc_id": doc.id})
        assert res_adm_doc.ok is False
        assert res_adm_doc.data.get("status_code") == 403

        # 6. Write / Confirm tools on PRIVATE case & personal schedule: ADMIN strictly blocked
        assert (
            await registry.execute(
                "create_schedule",
                admin_ctx,
                {"title": "越权日程", "start_time": "2026-06-12T10:00:00+08:00", "case_id": priv_case.id},
            )
        ).ok is False
        assert (
            await registry.execute(
                "mark_item_completed",
                admin_ctx,
                {"item_type": "deadline", "item_id": dl.id, "is_completed": True},
            )
        ).ok is False
        assert (
            await registry.execute(
                "mark_item_completed",
                admin_ctx,
                {"item_type": "schedule", "item_id": personal_sched.id, "is_completed": True},
            )
        ).ok is False
        assert (
            await registry.execute(
                "propose_update_or_delete_schedule",
                admin_ctx,
                {"operation": "delete", "schedule_id": personal_sched.id},
            )
        ).ok is False
        assert (
            await registry.execute(
                "propose_delete_case",
                admin_ctx,
                {"case_id": priv_case.id, "reason": "尝试越权删私密案"},
            )
        ).ok is False
        assert (
            await registry.execute(
                "propose_create_or_update_case",
                admin_ctx,
                {"mode": "update", "case_id": priv_case.id, "case_title": "篡改"},
            )
        ).ok is False


# ---------------------------------------------------------------------------
# 3. Read / Low-Write Tools: Settings Redaction, ±2h Conflicts, Completed Toggle
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_settings_redaction_and_low_write_tools(
    isolated_cases_root: Path, clean_agent_config: None
) -> None:
    with Session(engine) as s:
        admin, _ = _create_user(s, role=SystemRole.ADMIN, prefix="lw_adm")
        lawyer, _ = _create_user(s, role=SystemRole.LAWYER, prefix="lw_law")
        assert admin.id is not None and lawyer.id is not None

        case = _create_case_direct(s, owner=lawyer, title="日程测试案")
        sess_l = AgentSession(user_id=lawyer.id, title="测试")
        sess_a = AgentSession(user_id=admin.id, title="测试")
        s.add(sess_l)
        s.add(sess_a)
        s.commit()
        s.refresh(sess_l)
        s.refresh(sess_a)

        registry = build_default_registry()
        l_ctx = ToolContext(db=s, current_user=lawyer, agent_session_id=sess_l.id or 0)
        a_ctx = ToolContext(db=s, current_user=admin, agent_session_id=sess_a.id or 0)

        # get_my_settings must NEVER leak secrets / webhook URLs / tokens
        set_l = await registry.execute("get_my_settings", l_ctx, {})
        assert set_l.ok is True
        dumped_l = json.dumps(set_l.data, ensure_ascii=False)
        assert "secret-hook" not in dumped_l
        assert "UID_SECRET_TOKEN_XYZ" not in dumped_l
        assert "super-secret-hmac-key" not in dumped_l
        assert set_l.data["user"]["configured_channels"]["webhook"] is True
        assert "team_auto_triage_policies" not in set_l.data

        set_a = await registry.execute("get_my_settings", a_ctx, {})
        assert set_a.ok is True
        assert "team_auto_triage_policies" in set_a.data

        # create_schedule rejects end_time <= start_time
        bad_sched = await registry.execute(
            "create_schedule",
            l_ctx,
            {
                "title": "无效时间日程",
                "start_time": "2026-07-10T10:00:00+08:00",
                "end_time": "2026-07-10T09:00:00+08:00",
            },
        )
        assert bad_sched.ok is False

        # create_schedule #1 succeeds & writes AuditLog
        ok1 = await registry.execute(
            "create_schedule",
            l_ctx,
            {
                "title": "上午开庭",
                "case_id": case.id,
                "category": "hearing",
                "start_time": "2026-07-10T09:30:00+08:00",
                "end_time": "2026-07-10T11:00:00+08:00",
                "location": "第一法庭",
            },
        )
        assert ok1.ok is True
        sched1_id = ok1.data["schedule"]["id"]
        audit_row = s.exec(
            select(AuditLog).where(
                AuditLog.entity_type == "schedule_item",
                AuditLog.entity_id == sched1_id,
            )
        ).first()
        assert audit_row is not None

        # create_schedule #2 within +60 min on same day triggers ±2h nearby conflict hint
        ok2 = await registry.execute(
            "create_schedule",
            l_ctx,
            {
                "title": "中午会见",
                "case_id": case.id,
                "category": "detention_meet",
                "start_time": "2026-07-10T12:00:00+08:00",
                "end_time": "2026-07-10T13:00:00+08:00",
            },
        )
        assert ok2.ok is True
        assert ok2.data["has_nearby_conflicts"] is True
        assert len(ok2.data["nearby_conflicts"]) >= 1

        # mark_item_completed toggles schedule True -> False
        tog1 = await registry.execute(
            "mark_item_completed",
            l_ctx,
            {"item_type": "schedule", "item_id": sched1_id, "is_completed": True},
        )
        assert tog1.ok is True and tog1.data["is_completed"] is True
        tog2 = await registry.execute(
            "mark_item_completed",
            l_ctx,
            {"item_type": "schedule", "item_id": sched1_id, "is_completed": False},
        )
        assert tog2.ok is True and tog2.data["is_completed"] is False


# ---------------------------------------------------------------------------
# 4. High-Risk Confirmation Cards: Delete Case Double-Check, Deadline Roll,
#    Manual Override Protection, Triage/Attach, Settings Allowlist, 24h Expiry
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_confirm_proposals_delete_case_deadlines_and_expiry(
    client: TestClient, isolated_cases_root: Path, clean_agent_config: None
) -> None:
    with Session(engine) as s:
        _enable_test_agent_config(s)
        admin, admin_pw = _create_user(s, role=SystemRole.ADMIN, prefix="cf_adm")
        lead, lead_pw = _create_user(s, role=SystemRole.LAWYER, prefix="cf_lead")
        co, co_pw = _create_user(s, role=SystemRole.LAWYER, prefix="cf_co")
        assert admin.id is not None and lead.id is not None and co.id is not None

        team_case = _create_case_direct(
            s,
            owner=lead,
            title="合同纠纷高危测试案",
            visibility=CaseVisibility.TEAM,
            case_number="(2026)沪01民初555号",
            co_counsel=co,
        )
        assert team_case.id is not None

        # Attach a manual override deadline (must NEVER be overwritten by auto recalculation)
        manual_ev = CaseEvent(
            case_id=team_case.id,
            event_type="judgment_served",
            event_date=date(2026, 4, 1),
            created_by=lead.id,
        )
        s.add(manual_ev)
        s.flush()
        manual_dl = Deadline(
            case_id=team_case.id,
            source_event_id=manual_ev.id,
            rule_code="CIVIL_JUDGMENT_APPEAL",
            title="律师手动锁定上诉期",
            base_date=date(2026, 4, 1),
            raw_due_date=date(2026, 4, 25),
            due_date=date(2026, 4, 25),
            holiday_roll_mode=HolidayRollMode.ROLL_FORWARD_WORKDAY,
            is_manual_override=True,
            override_by=lead.id,
            override_reason="核对送达回证人工锁定",
        )
        s.add(manual_dl)
        _, disk_rel = file_bridge.save_to_case_subfolder(
            team_case.folder_rel_path, "02_诉讼文书与法律意见", "brief.pdf", _make_sample_pdf_bytes()
        )
        s.add(
            Document(
                case_id=team_case.id,
                folder_category="02_诉讼文书与法律意见",
                file_name="brief.pdf",
                rel_file_path=disk_rel,
                uploaded_by=lead.id,
            )
        )
        lead_sess = AgentSession(user_id=lead.id, title="主办会话", bound_case_id=team_case.id)
        co_sess = AgentSession(user_id=co.id, title="协办会话", bound_case_id=team_case.id)
        admin_sess = AgentSession(user_id=admin.id, title="管理员会话")
        s.add(lead_sess)
        s.add(co_sess)
        s.add(admin_sess)
        s.commit()
        s.refresh(manual_dl)
        s.refresh(lead_sess)
        s.refresh(co_sess)
        s.refresh(admin_sess)

        registry = build_default_registry()
        lead_ctx = ToolContext(db=s, current_user=lead, agent_session_id=lead_sess.id or 0)
        co_ctx = ToolContext(db=s, current_user=co, agent_session_id=co_sess.id or 0)
        admin_ctx = ToolContext(db=s, current_user=admin, agent_session_id=admin_sess.id or 0)

        # (A) Co-counsel blocked from sensitive case update (is_archived) and delete_case
        res_co_arch = await registry.execute(
            "propose_create_or_update_case",
            co_ctx,
            {"mode": "update", "case_id": team_case.id, "is_archived": True},
        )
        assert res_co_arch.ok is False and res_co_arch.data.get("status_code") == 403

        res_co_del = await registry.execute(
            "propose_delete_case",
            co_ctx,
            {"case_id": team_case.id},
        )
        assert res_co_del.ok is False and res_co_del.data.get("status_code") == 403

        # Batch delete attempt strictly rejected
        res_batch = await registry.execute(
            "propose_delete_case",
            lead_ctx,
            {"case_ids": [team_case.id]},
        )
        assert res_batch.ok is False

        # (B) Custom deadline out-of-rule uses deadline_engine & rolls 2026-05-01 (Labor Day) to workday!
        # 2026-04-21 + 10 days = 2026-05-01 (Labor Day holiday) -> rolls forward to 2026-05-06
        res_custom_dl = await registry.execute(
            "propose_record_event_or_deadline",
            lead_ctx,
            {
                "mode": "custom_deadline",
                "case_id": team_case.id,
                "title": "法院限期补充材料",
                "base_date": "2026-04-21",
                "duration_value": 10,
                "duration_unit": "days",
                "holiday_roll_mode": "roll_workday",
                "evidence_quote": "请于收到本通知之日起十日内补充提交材料。",
            },
        )
        assert res_custom_dl.ok is True
        assert res_custom_dl.proposal is not None
        custom_changes = {c["label"]: c for c in res_custom_dl.proposal["changes"]}
        assert custom_changes["目标案件"] == {"label": "目标案件", "old_value": "", "new_value": team_case.case_title}
        assert custom_changes["期限名称"] == {"label": "期限名称", "old_value": "", "new_value": "法院限期补充材料"}
        assert "起算日" in custom_changes and custom_changes["起算日"]["old_value"] == ""
        assert "到期日" in custom_changes and custom_changes["到期日"]["old_value"] == ""
        calc_info = res_custom_dl.data["calculated"]
        assert calc_info["raw_due_date"] == "2026-05-01"
        assert calc_info["due_date"] > "2026-05-01"
        assert calc_info["roll_reason"] and "顺延" in calc_info["roll_reason"]
        custom_prop_id = res_custom_dl.data["proposal_id"]

        # Confirm via HTTP API -> verify owner-only & CUSTOM rule_code persisted
        lead_hdr = _auth_headers(client, lead.username, lead_pw)
        admin_hdr = _auth_headers(client, admin.username, admin_pw)
        co_hdr = _auth_headers(client, co.username, co_pw)

        # Even ADMIN cannot confirm someone else's proposal
        assert client.post(f"/api/agent/proposals/{custom_prop_id}/confirm", headers=admin_hdr).status_code == 403

        conf_dl = client.post(f"/api/agent/proposals/{custom_prop_id}/confirm", headers=lead_hdr)
        assert conf_dl.status_code == 200, conf_dl.text
        created_dl_id = conf_dl.json()["result"]["deadline_id"]
        # Duplicate confirmation blocked (409)
        assert client.post(f"/api/agent/proposals/{custom_prop_id}/confirm", headers=lead_hdr).status_code == 409

        s.expire_all()
        persisted_dl = s.get(Deadline, created_dl_id)
        assert persisted_dl is not None
        assert persisted_dl.rule_code == "CUSTOM"
        assert persisted_dl.due_date.isoformat() == calc_info["due_date"]

        # (C) Updating rule-affecting case attribute (is_foreign_related) must NOT overwrite manual_dl
        res_upd = await registry.execute(
            "propose_create_or_update_case",
            lead_ctx,
            {"mode": "update", "case_id": team_case.id, "is_foreign_related": True},
        )
        assert res_upd.ok is True
        upd_prop_id = res_upd.data["proposal_id"]
        assert client.post(f"/api/agent/proposals/{upd_prop_id}/confirm", headers=lead_hdr).status_code == 200
        s.expire_all()
        reloaded_manual = s.get(Deadline, manual_dl.id)
        assert reloaded_manual is not None
        assert reloaded_manual.is_manual_override is True
        assert reloaded_manual.due_date == date(2026, 4, 25)

        # (D) Settings proposal blocks forbidden keys (password, system_role, webhook_url) & non-admin team policy
        for bad_args in (
            {"scope": "personal", "password": "hacked"},
            {"scope": "personal", "system_role": "admin"},
            {"scope": "personal", "settings": {"webhook_url": "http://169.254.169.254"}},
            {"scope": "team_triage_policy", "policy_key": "civil_hearing", "mode": "require_confirm"},
        ):
            r_bad = await registry.execute("propose_update_settings", lead_ctx, bad_args)
            assert r_bad.ok is False and r_bad.data.get("status_code") == 403

        # Personal allowed setting works & confirms
        r_pref = await registry.execute(
            "propose_update_settings",
            lead_ctx,
            {"scope": "personal", "daily_digest_enabled": True, "daily_digest_time": "08:15", "phone_last4": "4321"},
        )
        assert r_pref.ok is True
        pref_prop_id = r_pref.data["proposal_id"]
        assert client.post(f"/api/agent/proposals/{pref_prop_id}/confirm", headers=lead_hdr).status_code == 200
        s.expire_all()
        refreshed_lead = s.get(User, lead.id)
        assert refreshed_lead is not None and refreshed_lead.phone_last4 == "4321"

        # Admin team triage policy proposal works
        r_pol = await registry.execute(
            "propose_update_settings",
            admin_ctx,
            {"scope": "team_triage_policy", "policy_key": "invoice_archive", "mode": "require_confirm"},
        )
        assert r_pol.ok is True
        pol_prop_id = r_pol.data["proposal_id"]
        assert client.post(f"/api/agent/proposals/{pol_prop_id}/confirm", headers=admin_hdr).status_code == 200
        s.expire_all()
        pol_row = s.exec(select(AutoTriagePolicy).where(AutoTriagePolicy.policy_key == "invoice_archive")).first()
        assert pol_row is not None and pol_row.mode == "require_confirm"

        # (E) Attach session PDF file to standard case subfolder
        att = save_session_attachment(
            user_id=lead.id,
            session_id=lead_sess.id or 0,
            filename="证据清单.pdf",
            data=_make_sample_pdf_bytes(),
        )
        # Reject non-standard subfolder
        assert (
            await registry.execute(
                "propose_confirm_triage_or_attach_file",
                lead_ctx,
                {
                    "mode": "attach_file",
                    "case_id": team_case.id,
                    "attachment_id": att.attachment_id,
                    "subfolder": "非法目录",
                },
            )
        ).ok is False

        r_att = await registry.execute(
            "propose_confirm_triage_or_attach_file",
            lead_ctx,
            {
                "mode": "attach_file",
                "case_id": team_case.id,
                "attachment_id": att.attachment_id,
                "subfolder": "03_证据与阅卷材料",
            },
        )
        assert r_att.ok is True
        att_prop_id = r_att.data["proposal_id"]
        conf_att = client.post(f"/api/agent/proposals/{att_prop_id}/confirm", headers=lead_hdr)
        assert conf_att.status_code == 200, conf_att.text
        archived_rel = conf_att.json()["result"]["rel_file_path"]
        assert "03_证据与阅卷材料" in archived_rel
        assert file_bridge.resolve_safe_path(archived_rel, must_exist=True).is_file()

        # (F) 24-hour proposal expiry check
        r_exp = await registry.execute(
            "propose_update_settings",
            lead_ctx,
            {"scope": "personal", "phone_last4": "0000"},
        )
        assert r_exp.ok is True
        exp_prop_id = r_exp.data["proposal_id"]
        exp_row = s.get(AgentProposal, exp_prop_id)
        assert exp_row is not None
        exp_row.created_at = utcnow() - timedelta(hours=25)
        s.add(exp_row)
        s.commit()

        exp_resp = client.post(f"/api/agent/proposals/{exp_prop_id}/confirm", headers=lead_hdr)
        assert exp_resp.status_code == 410
        # Verify expired status reflected in session messages
        msgs_resp = client.get(f"/api/agent/sessions/{lead_sess.id}/messages", headers=lead_hdr)
        assert msgs_resp.status_code == 200
        exp_cards = [p for p in msgs_resp.json()["proposals"] if p["id"] == exp_prop_id]
        assert exp_cards and exp_cards[0]["status"] == "expired" and exp_cards[0]["is_expired"] is True

        # (G) propose_delete_case: real-time stats, destructive risk, DOUBLE require_manage check & cascade cleanup
        # Promote co to LEAD temporarily to create delete proposal, then demote back to CO_COUNSEL before confirming!
        co_member = s.exec(
            select(CaseMember).where(CaseMember.case_id == team_case.id, CaseMember.user_id == co.id)
        ).first()
        assert co_member is not None
        co_member.role_in_case = CaseMemberRole.LEAD
        s.add(co_member)
        s.commit()

        r_del_co = await registry.execute("propose_delete_case", co_ctx, {"case_id": team_case.id, "reason": "误建"})
        assert r_del_co.ok is True
        co_del_prop_id = r_del_co.data["proposal_id"]
        assert r_del_co.proposal is not None and r_del_co.proposal["risk_level"] == "destructive"
        assert r_del_co.data["impact_stats"]["deadlines_count"] >= 2
        assert r_del_co.data["impact_stats"]["disk_files_count"] >= 2

        # Demote co back to CO_COUNSEL -> confirmation MUST fail with 403!
        co_member.role_in_case = CaseMemberRole.CO_COUNSEL
        s.add(co_member)
        s.commit()
        assert client.post(f"/api/agent/proposals/{co_del_prop_id}/confirm", headers=co_hdr).status_code == 403
        # Cancel works cleanly
        assert client.post(f"/api/agent/proposals/{co_del_prop_id}/cancel", headers=co_hdr).status_code == 200

        # Lead creates & confirms delete_case -> cascades DB rows, deletes disk folder, unbinds AgentSession.bound_case_id
        team_case_id = team_case.id
        lead_sess_id = lead_sess.id
        folder_before = file_bridge.resolve_safe_path(team_case.folder_rel_path, must_exist=True)
        assert folder_before.is_dir()

        r_del_lead = await registry.execute(
            "propose_delete_case", lead_ctx, {"case_id": team_case_id, "reason": "重复录入确认删除"}
        )
        assert r_del_lead.ok is True
        lead_del_prop_id = r_del_lead.data["proposal_id"]
        conf_del = client.post(f"/api/agent/proposals/{lead_del_prop_id}/confirm", headers=lead_hdr)
        assert conf_del.status_code == 200, conf_del.text

        s.expire_all()
        assert s.get(Case, team_case_id) is None
        assert not folder_before.exists()
        reloaded_sess = s.get(AgentSession, lead_sess_id)
        assert reloaded_sess is not None and reloaded_sess.bound_case_id is None


# ---------------------------------------------------------------------------
# 5. Session/Attachment Isolation & Multi-Round SSE ReAct Tool Loop + Cross-Protocol Stripping
# ---------------------------------------------------------------------------
def test_sse_multi_round_tool_loop_reasoning_persistence_and_protocol_switch(
    client: TestClient, isolated_cases_root: Path, clean_agent_config: None
) -> None:
    with Session(engine) as s:
        _enable_test_agent_config(s)
        lawyer1, pw1 = _create_user(s, role=SystemRole.LAWYER, prefix="sse_u1")
        lawyer2, pw2 = _create_user(s, role=SystemRole.LAWYER, prefix="sse_u2")
        assert lawyer1.id is not None and lawyer2.id is not None
        case1 = _create_case_direct(s, owner=lawyer1, title="流式检索目标案", case_number="(2026)京01民初101号")
        u1_id, u1_name = lawyer1.id, lawyer1.username
        u2_id, u2_name = lawyer2.id, lawyer2.username
        case1_id = case1.id

    hdr1 = _auth_headers(client, u1_name, pw1)
    hdr2 = _auth_headers(client, u2_name, pw2)

    # Create session owned by lawyer1
    cr = client.post(
        "/api/agent/sessions",
        json={"title": "新对话", "bound_case_id": case1_id, "thinking_level": "balanced"},
        headers=hdr1,
    )
    assert cr.status_code == 201, cr.text
    sess_id = cr.json()["id"]

    # User2 strictly blocked from User1's session
    assert client.get(f"/api/agent/sessions/{sess_id}/messages", headers=hdr2).status_code == 403
    assert client.patch(f"/api/agent/sessions/{sess_id}", json={"title": "劫持"}, headers=hdr2).status_code == 403
    assert client.delete(f"/api/agent/sessions/{sess_id}", headers=hdr2).status_code == 403

    # Upload PDF attachment & reject disallowed file type
    bad_up = client.post(
        f"/api/agent/sessions/{sess_id}/attachments",
        files={"file": ("malware.exe", b"MZ...", "application/octet-stream")},
        headers=hdr1,
    )
    assert bad_up.status_code == 400

    good_up = client.post(
        f"/api/agent/sessions/{sess_id}/attachments",
        files={"file": ("起诉状.pdf", _make_sample_pdf_bytes(), "application/pdf")},
        headers=hdr1,
    )
    assert good_up.status_code == 201, good_up.text
    att_id = good_up.json()["attachment_id"]

    # Cross-user attachment access blocked
    with pytest.raises(AttachmentError):
        get_session_attachment(user_id=u2_id, session_id=sess_id, attachment_id=att_id)

    # Scripted 2-round Anthropic tool loop (Round 1: reasoning + search_cases tool call; Round 2: final answer)
    anth_state = ReasoningState(
        protocol="anthropic",
        model_id="claude-sonnet-4-5",
        anthropic_blocks=[
            {"type": "thinking", "thinking": "先检索用户案件", "signature": "sig_encrypted_abc"}
        ],
    )
    tc1 = ToolCallItem(id="call_search_1", name="search_cases", arguments={"keyword": "流式检索"})
    fake_gw = _ScriptedFakeGateway(
        turns=[
            [
                GatewayEvent(type="reasoning_delta", delta="先检索用户案件"),
                GatewayEvent(type="tool_call", tool_call=tc1),
                GatewayEvent(
                    type="done",
                    result=GatewayTurnResult(
                        text="",
                        reasoning_text="先检索用户案件",
                        tool_calls=[tc1],
                        reasoning_state=anth_state,
                        protocol="anthropic",
                        model_id="claude-sonnet-4-5",
                    ),
                ),
            ],
            [
                GatewayEvent(type="text_delta", delta="已找到案件《流式检索目标案》。"),
                GatewayEvent(
                    type="done",
                    result=GatewayTurnResult(
                        text="已找到案件《流式检索目标案》。",
                        reasoning_text="",
                        tool_calls=[],
                        reasoning_state=None,
                        protocol="anthropic",
                        model_id="claude-sonnet-4-5",
                    ),
                ),
            ],
            # Turn 3: user switches model to openai_compatible (deepseek-reasoner)
            [
                GatewayEvent(type="text_delta", delta="切换模型续聊成功。"),
                GatewayEvent(
                    type="done",
                    result=GatewayTurnResult(
                        text="切换模型续聊成功。",
                        reasoning_text="",
                        tool_calls=[],
                        reasoning_state=None,
                        protocol="openai_compatible",
                        model_id="deepseek-reasoner",
                    ),
                ),
            ],
        ]
    )
    app.dependency_overrides[get_agent_gateway] = lambda: fake_gw

    stream_resp = client.post(
        f"/api/agent/sessions/{sess_id}/messages/stream",
        json={
            "content": "帮我查一下流式检索目标案",
            "model_id": "claude-sonnet-4-5",
            "thinking_level": "balanced",
            "attachment_ids": [att_id],
        },
        headers=hdr1,
    )
    assert stream_resp.status_code == 200, stream_resp.text
    sse_events = _parse_sse_lines(stream_resp.text)
    event_types = [et for et, _ in sse_events]
    assert "reasoning_delta" in event_types
    assert "tool_start" in event_types
    assert "tool_done" in event_types
    assert "text_delta" in event_types
    assert event_types[-1] == "done"

    # Verify same-protocol round 2 preserved Anthropic reasoning_state verbatim!
    assert len(fake_gw.recorded_calls) == 2
    round2_msgs = fake_gw.recorded_calls[1]["messages"]
    assistant_with_state = [m for m in round2_msgs if m["role"] == "assistant" and m.get("reasoning_state")]
    assert len(assistant_with_state) == 1
    assert assistant_with_state[0]["reasoning_state"]["anthropic_blocks"][0]["signature"] == "sig_encrypted_abc"

    # Verify DB persisted reasoning_text & reasoning_state_json, while GET /messages never exposes raw reasoning_state_json
    with Session(engine) as s:
        db_msgs = list(
            s.exec(select(AgentMessage).where(AgentMessage.session_id == sess_id)).all()
        )
        assert any(m.reasoning_state_json and m.reasoning_text == "先检索用户案件" for m in db_msgs)

    get_msgs = client.get(f"/api/agent/sessions/{sess_id}/messages", headers=hdr1)
    assert get_msgs.status_code == 200
    msgs_json = get_msgs.json()
    assert "sig_encrypted_abc" not in json.dumps(msgs_json)
    assert any(m.get("reasoning_text") == "先检索用户案件" for m in msgs_json["messages"])
    assert any(len(m.get("tool_steps", [])) == 1 for m in msgs_json["messages"])

    # Now switch model mid-session to openai_compatible -> verify Anthropic reasoning_state is stripped!
    stream_resp2 = client.post(
        f"/api/agent/sessions/{sess_id}/messages/stream",
        json={
            "content": "继续分析这个案子",
            "model_id": "deepseek-reasoner",
            "thinking_level": "fast",
        },
        headers=hdr1,
    )
    assert stream_resp2.status_code == 200
    assert len(fake_gw.recorded_calls) == 3
    switch_msgs = fake_gw.recorded_calls[2]["messages"]
    assert all(m.get("reasoning_state") is None for m in switch_msgs)

    # Delete session cleans up messages and temporary attachments
    del_resp = client.delete(f"/api/agent/sessions/{sess_id}", headers=hdr1)
    assert del_resp.status_code == 200
    with pytest.raises(AttachmentError):
        get_session_attachment(user_id=u1_id, session_id=sess_id, attachment_id=att_id)


# ---------------------------------------------------------------------------
# 6. Full 14-Tool Registry Check + Schedule Update/Delete + Confirm Triage + Standard Event + Doc Read
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_remaining_confirm_tools_triage_schedule_event_and_14_tool_count(
    client: TestClient, isolated_cases_root: Path, clean_agent_config: None
) -> None:
    registry = build_default_registry()
    assert len(registry.list_tools()) == 14

    with Session(engine) as s:
        _enable_test_agent_config(s)
        lawyer, pw = _create_user(s, role=SystemRole.LAWYER, prefix="full14")
        assert lawyer.id is not None
        lawyer_id, lawyer_name = lawyer.id, lawyer.username
        case = _create_case_direct(s, owner=lawyer, title="全流程工具验证案", case_number="(2026)粤03民初888号")
        assert case.id is not None
        case_id = case.id

        sess = AgentSession(user_id=lawyer_id, title="全流程会话", bound_case_id=case_id)
        s.add(sess)
        sched = ScheduleItem(
            case_id=case_id,
            owner_id=lawyer_id,
            category="hearing",
            title="原定开庭",
            start_time=datetime(2026, 8, 10, 1, 30, tzinfo=timezone.utc),
            end_time=datetime(2026, 8, 10, 3, 0, tzinfo=timezone.utc),
            location="三号法庭",
        )
        s.add(sched)
        _, staged_rel = file_bridge.save_staged_triage_file(
            f"batch_{secrets.token_hex(4)}", "传票.pdf", _make_sample_pdf_bytes()
        )
        triage = InboxTriageItem(
            owner_user_id=lawyer_id,
            matched_case_id=case_id,
            item_type="judicial_stage_and_doc",
            status=TriageStatus.PENDING,
            extracted_payload={
                "doc_title_hint": "民事开庭传票",
                "event_type_guess": "hearing_scheduled",
                "event_date": "2026-08-20",
            },
            downloaded_files=[staged_rel],
        )
        s.add(triage)
        s.commit()
        s.refresh(sess)
        s.refresh(sched)
        s.refresh(triage)
        sess_id = sess.id or 0
        sched_id = sched.id or 0
        triage_id = triage.id or 0

        ctx = ToolContext(db=s, current_user=lawyer, agent_session_id=sess_id, bound_case_id=case_id)
        hdr = _auth_headers(client, lawyer_name, pw)

        # 1. propose_update_or_delete_schedule (update -> confirm)
        r_su = await registry.execute(
            "propose_update_or_delete_schedule",
            ctx,
            {
                "operation": "update",
                "schedule_id": sched_id,
                "start_time": "2026-08-15T14:30:00+08:00",
                "end_time": "2026-08-15T16:00:00+08:00",
                "location": "五号法庭",
                "evidence_quote": "法院通知改期至8月15日下午14:30五号法庭",
            },
        )
        assert r_su.ok is True
        assert client.post(f"/api/agent/proposals/{r_su.data['proposal_id']}/confirm", headers=hdr).status_code == 200
        s.expire_all()
        reloaded_sched = s.get(ScheduleItem, sched_id)
        assert reloaded_sched is not None and reloaded_sched.location == "五号法庭"

        # 2. propose_confirm_triage_or_attach_file (confirm_triage -> confirm via apply_triage_to_case)
        r_tr = await registry.execute(
            "propose_confirm_triage_or_attach_file",
            ctx,
            {
                "mode": "confirm_triage",
                "case_id": case_id,
                "triage_id": triage_id,
                "file_subfolder": "01_司法与程序文书",
            },
        )
        assert r_tr.ok is True
        conf_tr = client.post(f"/api/agent/proposals/{r_tr.data['proposal_id']}/confirm", headers=hdr)
        assert conf_tr.status_code == 200, conf_tr.text
        assert len(conf_tr.json()["result"]["archived_documents"]) == 1
        s.expire_all()
        reloaded_tr = s.get(InboxTriageItem, triage_id)
        assert reloaded_tr is not None and reloaded_tr.status == TriageStatus.CONFIRMED

        # 3. propose_record_event_or_deadline (mode=event -> derives statutory deadlines)
        r_ev = await registry.execute(
            "propose_record_event_or_deadline",
            ctx,
            {
                "mode": "event",
                "case_id": case_id,
                "event_type": "judgment_served",
                "event_date": "2026-06-01",
                "service_method": "electronic",
            },
        )
        assert r_ev.ok is True
        conf_ev = client.post(f"/api/agent/proposals/{r_ev.data['proposal_id']}/confirm", headers=hdr)
        assert conf_ev.status_code == 200, conf_ev.text
        assert conf_ev.json()["result"]["derived_count"] >= 1

        # 4. read_document_pages on temporary uploaded PDF & PNG attachment
        att_pdf = save_session_attachment(
            user_id=lawyer_id, session_id=sess_id, filename="测试卷宗.pdf", data=_make_sample_pdf_bytes()
        )
        r_read_pdf = await registry.execute(
            "read_document_pages", ctx, {"attachment_id": att_pdf.attachment_id, "start_page": 1, "max_pages": 2}
        )
        assert r_read_pdf.ok is True
        assert r_read_pdf.data["total_pages"] == 1

        att_img = save_session_attachment(
            user_id=lawyer_id, session_id=sess_id, filename="截图.png", data=_make_sample_png_bytes()
        )
        r_read_img = await registry.execute(
            "read_document_pages", ctx, {"attachment_id": att_img.attachment_id}
        )
        assert r_read_img.ok is True
        assert r_read_img.data["total_pages"] == 1


# ---------------------------------------------------------------------------
# 7. Verifier Audit Regression Tests: Bound Case Privacy Revocation, Stale Model Fallback,
#    Localized Proposal Enum Labels, and Disambiguated provider::model Preservation
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_bound_case_privacy_revocation_stale_model_fallback_and_localized_labels(
    client: TestClient, isolated_cases_root: Path, clean_agent_config: None
) -> None:
    with Session(engine) as s:
        _enable_test_agent_config(s)
        owner, owner_pw = _create_user(s, role=SystemRole.LAWYER, prefix="rev_own")
        co, co_pw = _create_user(s, role=SystemRole.LAWYER, prefix="rev_co")
        assert owner.id is not None and co.id is not None
        owner_name, co_name = owner.username, co.username

        shared_case = _create_case_direct(
            s,
            owner=owner,
            title="转为私密的敏感案件",
            visibility=CaseVisibility.TEAM,
            co_counsel=co,
        )
        assert shared_case.id is not None
        shared_case_id = shared_case.id

        # Schedule on shared case for localized risk_level check
        sched = ScheduleItem(
            case_id=shared_case_id,
            owner_id=owner.id,
            category="hearing",
            title="文案本地化校验庭审",
            start_time=datetime(2026, 9, 10, 1, 0, tzinfo=timezone.utc),
            end_time=datetime(2026, 9, 10, 2, 0, tzinfo=timezone.utc),
            risk_level=RiskLevel.NORMAL,
        )
        s.add(sched)
        s.commit()
        s.refresh(sched)
        sched_id = sched.id or 0

        owner_sess = AgentSession(user_id=owner.id, title="owner_sess", bound_case_id=shared_case_id)
        s.add(owner_sess)
        s.commit()
        s.refresh(owner_sess)
        registry = build_default_registry()
        own_ctx = ToolContext(db=s, current_user=owner, agent_session_id=owner_sess.id or 0)

        # Verify localized labels in proposals (no raw English enums like 'high'/'electronic')
        r_sched = await registry.execute(
            "propose_update_or_delete_schedule",
            own_ctx,
            {"operation": "update", "schedule_id": sched_id, "risk_level": "critical"},
        )
        assert r_sched.ok is True and r_sched.proposal is not None
        risk_changes = [c for c in r_sched.proposal["changes"] if c["label"] == "重要程度"]
        assert risk_changes and risk_changes[0]["old_value"] == "常规" and risk_changes[0]["new_value"] == "紧急"

        r_ev = await registry.execute(
            "propose_record_event_or_deadline",
            own_ctx,
            {
                "mode": "event",
                "case_id": shared_case_id,
                "event_type": "judgment_served",
                "event_date": "2026-09-01",
                "service_method": "announcement_30",
            },
        )
        assert r_ev.ok is True and r_ev.proposal is not None
        svc_changes = [c for c in r_ev.proposal["changes"] if c["label"] == "送达方式"]
        assert svc_changes and "公告送达" in svc_changes[0]["new_value"]

    owner_hdr = _auth_headers(client, owner_name, owner_pw)
    co_hdr = _auth_headers(client, co_name, co_pw)

    # Co-counsel creates a session bound to shared_case while it is TEAM
    cr = client.post(
        "/api/agent/sessions",
        json={"title": "协办绑定会话", "bound_case_id": shared_case_id, "selected_model_id": "deleted-old-model"},
        headers=co_hdr,
    )
    assert cr.status_code == 201, cr.text
    co_sess_id = cr.json()["id"]
    assert cr.json()["bound_case_title"] == "转为私密的敏感案件"

    # Owner converts shared_case to PRIVATE (revoking co-counsel access)
    patch_priv = client.patch(
        f"/api/cases/{shared_case_id}",
        json={"visibility": "private"},
        headers=owner_hdr,
    )
    assert patch_priv.status_code == 200, patch_priv.text

    # Co-counsel MUST NOT see bound_case_title or bound_case_id anymore in list/patch/messages!
    ls_resp = client.get("/api/agent/sessions", headers=co_hdr)
    assert ls_resp.status_code == 200
    target_row = next(r for r in ls_resp.json() if r["id"] == co_sess_id)
    assert target_row["bound_case_id"] is None
    assert target_row["bound_case_title"] is None

    msg_resp = client.get(f"/api/agent/sessions/{co_sess_id}/messages", headers=co_hdr)
    assert msg_resp.status_code == 200
    assert msg_resp.json()["session"]["bound_case_id"] is None
    assert msg_resp.json()["session"]["bound_case_title"] is None

    patch_sess = client.patch(
        f"/api/agent/sessions/{co_sess_id}",
        json={"title": "改名验证"},
        headers=co_hdr,
    )
    assert patch_sess.status_code == 200
    assert patch_sess.json()["bound_case_id"] is None
    assert patch_sess.json()["bound_case_title"] is None

    # Stale session selected_model_id ('deleted-old-model') falls back to default model cleanly
    fake_gw = _ScriptedFakeGateway([])
    app.dependency_overrides[get_agent_gateway] = lambda: fake_gw
    stream_resp = client.post(
        f"/api/agent/sessions/{co_sess_id}/messages/stream",
        json={"content": "测试过期模型回退"},
        headers=co_hdr,
    )
    assert stream_resp.status_code == 200, stream_resp.text
    events = _parse_sse_lines(stream_resp.text)
    assert events[-1][0] == "done"
    assert events[-1][1]["model_id"] == "claude-sonnet-4-5"

    # Disambiguated provider_id::model_id is preserved in session.selected_model_id
    stream_resp2 = client.post(
        f"/api/agent/sessions/{co_sess_id}/messages/stream",
        json={"content": "指定服务商前缀模型", "model_id": "prov-openai::deepseek-reasoner"},
        headers=co_hdr,
    )
    assert stream_resp2.status_code == 200
    with Session(engine) as s:
        sess_db = s.get(AgentSession, co_sess_id)
        assert sess_db is not None
        assert sess_db.selected_model_id == "prov-openai::deepseek-reasoner"


# ---------------------------------------------------------------------------
# 8. Dynamic Per-Model Thinking Levels API Exposure, Legacy Aliases & Graceful Fallback
# ---------------------------------------------------------------------------
def test_dynamic_thinking_levels_api_and_graceful_fallback(
    client: TestClient, clean_agent_config: None
) -> None:
    with Session(engine) as s:
        admin, admin_pw = _create_user(s, role=SystemRole.ADMIN, prefix="tl_adm")
        lawyer, lawyer_pw = _create_user(s, role=SystemRole.LAWYER, prefix="tl_law")
        admin_un, lawyer_un = admin.username, lawyer.username

    admin_hdr = _auth_headers(client, admin_un, admin_pw)
    lawyer_hdr = _auth_headers(client, lawyer_un, lawyer_pw)

    # Admin configures models with different thinking capabilities (inferred & explicit)
    put_resp = client.put(
        "/api/agent/admin/config",
        json={
            "assistant_enabled": True,
            "default_model_id": "deepseek-flash",
            "providers": [
                {
                    "id": "p-ds",
                    "label": "DeepSeek",
                    "protocol": "openai_compatible",
                    "base_url": "https://api.deepseek.com/v1",
                    "api_key": "sk-ds-test-key",
                    "models": [
                        {
                            "id": "deepseek-flash",
                            "label": "DeepSeek-V4.1-Flash",
                            "supports_thinking": True,
                            "supports_vision": True,
                        },
                        {
                            "id": "deepseek-reasoner",
                            "label": "DeepSeek Reasoner",
                            "supports_thinking": True,
                            "supports_vision": False,
                        },
                        {
                            "id": "gpt-4o-mini",
                            "label": "GPT-4o Mini",
                            "supports_thinking": False,
                            "supports_vision": True,
                        },
                        {
                            "id": "custom-think",
                            "label": "Custom Think",
                            "supports_thinking": True,
                            "supports_vision": False,
                            "thinking_levels": ["auto", "low", "max"],
                        },
                    ],
                },
                {
                    "id": "p-ant",
                    "label": "Anthropic",
                    "protocol": "anthropic",
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-ant-test-key",
                    "models": [
                        {
                            "id": "claude-opus-4-6",
                            "label": "Claude Opus 4.6",
                            "supports_thinking": True,
                            "supports_vision": True,
                        }
                    ],
                },
            ],
        },
        headers=admin_hdr,
    )
    assert put_resp.status_code == 200, put_resp.text
    cfg_body = put_resp.json()
    ds_models = {m["id"]: m for m in cfg_body["providers"][0]["models"]}
    assert ds_models["custom-think"]["thinking_levels"] == ["auto", "low", "max"]

    # GET /api/agent/status exposes dynamic per-model thinking_levels options
    st_resp = client.get("/api/agent/status", headers=lawyer_hdr)
    assert st_resp.status_code == 200, st_resp.text
    models_by_id = {m["id"]: m for m in st_resp.json()["models"]}

    assert [o["value"] for o in models_by_id["deepseek-flash"]["thinking_levels"]] == [
        "auto",
        "off",
        "high",
    ]
    assert [o["label"] for o in models_by_id["deepseek-flash"]["thinking_levels"]] == [
        "自动",
        "关闭",
        "高",
    ]
    assert [o["value"] for o in models_by_id["deepseek-reasoner"]["thinking_levels"]] == ["auto"]
    assert models_by_id["gpt-4o-mini"]["thinking_levels"] == []
    assert [o["value"] for o in models_by_id["custom-think"]["thinking_levels"]] == [
        "auto",
        "low",
        "max",
    ]
    assert [o["value"] for o in models_by_id["claude-opus-4-6"]["thinking_levels"]] == [
        "auto",
        "off",
        "low",
        "medium",
        "high",
        "max",
    ]

    # Legacy alias 'deep' -> normalized to 'high' (valid for deepseek-flash)
    cr = client.post(
        "/api/agent/sessions",
        json={"title": "思考档位测试", "selected_model_id": "deepseek-flash", "thinking_level": "deep"},
        headers=lawyer_hdr,
    )
    assert cr.status_code == 201, cr.text
    sess_id = cr.json()["id"]
    assert cr.json()["thinking_level"] == "high"

    # Legacy alias 'balanced' -> 'medium' is unsupported on deepseek-flash -> gracefully falls back to 'auto'
    patch_resp = client.patch(
        f"/api/agent/sessions/{sess_id}",
        json={"thinking_level": "balanced"},
        headers=lawyer_hdr,
    )
    assert patch_resp.status_code == 200, patch_resp.text
    assert patch_resp.json()["thinking_level"] == "auto"

    # Streaming with unsupported level ('max') or invalid string ('super-turbo') gracefully falls back without 400/422
    fake_gw = _ScriptedFakeGateway([])
    app.dependency_overrides[get_agent_gateway] = lambda: fake_gw

    r1 = client.post(
        f"/api/agent/sessions/{sess_id}/messages/stream",
        json={"content": "测试不支持档位回退", "model_id": "deepseek-flash", "thinking_level": "max"},
        headers=lawyer_hdr,
    )
    assert r1.status_code == 200, r1.text
    assert fake_gw.recorded_calls[0]["thinking_level"] == "auto"

    r2 = client.post(
        f"/api/agent/sessions/{sess_id}/messages/stream",
        json={"content": "测试非法字符串兜底", "model_id": "deepseek-flash", "thinking_level": "super-turbo"},
        headers=lawyer_hdr,
    )
    assert r2.status_code == 200, r2.text
    assert fake_gw.recorded_calls[1]["thinking_level"] == "auto"

    # Streaming with supported 'max' on claude-opus-4-6 passes 'max' through cleanly
    r3 = client.post(
        f"/api/agent/sessions/{sess_id}/messages/stream",
        json={"content": "测试极致档位透传", "model_id": "claude-opus-4-6", "thinking_level": "max"},
        headers=lawyer_hdr,
    )
    assert r3.status_code == 200, r3.text
    assert fake_gw.recorded_calls[2]["thinking_level"] == "max"


# ---------------------------------------------------------------------------
# 9. Attachments OCR Delegates to Local-First + Vision-LLM Fallback
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_attachments_extract_pages_uses_local_first_ocr_with_vlm_fallback(
    isolated_cases_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agent.attachments import extract_file_pages
    from app.services import ocr_service

    calls: list[int] = []

    async def _fake_ocr_local_first(
        images_png: list[bytes], **kwargs: Any
    ) -> tuple[str, str]:
        calls.append(len(images_png))
        return "民事判决书 案号（2026）粤01民初1234号 手写补录文字", "vlm"

    monkeypatch.setattr(ocr_service, "ocr_images_local_first", _fake_ocr_local_first)

    pdf_path = isolated_cases_root / "scanned_handwriting.pdf"
    pdf_path.write_bytes(_make_sample_pdf_bytes())
    pdf_res = await extract_file_pages(pdf_path, start_page=1, max_pages=2)
    assert pdf_res.total_pages == 1
    assert pdf_res.pages[0].source == "vlm"
    assert "手写补录文字" in pdf_res.pages[0].text

    img_path = isolated_cases_root / "handwriting.png"
    img_path.write_bytes(_make_sample_png_bytes())
    img_res = await extract_file_pages(img_path, start_page=1, max_pages=1)
    assert img_res.total_pages == 1
    assert img_res.pages[0].source == "vlm"
    assert "手写补录文字" in img_res.pages[0].text
    assert len(calls) == 2
