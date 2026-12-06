"""Lightweight native ReAct loop with 6-round cap, reasoning persistence, and SSE streaming."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlmodel import Session, col, select

from app.agent.attachments import (
    AttachmentError,
    AttachmentRecord,
    extract_file_pages,
    get_session_attachment,
    read_image_as_base64,
    summarize_attachment_for_context,
)
from app.agent.config_service import coerce_thinking_level_for_model
from app.agent.gateway import AgentLLMGateway, GatewayError
from app.agent.registry import ToolContext, ToolRegistry, build_default_registry
from app.agent.schemas import (
    GatewayTurnResult,
    ImageAttachment,
    ProtocolType,
    ReasoningState,
    ResolvedModel,
    ThinkingLevel,
    ToolCallItem,
    UnifiedMessage,
)
from app.core.security import check_case_access
from app.models.entities import (
    AgentMessage,
    AgentSession,
    Case,
    User,
    utcnow,
)
from app.services import file_bridge

logger = logging.getLogger(__name__)

MAX_REACT_ROUNDS = 6
MAX_HISTORY_MESSAGES = 40
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def build_system_prompt(
    *,
    current_user: User,
    bound_case: Optional[Case] = None,
) -> str:
    now_sh = datetime.now(SHANGHAI_TZ)
    lines = [
        "你是 LawTeam-OS 办案助手，协助律所律师与助理处理案件、日程、法定期限与收件箱事务。",
        f"当前时间：{now_sh.strftime('%Y-%m-%d %H:%M')}（Asia/Shanghai）。",
        f"当前用户：{current_user.full_name}（角色：{current_user.system_role.value}）。",
        "",
        "表达风格（严格遵守）：",
        "- 克制、直接，像资深律所同事沟通，直给结论与关键事实。",
        "- 禁止 AI 客套腔和废话（禁用「好的，没问题」「我先帮您检索一下」「几点说明」「如果您需要我还可以为您…」等）。",
        "- 调用确认提议工具生成待确认卡片后，正文只用一句简短的话说明待确认事项，绝不要用 Markdown 表格或列表重复复述确认卡片里已有的字段。",
        "- 不向用户暴露内部字段名、英文工具名、规则代码或原始 JSON。",
        "",
        "业务与安全约束：",
        "1. 严禁自行心算或凭记忆推算法定期限到期日；涉及程序事件期限或规则外自定义期限，必须调用工具由系统确定性期限引擎按中国法定节假日/调休表计算。",
        "2. 案件建改、单案永久删除、日程修改/删除、录入事件/期限、确认收件箱入案、归档附件、修改个人或团队设置等中高风险操作，必须调用对应确认提议工具生成确认卡片，待用户确认后生效。",
        "3. 新建日程与切换完成状态可直接调用工具执行；如返回同日 ±2 小时撞期提示，务必直接提醒。",
        "4. 用户上传 PDF 或图片附件时，优先调用文书读取工具核对原文，并在确认卡片附上关键原文摘录。",
    ]
    if bound_case is not None and bound_case.id is not None:
        lines.extend(
            [
                "",
                "当前会话已关联案件：",
                f"- 案件编号(case_id)：{bound_case.id}",
                f"- 案件名称：{bound_case.case_title}",
                f"- 案号：{bound_case.case_number or '未填'}",
                f"- 类别与阶段：{bound_case.case_category.value} / {bound_case.procedure_subtype} / {bound_case.current_stage}",
                f"- 委托人：{bound_case.client_name}",
            ]
        )
    return "\n".join(lines)


def _deserialize_reasoning_state(raw: Optional[dict[str, Any]]) -> Optional[ReasoningState]:
    if not raw or not isinstance(raw, dict):
        return None
    try:
        return ReasoningState.model_validate(raw)
    except Exception:  # noqa: BLE001
        return None


def _deserialize_tool_calls(raw: Optional[list[dict[str, Any]]]) -> list[ToolCallItem]:
    if not raw or not isinstance(raw, list):
        return []
    out: list[ToolCallItem] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            out.append(ToolCallItem.model_validate(item))
        except Exception:  # noqa: BLE001
            continue
    return out


def _sanitize_history_for_protocol(
    rows: list[AgentMessage],
    *,
    target_protocol: ProtocolType,
) -> list[UnifiedMessage]:
    """Convert persisted AgentMessage rows into UnifiedMessages.

    - Same protocol within tool loop: preserves reasoning_state verbatim.
    - Cross-protocol model switch: strips vendor-specific encrypted signatures/blocks
      while keeping standard text, tool calls, and tool results so chat never fails with 400.
    """
    # Find index of the latest user turn so DeepSeek/OpenAI-compat old reasoning_content
    # from previous user turns is stripped cleanly, while current turn tool loop stays intact.
    last_user_idx = -1
    for idx, row in enumerate(rows):
        if row.role == "user":
            last_user_idx = idx

    messages: list[UnifiedMessage] = []
    for idx, row in enumerate(rows):
        role = row.role
        if role not in ("user", "assistant", "tool"):
            continue
        tool_calls = _deserialize_tool_calls(row.tool_calls_json)
        reasoning_state = _deserialize_reasoning_state(row.reasoning_state_json)

        # Cross-protocol switch: drop incompatible vendor reasoning state
        if reasoning_state is not None and reasoning_state.protocol != target_protocol:
            reasoning_state = None
        # For openai_compatible (e.g. DeepSeek), strip reasoning_state from earlier user turns
        if (
            reasoning_state is not None
            and target_protocol == "openai_compatible"
            and idx < last_user_idx
        ):
            reasoning_state = None

        row_protocol: Optional[ProtocolType] = None
        if row.protocol in ("openai_responses", "openai_compatible", "anthropic", "gemini"):
            row_protocol = row.protocol  # type: ignore[assignment]

        messages.append(
            UnifiedMessage(
                role=role,  # type: ignore[arg-type]
                content=row.content or "",
                tool_calls=tool_calls,
                tool_call_id=row.tool_call_id,
                reasoning_text=row.reasoning_text if idx >= last_user_idx else None,
                reasoning_state=reasoning_state,
                protocol=row_protocol if row_protocol == target_protocol else None,
                model_id=row.model_id,
            )
        )
    return messages


def format_sse_event(event_type: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event_type}\ndata: {payload}\n\n"


async def _prepare_user_attachments(
    *,
    user_id: int,
    session_id: int,
    attachment_ids: list[str],
    supports_vision: bool,
) -> tuple[list[dict[str, Any]], list[ImageAttachment], str]:
    """Resolve user-uploaded session attachments into metadata, optional vision images, and text hints."""
    attachments_meta: list[dict[str, Any]] = []
    vision_images: list[ImageAttachment] = []
    extra_notes: list[str] = []

    for raw_id in attachment_ids:
        att_id = str(raw_id or "").strip()
        if not att_id:
            continue
        try:
            rec: AttachmentRecord = get_session_attachment(
                user_id=user_id,
                session_id=session_id,
                attachment_id=att_id,
            )
        except AttachmentError as exc:
            raise ValueError(f"附件校验失败：{exc}") from exc

        attachments_meta.append(summarize_attachment_for_context(rec))

        if rec.is_image:
            if supports_vision:
                media_type, b64 = read_image_as_base64(rec)
                vision_images.append(ImageAttachment(media_type=media_type, data_base64=b64))
                extra_notes.append(
                    f"[已附图片：{rec.file_name}，attachment_id={rec.attachment_id}]"
                )
            else:
                # Model doesn't support vision -> automatically run local OCR fallback
                resolved = file_bridge.resolve_safe_path(rec.rel_path, must_exist=True)
                ocr_res = await extract_file_pages(resolved, start_page=1, max_pages=1)
                ocr_text = ocr_res.pages[0].text if ocr_res.pages else ""
                extra_notes.append(
                    f"[已附图片：{rec.file_name}，attachment_id={rec.attachment_id}，本地 OCR 转录内容：\n{ocr_text or '（未识别到文字）'}]"
                )
        else:
            extra_notes.append(
                f"[已附 PDF 文件：{rec.file_name}，共 {rec.page_count or '未知'} 页，attachment_id={rec.attachment_id}，可调用 read_document_pages 按 attachment_id 分页读取正文]"
            )

    hint_block = "\n".join(extra_notes)
    return attachments_meta, vision_images, hint_block


async def run_agent_stream(
    *,
    db: Session,
    agent_session: AgentSession,
    current_user: User,
    model: ResolvedModel,
    user_content: str,
    selected_model_key: Optional[str] = None,
    thinking_level: str = "auto",
    attachment_ids: Optional[list[str]] = None,
    bound_case_id: Optional[int] = None,
    gateway: Optional[AgentLLMGateway] = None,
    registry: Optional[ToolRegistry] = None,
) -> AsyncIterator[str]:
    """Run up to MAX_REACT_ROUNDS of native tool calling and yield formatted SSE events.

    Emitted SSE event types:
    - reasoning_delta: {delta}
    - tool_start: {call_id, label, tier}
    - tool_done: {call_id, label, ok, summary}
    - proposal: {proposal}
    - text_delta: {delta}
    - done: {message_id, session_id, title, model_id, protocol, rounds}
    - error: {message}
    """
    assert agent_session.id is not None
    assert current_user.id is not None

    llm = gateway or AgentLLMGateway()
    tool_registry = registry or build_default_registry()

    try:
        # Resolve bound case (if provided or already on session) with strict access check
        effective_case_id = (
            bound_case_id if bound_case_id is not None else agent_session.bound_case_id
        )
        bound_case: Optional[Case] = None
        if effective_case_id is not None:
            if bound_case_id is not None:
                bound_case = check_case_access(
                    db.get(Case, effective_case_id), current_user, db
                )
                if agent_session.bound_case_id != bound_case.id:
                    agent_session.bound_case_id = bound_case.id
            else:
                # Session had a previously bound case: if access was revoked (e.g. turned PRIVATE),
                # silently unbind instead of leaking or blocking chat
                try:
                    bound_case = check_case_access(
                        db.get(Case, effective_case_id), current_user, db
                    )
                except Exception:  # noqa: BLE001
                    bound_case = None
                    agent_session.bound_case_id = None

        # Remember model & thinking preference on the session (preserve provider::model disambiguation)
        effective_thinking: ThinkingLevel = coerce_thinking_level_for_model(
            thinking_level, model.thinking_levels
        )
        agent_session.selected_model_id = selected_model_key or model.model_id
        agent_session.thinking_level = effective_thinking
        if agent_session.title == "新对话" and user_content.strip():
            agent_session.title = user_content.strip().splitlines()[0][:36]
        agent_session.updated_at = utcnow()
        db.add(agent_session)

        # Prepare user attachments
        att_meta, vision_images, att_hint = await _prepare_user_attachments(
            user_id=current_user.id,
            session_id=agent_session.id,
            attachment_ids=attachment_ids or [],
            supports_vision=model.supports_vision,
        )

        # Persist user message
        user_msg_row = AgentMessage(
            session_id=agent_session.id,
            role="user",
            content=user_content.strip(),
            attachments_json=att_meta or None,
            model_id=model.model_id,
            protocol=model.protocol,
        )
        db.add(user_msg_row)
        db.commit()
        db.refresh(user_msg_row)

        # Load recent history including the newly persisted user message
        history_rows = list(
            db.exec(
                select(AgentMessage)
                .where(AgentMessage.session_id == agent_session.id)
                .order_by(col(AgentMessage.id).asc())
            ).all()
        )
        if len(history_rows) > MAX_HISTORY_MESSAGES:
            history_rows = history_rows[-MAX_HISTORY_MESSAGES:]

        unified_messages = _sanitize_history_for_protocol(
            history_rows, target_protocol=model.protocol
        )
        # Attach vision images & attachment hints onto the latest user message in memory
        if unified_messages and unified_messages[-1].role == "user":
            if att_hint:
                base_txt = unified_messages[-1].content
                unified_messages[-1].content = f"{base_txt}\n\n{att_hint}".strip()
            if vision_images:
                unified_messages[-1].images = vision_images

        system_prompt = build_system_prompt(
            current_user=current_user,
            bound_case=bound_case,
        )
        tool_defs = tool_registry.get_definitions()
        tool_ctx = ToolContext(
            db=db,
            current_user=current_user,
            agent_session_id=agent_session.id,
            bound_case_id=bound_case.id if bound_case else None,
        )

        last_assistant_msg_id: Optional[int] = None
        rounds_executed = 0

        for round_idx in range(1, MAX_REACT_ROUNDS + 1):
            rounds_executed = round_idx
            turn_result: Optional[GatewayTurnResult] = None
            streamed_text_parts: list[str] = []
            streamed_reasoning_parts: list[str] = []

            async for ev in llm.stream_turn(
                model,
                unified_messages,
                system_prompt=system_prompt,
                tools=tool_defs,
                thinking_level=effective_thinking,
            ):
                if ev.type == "reasoning_delta" and ev.delta:
                    streamed_reasoning_parts.append(ev.delta)
                    yield format_sse_event("reasoning_delta", {"delta": ev.delta})
                elif ev.type == "text_delta" and ev.delta:
                    streamed_text_parts.append(ev.delta)
                    yield format_sse_event("text_delta", {"delta": ev.delta})
                elif ev.type == "done" and ev.result is not None:
                    turn_result = ev.result

            if turn_result is None:
                turn_result = GatewayTurnResult(
                    text="".join(streamed_text_parts),
                    reasoning_text="".join(streamed_reasoning_parts),
                    tool_calls=[],
                    reasoning_state=None,
                    protocol=model.protocol,
                    model_id=model.model_id,
                )

            assistant_text = turn_result.text or "".join(streamed_text_parts)
            reasoning_text = turn_result.reasoning_text or "".join(streamed_reasoning_parts)
            tool_calls = list(turn_result.tool_calls or [])
            reasoning_state_dict = (
                turn_result.reasoning_state.model_dump()
                if turn_result.reasoning_state is not None
                else None
            )

            # Persist assistant turn with full reasoning_text & reasoning_state_json
            assistant_row = AgentMessage(
                session_id=agent_session.id,
                role="assistant",
                content=assistant_text,
                reasoning_text=reasoning_text or None,
                reasoning_state_json=reasoning_state_dict,
                tool_calls_json=[tc.model_dump() for tc in tool_calls] if tool_calls else None,
                model_id=model.model_id,
                protocol=model.protocol,
            )
            db.add(assistant_row)
            agent_session.updated_at = utcnow()
            db.add(agent_session)
            db.commit()
            db.refresh(assistant_row)
            last_assistant_msg_id = assistant_row.id

            # Append assistant message into active loop memory (preserving reasoning_state!)
            unified_messages.append(
                UnifiedMessage(
                    role="assistant",
                    content=assistant_text,
                    tool_calls=tool_calls,
                    reasoning_text=reasoning_text or None,
                    reasoning_state=turn_result.reasoning_state,
                    protocol=model.protocol,
                    model_id=model.model_id,
                )
            )

            # No tool calls -> final answer complete
            if not tool_calls:
                break

            # Execute each tool call sequentially with mandatory current_user context
            for tc in tool_calls:
                reg_tool = tool_registry.get(tc.name)
                label = reg_tool.display_title if reg_tool else "处理请求"
                tier = reg_tool.tier if reg_tool else "read"

                yield format_sse_event(
                    "tool_start",
                    {
                        "call_id": tc.id,
                        "label": label,
                        "tier": tier,
                    },
                )

                exec_res = await tool_registry.execute(tc.name, tool_ctx, tc.arguments)

                step_summary = exec_res.display_summary or ("" if exec_res.ok else "执行失败")
                yield format_sse_event(
                    "tool_done",
                    {
                        "call_id": tc.id,
                        "label": label,
                        "ok": exec_res.ok,
                        "summary": step_summary,
                    },
                )

                if exec_res.proposal is not None:
                    yield format_sse_event("proposal", {"proposal": exec_res.proposal})

                tool_payload_str = json.dumps(
                    {
                        "ok": exec_res.ok,
                        "_display_summary": step_summary,
                        **exec_res.data,
                    },
                    ensure_ascii=False,
                )
                tool_msg_row = AgentMessage(
                    session_id=agent_session.id,
                    role="tool",
                    content=tool_payload_str,
                    tool_call_id=tc.id,
                    model_id=model.model_id,
                    protocol=model.protocol,
                )
                db.add(tool_msg_row)
                db.commit()

                unified_messages.append(
                    UnifiedMessage(
                        role="tool",
                        content=tool_payload_str,
                        tool_call_id=tc.id,
                        tool_name=tc.name,
                    )
                )

            # Safety guard if the loop hit MAX_REACT_ROUNDS and still emitted tool calls
            if round_idx == MAX_REACT_ROUNDS:
                cap_msg = "\n\n（单轮操作已达 6 步上限，可继续发送下一条指令。）"
                yield format_sse_event("text_delta", {"delta": cap_msg})
                fallback_row = AgentMessage(
                    session_id=agent_session.id,
                    role="assistant",
                    content=cap_msg.strip(),
                    model_id=model.model_id,
                    protocol=model.protocol,
                )
                db.add(fallback_row)
                db.commit()
                db.refresh(fallback_row)
                last_assistant_msg_id = fallback_row.id

        yield format_sse_event(
            "done",
            {
                "message_id": last_assistant_msg_id,
                "session_id": agent_session.id,
                "title": agent_session.title,
                "model_id": model.model_id,
                "protocol": model.protocol,
                "rounds": rounds_executed,
            },
        )
    except GatewayError as exc:
        db.rollback()
        yield format_sse_event("error", {"message": str(exc)})
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.exception("Agent stream failed for session %s", agent_session.id)
        detail = getattr(exc, "detail", None) or str(exc) or "对话执行失败，请稍后重试"
        yield format_sse_event("error", {"message": str(detail)})
