"""2 low-risk direct-write native Agent tools with audit logging and ±2h conflict hints."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status

from app.agent.registry import RegisteredTool, ToolContext, ToolExecutionResult, ToolRegistry
from app.api.calendar import _to_shanghai, _to_utc
from app.services.schedule_conflict import find_schedule_conflicts
from app.core.constants import (
    SCHEDULE_CATEGORY_LABELS,
    AuditAction,
    clean_optional_str,
    get_schedule_category_label,
)
from app.core.security import check_case_access, record_audit_log
from app.models.entities import (
    Case,
    Deadline,
    NotifyTargetType,
    RiskLevel,
    ScheduleItem,
    utcnow,
)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _parse_iso_datetime(raw: Any, field_name: str) -> datetime:
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str) and raw.strip():
        text = raw.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(
                f"{field_name} 时间格式无效，请使用 ISO 格式（如 2026-05-20T09:30:00+08:00）"
            ) from exc
    else:
        raise ValueError(f"缺少必填时间字段：{field_name}")
    return _to_utc(dt)


# ---------------------------------------------------------------------------
# Tool 7: create_schedule
# ---------------------------------------------------------------------------
async def _tool_create_schedule(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    assert ctx.current_user.id is not None
    title = str(args.get("title") or "").strip()
    if not title:
        raise ValueError("日程标题不能为空")

    start_utc = _parse_iso_datetime(args.get("start_time"), "start_time")
    raw_end = args.get("end_time")
    if raw_end is None or raw_end == "":
        end_utc = start_utc + timedelta(minutes=90)
    else:
        end_utc = _parse_iso_datetime(raw_end, "end_time")

    if end_utc <= start_utc:
        raise ValueError("日程结束时间必须晚于开始时间")

    case_id_raw = args.get("case_id")
    case_id: Optional[int] = int(case_id_raw) if case_id_raw is not None else None
    case_obj: Optional[Case] = None
    if case_id is not None:
        case_obj = check_case_access(ctx.db.get(Case, case_id), ctx.current_user, ctx.db)

    category = str(args.get("category") or "meeting").strip().lower()
    if category not in SCHEDULE_CATEGORY_LABELS:
        category = "other"

    raw_risk = str(args.get("risk_level") or "high").strip().lower()
    try:
        risk_level = RiskLevel(raw_risk)
    except ValueError:
        risk_level = RiskLevel.HIGH

    location = clean_optional_str(args.get("location"), max_len=200)
    notify_type = NotifyTargetType.CASE_TEAM if case_id is not None else NotifyTargetType.SELF

    # Check same-day ±2h nearby / overlapping conflicts via shared deterministic service
    nearby_conflicts = find_schedule_conflicts(
        ctx.db,
        ctx.current_user,
        start_utc,
        end_utc,
        window_hours=2.0,
        same_day_only=True,
    )

    sched = ScheduleItem(
        case_id=case_id,
        owner_id=ctx.current_user.id,
        category=category,
        title=title,
        start_time=start_utc,
        end_time=end_utc,
        location=location,
        risk_level=risk_level,
        notify_target_type=notify_type,
        custom_notify_user_ids=[],
        reminder_offsets_minutes=list(ctx.current_user.default_schedule_offsets_minutes or [4320, 1440, 120]),
        reminder_rules=[],
        personal_custom_alerts=[],
        is_completed=False,
    )
    ctx.db.add(sched)
    ctx.db.flush()
    record_audit_log(
        ctx.db,
        actor_user_id=ctx.current_user.id,
        action=AuditAction.SCHEDULE_CREATE,
        entity_type="schedule_item",
        entity_id=sched.id,
        case_id=sched.case_id,
        detail={
            "title": sched.title,
            "category": sched.category,
            "source": "agent_tool",
        },
    )
    ctx.db.commit()
    ctx.db.refresh(sched)

    st_sh = _to_shanghai(sched.start_time)
    en_sh = _to_shanghai(sched.end_time)
    conflict_note = (
        f"（提示：同日 ±2 小时内有 {len(nearby_conflicts)} 条临近/冲突日程）"
        if nearby_conflicts
        else ""
    )

    return ToolExecutionResult(
        ok=True,
        data={
            "schedule": {
                "id": sched.id,
                "case_id": sched.case_id,
                "case_title": case_obj.case_title if case_obj else None,
                "title": sched.title,
                "category": sched.category,
                "category_label": get_schedule_category_label(sched.category),
                "start_time": st_sh.isoformat(),
                "end_time": en_sh.isoformat(),
                "location": sched.location,
                "risk_level": sched.risk_level.value,
            },
            "nearby_conflicts": nearby_conflicts,
            "has_nearby_conflicts": bool(nearby_conflicts),
        },
        display_summary=f"已新建日程《{sched.title}》{conflict_note}",
    )


# ---------------------------------------------------------------------------
# Tool 8: mark_item_completed
# ---------------------------------------------------------------------------
async def _tool_mark_item_completed(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    assert ctx.current_user.id is not None
    item_type = str(args.get("item_type") or "").strip().lower()
    if item_type not in ("deadline", "schedule"):
        raise ValueError("item_type 必须为 deadline 或 schedule")

    raw_id = args.get("item_id")
    if raw_id is None:
        raise ValueError("请提供事项编号 (item_id)")
    item_id = int(raw_id)
    new_completed = bool(args.get("is_completed", True))

    if item_type == "deadline":
        dl = ctx.db.get(Deadline, item_id)
        if dl is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到该期限")
        check_case_access(ctx.db.get(Case, dl.case_id), ctx.current_user, ctx.db)
        old_completed = dl.is_completed
        dl.is_completed = new_completed
        if new_completed:
            dl.completed_at = utcnow()
            dl.completed_by = ctx.current_user.id
            action = AuditAction.DEADLINE_COMPLETE
        else:
            dl.completed_at = None
            dl.completed_by = None
            action = AuditAction.DEADLINE_REOPEN
        ctx.db.add(dl)
        record_audit_log(
            ctx.db,
            actor_user_id=ctx.current_user.id,
            action=action,
            entity_type="deadline",
            entity_id=dl.id,
            case_id=dl.case_id,
            detail={
                "title": dl.title,
                "old_completed": old_completed,
                "new_completed": new_completed,
                "source": "agent_tool",
            },
        )
        ctx.db.commit()
        ctx.db.refresh(dl)
        state_txt = "已办结" if new_completed else "未办结"
        return ToolExecutionResult(
            ok=True,
            data={
                "item_type": "deadline",
                "item_id": dl.id,
                "title": dl.title,
                "is_completed": dl.is_completed,
                "due_date": dl.due_date.isoformat(),
            },
            display_summary=f"已将期限《{dl.title}》标记为{state_txt}",
        )

    sched = ctx.db.get(ScheduleItem, item_id)
    if sched is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到该日程")
    if sched.case_id is not None:
        check_case_access(ctx.db.get(Case, sched.case_id), ctx.current_user, ctx.db)
    elif sched.owner_id != ctx.current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权修改他人的私人日程",
        )

    old_completed = sched.is_completed
    sched.is_completed = new_completed
    ctx.db.add(sched)
    record_audit_log(
        ctx.db,
        actor_user_id=ctx.current_user.id,
        action=AuditAction.SCHEDULE_UPDATE,
        entity_type="schedule_item",
        entity_id=sched.id,
        case_id=sched.case_id,
        detail={
            "title": sched.title,
            "old_completed": old_completed,
            "new_completed": new_completed,
            "source": "agent_tool",
        },
    )
    ctx.db.commit()
    ctx.db.refresh(sched)
    state_txt = "已完成" if new_completed else "未完成"
    return ToolExecutionResult(
        ok=True,
        data={
            "item_type": "schedule",
            "item_id": sched.id,
            "title": sched.title,
            "is_completed": sched.is_completed,
        },
        display_summary=f"已将日程《{sched.title}》标记为{state_txt}",
    )


def register_write_tools(registry: ToolRegistry) -> None:
    registry.register(
        RegisteredTool(
            name="create_schedule",
            tier="low_write",
            display_title="新建日程",
            description="直接创建一条新的日程（开庭、会见、阅卷、会议或待办），自动校验结束时间晚于开始时间并返回同日 ±2 小时撞期提示。",
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "日程标题"},
                    "start_time": {
                        "type": "string",
                        "description": "开始时间 ISO 格式（例如 2026-05-20T09:30:00+08:00）",
                    },
                    "end_time": {
                        "type": "string",
                        "description": "结束时间 ISO 格式（须晚于开始时间；不传则默认加 90 分钟）",
                    },
                    "case_id": {"type": "integer", "description": "关联案件 ID（可选，不传则为个人日程）"},
                    "category": {
                        "type": "string",
                        "enum": list(SCHEDULE_CATEGORY_LABELS.keys()),
                        "description": "日程分类",
                    },
                    "location": {"type": "string", "description": "地点（可选）"},
                    "risk_level": {
                        "type": "string",
                        "enum": [r.value for r in RiskLevel],
                        "description": "重要程度（默认 high）",
                    },
                },
                "required": ["title", "start_time"],
            },
            handler=_tool_create_schedule,
        )
    )

    registry.register(
        RegisteredTool(
            name="mark_item_completed",
            tier="low_write",
            display_title="更新事项状态",
            description="切换指定期限或日程的完成/办结状态（可随时反向恢复为未完成）。",
            parameters={
                "type": "object",
                "properties": {
                    "item_type": {
                        "type": "string",
                        "enum": ["deadline", "schedule"],
                        "description": "事项类型：deadline（期限）或 schedule（日程）",
                    },
                    "item_id": {"type": "integer", "description": "期限或日程 ID"},
                    "is_completed": {
                        "type": "boolean",
                        "description": "目标状态：true 标记完成/办结，false 取消完成（默认 true）",
                    },
                },
                "required": ["item_type", "item_id"],
            },
            handler=_tool_mark_item_completed,
        )
    )
