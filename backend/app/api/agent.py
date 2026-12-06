"""Native AI Assistant & Admin AI Configuration API (/api/agent)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlmodel import Session, col, select

from app.agent.attachments import (
    AttachmentError,
    AttachmentPublicInfo,
    cleanup_session_attachments,
    list_session_attachments,
    save_session_attachment,
    to_public_info,
)
from app.agent.config_service import (
    coerce_thinking_level_for_model,
    get_agent_config,
    is_assistant_enabled,
    resolve_model,
    resolve_provider_credentials,
    serialize_admin_config,
    serialize_public_status,
    update_agent_config,
)
from app.agent.gateway import AgentLLMGateway, GatewayError
from app.agent.loop import run_agent_stream
from app.agent.registry import build_default_registry
from app.agent.schemas import (
    AgentAdminConfigRead,
    AgentStatusRead,
    FetchedModelInfo,
    ProtocolType,
    ProviderConfigInput,
    ProviderTestResult,
    ThinkingLevel,
    normalize_thinking_level,
)
from app.agent.tools_confirm import (
    cancel_proposal,
    confirm_proposal,
    serialize_proposal,
)
from app.core.security import (
    check_case_access,
    get_accessible_case_ids_filter,
    get_current_user,
    require_admin,
)
from app.database import get_session
from app.models.entities import (
    AgentMessage,
    AgentProposal,
    AgentSession,
    Case,
    User,
    utcnow,
)

router = APIRouter(prefix="/api/agent", tags=["agent"])


def get_agent_gateway() -> AgentLLMGateway:
    """FastAPI dependency returning the AgentLLMGateway instance (overridable in tests)."""
    return AgentLLMGateway()


# ---------------------------------------------------------------------------
# Request / Response Schemas (strictly typed for OpenAPI -> TypeScript export)
# ---------------------------------------------------------------------------
class AgentAdminConfigUpdate(BaseModel):
    assistant_enabled: Optional[bool] = None
    proactive_enabled: Optional[bool] = None
    default_model_id: Optional[str] = None
    providers: Optional[list[ProviderConfigInput]] = None


class ProviderFetchModelsRequest(BaseModel):
    provider_id: Optional[str] = None
    protocol: ProtocolType
    base_url: str = ""
    api_key: Optional[str] = None


class FetchModelsResponse(BaseModel):
    models: list[FetchedModelInfo]


class ProviderTestRequest(BaseModel):
    provider_id: Optional[str] = None
    protocol: ProtocolType
    base_url: str = ""
    api_key: Optional[str] = None
    model_id: str = Field(min_length=1, max_length=200)
    supports_thinking: bool = False


class AgentSessionCreate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=120)
    bound_case_id: Optional[int] = None
    selected_model_id: Optional[str] = None
    thinking_level: ThinkingLevel = "auto"

    @field_validator("thinking_level", mode="before")
    @classmethod
    def _coerce_thinking_level(cls, v: Any) -> ThinkingLevel:
        return normalize_thinking_level(None if v is None else str(v))


class AgentSessionUpdate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=120)
    bound_case_id: Optional[int] = None
    selected_model_id: Optional[str] = None
    thinking_level: Optional[ThinkingLevel] = None

    @field_validator("thinking_level", mode="before")
    @classmethod
    def _coerce_thinking_level(cls, v: Any) -> Optional[ThinkingLevel]:
        if v is None:
            return None
        return normalize_thinking_level(str(v))


class AgentSessionRead(BaseModel):
    id: int
    title: str
    bound_case_id: Optional[int] = None
    bound_case_title: Optional[str] = None
    selected_model_id: Optional[str] = None
    thinking_level: ThinkingLevel = "auto"
    created_at: datetime
    updated_at: datetime


class AgentSessionDeleteResponse(BaseModel):
    deleted_id: int


class AgentToolStepRead(BaseModel):
    call_id: str
    label: str
    ok: bool = True
    summary: str = ""


class AgentProposalChangeItem(BaseModel):
    label: str
    old_value: str
    new_value: str


class AgentProposalRead(BaseModel):
    id: int
    session_id: int
    action_type: str
    risk_level: Literal["normal", "destructive"]
    title: str
    summary: str
    changes: list[AgentProposalChangeItem] = Field(default_factory=list)
    impact_stats: Optional[dict[str, Any]] = None
    preview: Optional[dict[str, Any]] = None
    evidence_quote: Optional[str] = None
    status: Literal["pending", "confirmed", "cancelled", "expired"]
    is_expired: bool = False
    result: Optional[dict[str, Any]] = None
    created_at: str
    resolved_at: Optional[str] = None


class AgentMessageRead(BaseModel):
    id: int
    session_id: int
    role: Literal["user", "assistant"]
    content: str
    reasoning_text: Optional[str] = None
    tool_steps: list[AgentToolStepRead] = Field(default_factory=list)
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    model_id: Optional[str] = None
    protocol: Optional[str] = None
    created_at: datetime


class AgentSessionMessagesRead(BaseModel):
    session: AgentSessionRead
    messages: list[AgentMessageRead]
    proposals: list[AgentProposalRead]
    attachments: list[AttachmentPublicInfo]


class AgentMessageStreamRequest(BaseModel):
    content: str = Field(min_length=1, max_length=12000)
    model_id: Optional[str] = None
    thinking_level: Optional[ThinkingLevel] = None
    attachment_ids: list[str] = Field(default_factory=list)
    bound_case_id: Optional[int] = None

    @field_validator("thinking_level", mode="before")
    @classmethod
    def _coerce_thinking_level(cls, v: Any) -> Optional[ThinkingLevel]:
        if v is None:
            return None
        return normalize_thinking_level(str(v))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _require_assistant_enabled(session: Session) -> None:
    if not is_assistant_enabled(session):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="AI 助手尚未开启，请联系管理员在团队管理中启用",
        )


def _get_owned_session(
    db: Session,
    session_id: int,
    current_user: User,
) -> AgentSession:
    row = db.get(AgentSession, session_id)
    if row is None or row.id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    if row.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问他人的对话会话")
    return row


def _serialize_session(
    row: AgentSession,
    case_titles: dict[int, str],
    accessible_case_ids: Optional[set[int]] = None,
) -> AgentSessionRead:
    assert row.id is not None
    level = normalize_thinking_level(row.thinking_level)
    visible_case_id = row.bound_case_id
    if (
        visible_case_id is not None
        and accessible_case_ids is not None
        and visible_case_id not in accessible_case_ids
    ):
        visible_case_id = None
    return AgentSessionRead(
        id=row.id,
        title=row.title,
        bound_case_id=visible_case_id,
        bound_case_title=case_titles.get(visible_case_id) if visible_case_id else None,
        selected_model_id=row.selected_model_id,
        thinking_level=level,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _proposal_to_schema(proposal: AgentProposal) -> AgentProposalRead:
    raw = serialize_proposal(proposal)
    return AgentProposalRead.model_validate(raw)


# ---------------------------------------------------------------------------
# Status & Admin Configuration Endpoints
# ---------------------------------------------------------------------------
@router.get("/status", response_model=AgentStatusRead)
def get_agent_status(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> AgentStatusRead:
    """Return AI Assistant / Proactive Enrichment switches and safe available model list."""
    config = get_agent_config(session)
    return serialize_public_status(config)


@router.get("/admin/config", response_model=AgentAdminConfigRead)
def get_admin_agent_config(
    admin_user: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> AgentAdminConfigRead:
    """Admin-only view of global AI configuration (API keys masked, never plaintext)."""
    config = get_agent_config(session)
    return serialize_admin_config(config)


@router.put("/admin/config", response_model=AgentAdminConfigRead)
def put_admin_agent_config(
    payload: AgentAdminConfigUpdate,
    admin_user: User = Depends(require_admin),
    session: Session = Depends(get_session),
) -> AgentAdminConfigRead:
    """Admin-only update of AI feature switches, default model, and encrypted provider keys."""
    fields_set = payload.model_fields_set
    try:
        updated = update_agent_config(
            session,
            assistant_enabled=payload.assistant_enabled,
            proactive_enabled=payload.proactive_enabled,
            default_model_id=payload.default_model_id,
            default_model_id_provided=("default_model_id" in fields_set),
            providers=payload.providers,
            updated_by=admin_user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return serialize_admin_config(updated)


@router.post("/admin/providers/fetch-models", response_model=FetchModelsResponse)
async def admin_fetch_provider_models(
    payload: ProviderFetchModelsRequest,
    admin_user: User = Depends(require_admin),
    session: Session = Depends(get_session),
    gateway: AgentLLMGateway = Depends(get_agent_gateway),
) -> FetchModelsResponse:
    """Admin-only: fetch available models from a provider endpoint (with SSRF guard)."""
    try:
        base_url, api_key = resolve_provider_credentials(
            session,
            provider_id=payload.provider_id,
            protocol=payload.protocol,
            base_url=payload.base_url,
            api_key=payload.api_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请填写 API Key 或选择已保存密钥的服务商",
        )

    try:
        models = await gateway.fetch_models(payload.protocol, base_url, api_key)
    except (GatewayError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return FetchModelsResponse(models=models)


@router.post("/admin/providers/test", response_model=ProviderTestResult)
async def admin_test_provider(
    payload: ProviderTestRequest,
    admin_user: User = Depends(require_admin),
    session: Session = Depends(get_session),
    gateway: AgentLLMGateway = Depends(get_agent_gateway),
) -> ProviderTestResult:
    """Admin-only: test provider connectivity and native tool calling (with SSRF guard)."""
    try:
        base_url, api_key = resolve_provider_credentials(
            session,
            provider_id=payload.provider_id,
            protocol=payload.protocol,
            base_url=payload.base_url,
            api_key=payload.api_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请填写 API Key 或选择已保存密钥的服务商",
        )

    return await gateway.test_connection_and_tools(
        payload.protocol,
        base_url,
        api_key,
        payload.model_id,
        supports_thinking=payload.supports_thinking,
    )


# ---------------------------------------------------------------------------
# Session CRUD (strict per-user isolation)
# ---------------------------------------------------------------------------
@router.get("/sessions", response_model=list[AgentSessionRead])
def list_agent_sessions(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[AgentSessionRead]:
    """List the authenticated user's own AI assistant sessions."""
    assert current_user.id is not None
    rows = list(
        session.exec(
            select(AgentSession)
            .where(AgentSession.user_id == current_user.id)
            .order_by(col(AgentSession.updated_at).desc(), col(AgentSession.id).desc())
            .limit(100)
        ).all()
    )
    accessible_ids = get_accessible_case_ids_filter(current_user, session)
    case_ids = {
        r.bound_case_id
        for r in rows
        if r.bound_case_id is not None and r.bound_case_id in accessible_ids
    }
    case_titles: dict[int, str] = {}
    if case_ids:
        for c in session.exec(select(Case).where(col(Case.id).in_(case_ids))).all():
            if c.id is not None:
                case_titles[c.id] = c.case_title
    return [_serialize_session(r, case_titles, accessible_ids) for r in rows]


@router.post("/sessions", response_model=AgentSessionRead, status_code=status.HTTP_201_CREATED)
def create_agent_session(
    payload: Optional[AgentSessionCreate] = None,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> AgentSessionRead:
    """Create a new AI assistant session owned strictly by current_user."""
    assert current_user.id is not None
    _require_assistant_enabled(session)
    req = payload or AgentSessionCreate()

    case_titles: dict[int, str] = {}
    if req.bound_case_id is not None:
        c = check_case_access(session.get(Case, req.bound_case_id), current_user, session)
        if c.id is not None:
            case_titles[c.id] = c.case_title

    selected_mid = (req.selected_model_id or "").strip() or None
    effective_level = normalize_thinking_level(req.thinking_level)
    resolved_for_sess = resolve_model(session, selected_mid)
    if resolved_for_sess is not None:
        effective_level = coerce_thinking_level_for_model(
            effective_level, resolved_for_sess.thinking_levels
        )

    now = utcnow()
    row = AgentSession(
        user_id=current_user.id,
        title=(req.title or "").strip() or "新对话",
        bound_case_id=req.bound_case_id,
        selected_model_id=selected_mid,
        thinking_level=effective_level,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return _serialize_session(row, case_titles)


@router.patch("/sessions/{session_id}", response_model=AgentSessionRead)
def update_agent_session(
    session_id: int,
    payload: AgentSessionUpdate,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> AgentSessionRead:
    """Rename a session or update its bound case, preferred model, or thinking level."""
    row = _get_owned_session(session, session_id, current_user)
    updates = payload.model_dump(exclude_unset=True)

    if "title" in updates and updates["title"] is not None:
        cleaned = str(updates["title"]).strip()
        if not cleaned:
            raise HTTPException(status_code=400, detail="会话标题不能为空")
        row.title = cleaned[:120]

    accessible_ids = get_accessible_case_ids_filter(current_user, session)
    case_titles: dict[int, str] = {}
    if "bound_case_id" in updates:
        new_cid = updates["bound_case_id"]
        if new_cid is None:
            row.bound_case_id = None
        else:
            c = check_case_access(session.get(Case, int(new_cid)), current_user, session)
            row.bound_case_id = c.id
            if c.id is not None:
                accessible_ids.add(c.id)
                case_titles[c.id] = c.case_title
    elif row.bound_case_id is not None and row.bound_case_id in accessible_ids:
        c = session.get(Case, row.bound_case_id)
        if c is not None and c.id is not None:
            case_titles[c.id] = c.case_title

    if "selected_model_id" in updates:
        raw_mid = updates["selected_model_id"]
        row.selected_model_id = str(raw_mid).strip() if raw_mid else None

    if "thinking_level" in updates and updates["thinking_level"] is not None:
        next_level = normalize_thinking_level(updates["thinking_level"])
        resolved_for_sess = resolve_model(session, row.selected_model_id)
        if resolved_for_sess is not None:
            next_level = coerce_thinking_level_for_model(
                next_level, resolved_for_sess.thinking_levels
            )
        row.thinking_level = next_level
    elif "selected_model_id" in updates:
        resolved_for_sess = resolve_model(session, row.selected_model_id)
        if resolved_for_sess is not None:
            row.thinking_level = coerce_thinking_level_for_model(
                row.thinking_level, resolved_for_sess.thinking_levels
            )

    row.updated_at = utcnow()
    session.add(row)
    session.commit()
    session.refresh(row)
    return _serialize_session(row, case_titles, accessible_ids)


@router.delete("/sessions/{session_id}", response_model=AgentSessionDeleteResponse)
def delete_agent_session(
    session_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> AgentSessionDeleteResponse:
    """Delete a user's own session along with its messages, proposals, and temp attachments."""
    assert current_user.id is not None
    row = _get_owned_session(session, session_id, current_user)

    for msg in session.exec(
        select(AgentMessage).where(AgentMessage.session_id == session_id)
    ).all():
        session.delete(msg)
    for prop in session.exec(
        select(AgentProposal).where(AgentProposal.session_id == session_id)
    ).all():
        session.delete(prop)
    session.flush()
    session.delete(row)
    session.commit()

    cleanup_session_attachments(user_id=current_user.id, session_id=session_id)
    return AgentSessionDeleteResponse(deleted_id=session_id)


# ---------------------------------------------------------------------------
# Messages, Attachments & SSE Streaming Chat
# ---------------------------------------------------------------------------
@router.get("/sessions/{session_id}/messages", response_model=AgentSessionMessagesRead)
def get_agent_session_messages(
    session_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> AgentSessionMessagesRead:
    """Return conversation messages (with thinking text & non-technical tool summaries) and proposals."""
    assert current_user.id is not None
    row = _get_owned_session(session, session_id, current_user)

    accessible_ids = get_accessible_case_ids_filter(current_user, session)
    case_titles: dict[int, str] = {}
    if row.bound_case_id is not None and row.bound_case_id in accessible_ids:
        c = session.get(Case, row.bound_case_id)
        if c is not None and c.id is not None:
            case_titles[c.id] = c.case_title

    raw_msgs = list(
        session.exec(
            select(AgentMessage)
            .where(AgentMessage.session_id == session_id)
            .order_by(col(AgentMessage.id).asc())
        ).all()
    )

    registry = build_default_registry()
    tool_result_map: dict[str, tuple[bool, str]] = {}
    for m in raw_msgs:
        if m.role == "tool" and m.tool_call_id:
            ok_flag = True
            summary = ""
            try:
                parsed = json.loads(m.content or "{}")
                if isinstance(parsed, dict):
                    ok_flag = bool(parsed.get("ok", True))
                    if isinstance(parsed.get("_display_summary"), str):
                        summary = parsed["_display_summary"][:80]
                    elif not ok_flag and parsed.get("error"):
                        summary = str(parsed["error"])[:80]
            except json.JSONDecodeError:
                pass
            tool_result_map[m.tool_call_id] = (ok_flag, summary)

    messages_out: list[AgentMessageRead] = []
    for m in raw_msgs:
        if m.id is None or m.role not in ("user", "assistant"):
            continue
        steps: list[AgentToolStepRead] = []
        for tc in (m.tool_calls_json or []):
            if not isinstance(tc, dict):
                continue
            call_id = str(tc.get("id") or "")
            tool_name = str(tc.get("name") or "")
            reg = registry.get(tool_name)
            label = reg.display_title if reg else "处理操作"
            ok_flag, step_hint = tool_result_map.get(call_id, (True, ""))
            summary = step_hint if step_hint else ("" if ok_flag else "执行失败")
            steps.append(
                AgentToolStepRead(
                    call_id=call_id,
                    label=label,
                    ok=ok_flag,
                    summary=summary,
                )
            )
        messages_out.append(
            AgentMessageRead(
                id=m.id,
                session_id=m.session_id,
                role=m.role,  # type: ignore[arg-type]
                content=m.content,
                reasoning_text=m.reasoning_text,
                tool_steps=steps,
                attachments=list(m.attachments_json or []),
                model_id=m.model_id,
                protocol=m.protocol,
                created_at=m.created_at,
            )
        )

    proposals_rows = list(
        session.exec(
            select(AgentProposal)
            .where(
                AgentProposal.session_id == session_id,
                AgentProposal.user_id == current_user.id,
            )
            .order_by(col(AgentProposal.id).asc())
        ).all()
    )
    proposals_out = [_proposal_to_schema(p) for p in proposals_rows]

    att_records = list_session_attachments(user_id=current_user.id, session_id=session_id)
    attachments_out = [to_public_info(rec) for rec in att_records]

    return AgentSessionMessagesRead(
        session=_serialize_session(row, case_titles, accessible_ids),
        messages=messages_out,
        proposals=proposals_out,
        attachments=attachments_out,
    )


@router.post(
    "/sessions/{session_id}/attachments",
    response_model=AttachmentPublicInfo,
    status_code=status.HTTP_201_CREATED,
)
async def upload_session_attachment(
    session_id: int,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> AttachmentPublicInfo:
    """Upload a temporary PDF or image attachment isolated to (current_user, session_id)."""
    assert current_user.id is not None
    _require_assistant_enabled(session)
    _get_owned_session(session, session_id, current_user)

    raw_bytes = await file.read()
    try:
        rec = save_session_attachment(
            user_id=current_user.id,
            session_id=session_id,
            filename=file.filename or "upload.pdf",
            data=raw_bytes,
        )
    except AttachmentError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return to_public_info(rec)


@router.post("/sessions/{session_id}/messages/stream")
async def stream_agent_message(
    session_id: int,
    payload: AgentMessageStreamRequest,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
    gateway: AgentLLMGateway = Depends(get_agent_gateway),
) -> StreamingResponse:
    """Stream an AI assistant turn with native tool calling & reasoning via SSE."""
    _require_assistant_enabled(session)
    agent_session = _get_owned_session(session, session_id, current_user)

    explicit_model_id = (payload.model_id or "").strip()
    requested_model_id = explicit_model_id or (agent_session.selected_model_id or "").strip() or None
    resolved_model = resolve_model(session, requested_model_id)
    if resolved_model is None and not explicit_model_id:
        # Stale session selected_model_id (e.g. removed by admin) -> fall back to default model
        resolved_model = resolve_model(session, None)
        requested_model_id = None
    if resolved_model is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="尚未配置可用模型，请联系管理员完成 AI 服务商与模型设置",
        )

    selected_model_key = (
        requested_model_id
        if requested_model_id and "::" in requested_model_id
        else resolved_model.model_id
    )

    if payload.bound_case_id is not None:
        check_case_access(session.get(Case, payload.bound_case_id), current_user, session)

    raw_level = payload.thinking_level or agent_session.thinking_level or "auto"
    thinking_level = coerce_thinking_level_for_model(
        raw_level, resolved_model.thinking_levels
    )

    generator = run_agent_stream(
        db=session,
        agent_session=agent_session,
        current_user=current_user,
        model=resolved_model,
        selected_model_key=selected_model_key,
        user_content=payload.content,
        thinking_level=thinking_level,
        attachment_ids=payload.attachment_ids,
        bound_case_id=payload.bound_case_id,
        gateway=gateway,
    )
    return StreamingResponse(
        generator,
        media_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Proposal Confirmation & Cancellation Endpoints
# ---------------------------------------------------------------------------
@router.post("/proposals/{proposal_id}/confirm", response_model=AgentProposalRead)
def confirm_agent_proposal(
    proposal_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> AgentProposalRead:
    """Confirm and atomically execute a pending proposal (owner-only, 24h TTL, re-checked RBAC)."""
    _require_assistant_enabled(session)
    updated = confirm_proposal(session, proposal_id, current_user)
    return _proposal_to_schema(updated)


@router.post("/proposals/{proposal_id}/cancel", response_model=AgentProposalRead)
def cancel_agent_proposal(
    proposal_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> AgentProposalRead:
    """Cancel a pending proposal owned by the current user."""
    updated = cancel_proposal(session, proposal_id, current_user)
    return _proposal_to_schema(updated)
