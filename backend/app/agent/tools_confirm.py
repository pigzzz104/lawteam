"""6 high/medium-risk confirmation-card Agent tools and verified execution engine."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlmodel import Session, select

from app.agent.attachments import AttachmentError, get_session_attachment
from app.agent.registry import RegisteredTool, ToolContext, ToolExecutionResult, ToolRegistry
from app.agent.tools_read import _parse_iso_date
from app.agent.tools_write import _parse_iso_datetime
from app.api.calendar import _db_to_utc, _to_shanghai
from app.api.cases import _delete_cases_cascade
from app.config import ALLOWED_COURT_AUTO_FETCH_MODES
from app.core.constants import (
    ALLOWED_CRIME_TYPES,
    RISK_LEVEL_LABELS,
    SCHEDULE_CATEGORY_LABELS,
    AuditAction,
    clean_optional_str,
    get_schedule_category_label,
)
from app.core.security import (
    check_case_access,
    check_triage_access,
    record_audit_log,
)
from app.core.seed import resolve_default_subtype_and_stage, seed_auto_triage_policies
from app.models.entities import (
    AgentProposal,
    AutoTriagePolicy,
    Case,
    CaseCategory,
    CaseEvent,
    CaseMember,
    CaseMemberRole,
    CaseVisibility,
    Deadline,
    DeadlineRule,
    Document,
    HolidayRollMode,
    InboxTriageItem,
    NotifyTargetType,
    RiskLevel,
    ScheduleItem,
    SystemRole,
    TriageStatus,
    User,
    utcnow,
)
from app.services import file_bridge
from app.services.deadline_engine import (
    calculate_due_date,
    derive_deadlines_for_event,
    rule_matches_case,
)
from app.services.notify_formatter import normalize_notify_preferences, parse_user_notify_preferences
from app.services.reminder_rules import (
    normalize_reminder_rules,
    rules_from_legacy_user_prefs,
    split_rules_to_legacy_offsets,
)
from app.services.sms_parser import suggest_stage_for_event
from app.services.triage_archiver import (
    apply_triage_to_case,
    build_confirm_kwargs_from_triage,
)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
PROPOSAL_TTL_HOURS = 24

_CASE_CATEGORY_LABELS: dict[str, str] = {
    "civil": "民事诉讼",
    "criminal": "刑事案件",
    "administrative": "行政诉讼与复议",
    "labor_arbitration": "劳动争议仲裁",
    "commercial_arb": "商事仲裁",
    "enforcement": "强制执行",
    "non_litigation": "非诉专项",
}

_VISIBILITY_LABELS: dict[str, str] = {
    "team": "团队协同",
    "private": "个人私密",
}

_SERVICE_METHOD_LABELS: dict[str, str] = {
    "electronic": "电子送达",
    "direct": "直接送达",
    "announcement_30": "公告送达（30日）",
    "announcement_60": "涉外公告送达（60日）",
}

_CASE_FIELD_LABELS: dict[str, str] = {
    "case_title": "案件名称",
    "case_number": "案号",
    "case_category": "案件类别",
    "procedure_subtype": "程序阶段类型",
    "current_stage": "当前办案阶段",
    "visibility": "可见范围",
    "client_name": "委托人",
    "client_id_last4": "委托人证件后4位",
    "case_side": "代理立场",
    "opponent_name": "对方当事人",
    "handling_agency": "办案机关",
    "judge_or_officer_name": "承办人",
    "judge_or_officer_phone": "承办人电话",
    "is_foreign_related": "涉外案件",
    "custody_status": "羁押状态",
    "custody_place": "羁押场所",
    "crime_type": "犯罪类型",
    "charge_name": "涉嫌罪名",
    "trial_mode": "审理程序",
    "is_archived": "归档状态",
}

_FORBIDDEN_SETTINGS_KEYS = frozenset(
    {
        "password",
        "new_password",
        "hashed_password",
        "system_role",
        "role",
        "is_active",
        "webhook",
        "webhook_url",
        "notify_target",
        "notify_targets",
        "sms_webhook_secret",
        "sms_webhook_token",
        "ics_feed_token",
    }
)

_ALLOWED_PERSONAL_SETTINGS_KEYS = frozenset(
    {
        "deadline_notify_time",
        "default_deadline_offsets_days",
        "default_schedule_offsets_minutes",
        "default_reminder_rules",
        "daily_digest_enabled",
        "daily_digest_time",
        "phone_last4",
        "phone_os",
        "court_auto_fetch_mode",
        "notify_events",
    }
)

_PERSONAL_SETTING_LABELS: dict[str, str] = {
    "deadline_notify_time": "期限每日提醒时间",
    "default_deadline_offsets_days": "默认期限提前提醒天数",
    "default_schedule_offsets_minutes": "默认日程提前提醒分钟",
    "default_reminder_rules": "默认提醒规则",
    "daily_digest_enabled": "每日晨报开关",
    "daily_digest_time": "每日晨报推送时间",
    "phone_last4": "手机号后4位",
    "phone_os": "手机系统类型",
    "court_auto_fetch_mode": "法院文书抓取策略",
    "notify_events": "通知事件开关",
}


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_proposal_expired(proposal: AgentProposal, *, now: Optional[datetime] = None) -> bool:
    if proposal.status != "pending":
        return False
    ref = now or utcnow()
    return (_as_utc(ref) - _as_utc(proposal.created_at)) > timedelta(hours=PROPOSAL_TTL_HOURS)


def serialize_proposal(proposal: AgentProposal) -> dict[str, Any]:
    """Serialize AgentProposal into a frontend-friendly dict (including live expiry status)."""
    expired = is_proposal_expired(proposal)
    payload = proposal.payload_json or {}
    return {
        "id": proposal.id,
        "session_id": proposal.session_id,
        "action_type": proposal.action_type,
        "risk_level": proposal.risk_level,
        "title": proposal.title,
        "summary": proposal.summary,
        "changes": payload.get("changes", []),
        "impact_stats": payload.get("impact_stats"),
        "preview": payload.get("preview"),
        "evidence_quote": proposal.evidence_quote,
        "status": "expired" if expired else proposal.status,
        "is_expired": expired,
        "result": proposal.result_json,
        "created_at": _as_utc(proposal.created_at).isoformat(),
        "resolved_at": _as_utc(proposal.resolved_at).isoformat() if proposal.resolved_at else None,
    }


def _create_proposal(
    ctx: ToolContext,
    *,
    action_type: str,
    risk_level: str,
    title: str,
    summary: str,
    payload_json: dict[str, Any],
    evidence_quote: Optional[str] = None,
) -> AgentProposal:
    assert ctx.current_user.id is not None
    proposal = AgentProposal(
        user_id=ctx.current_user.id,
        session_id=ctx.agent_session_id,
        action_type=action_type,
        risk_level=risk_level,
        title=title.strip()[:200],
        summary=summary.strip(),
        payload_json=payload_json,
        evidence_quote=clean_optional_str(evidence_quote, max_len=1000),
        status="pending",
    )
    ctx.db.add(proposal)
    ctx.db.commit()
    ctx.db.refresh(proposal)
    return proposal


def _format_case_field_val(field: str, val: Any) -> str:
    if field == "case_category" and isinstance(val, str):
        return _CASE_CATEGORY_LABELS.get(val, val)
    if field == "visibility" and isinstance(val, str):
        return _VISIBILITY_LABELS.get(val, val)
    if field == "is_archived" and isinstance(val, bool):
        return "已归档" if val else "在办"
    return _format_display_val(val)


def _format_display_val(val: Any) -> str:
    if val is None or val == "":
        return "（空）"
    if isinstance(val, bool):
        return "是" if val else "否"
    if isinstance(val, list):
        return ", ".join(str(x) for x in val) if val else "（空）"
    return str(val)


# ---------------------------------------------------------------------------
# Tool 9: propose_create_or_update_case
# ---------------------------------------------------------------------------
async def _tool_propose_create_or_update_case(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    assert ctx.current_user.id is not None
    case_id_raw = args.get("case_id")
    mode = str(args.get("mode") or ("update" if case_id_raw is not None else "create")).strip().lower()
    if mode not in ("create", "update"):
        raise ValueError("mode 必须为 create 或 update")

    evidence_quote = clean_optional_str(args.get("evidence_quote"), max_len=1000)

    if mode == "create":
        case_title = str(args.get("case_title") or "").strip()
        client_name = str(args.get("client_name") or "").strip()
        if not case_title or not client_name:
            raise ValueError("新建案件必须提供案件名称 (case_title) 与委托人 (client_name)")

        raw_cat = str(args.get("case_category") or "civil").strip()
        try:
            case_cat = CaseCategory(raw_cat)
        except ValueError as exc:
            raise ValueError(f"不支持的案件类别：{raw_cat}") from exc

        raw_vis = str(args.get("visibility") or "team").strip().lower()
        try:
            vis = CaseVisibility(raw_vis)
        except ValueError as exc:
            raise ValueError(f"可见范围仅支持 team 或 private：{raw_vis}") from exc

        crime_type = clean_optional_str(args.get("crime_type"))
        if case_cat == CaseCategory.CRIMINAL:
            crime_type = crime_type or ALLOWED_CRIME_TYPES[0]
        if crime_type is not None and crime_type not in ALLOWED_CRIME_TYPES:
            raise ValueError(f"犯罪类型仅支持：{'、'.join(ALLOWED_CRIME_TYPES)}")

        subtype, stage = resolve_default_subtype_and_stage(
            case_cat,
            clean_optional_str(args.get("procedure_subtype")),
            clean_optional_str(args.get("current_stage")),
        )

        create_fields: dict[str, Any] = {
            "case_title": case_title,
            "case_number": clean_optional_str(args.get("case_number")),
            "case_category": case_cat.value,
            "procedure_subtype": subtype,
            "current_stage": stage,
            "visibility": vis.value,
            "client_name": client_name,
            "client_id_last4": clean_optional_str(args.get("client_id_last4"), max_len=4),
            "case_side": clean_optional_str(args.get("case_side")),
            "opponent_name": clean_optional_str(args.get("opponent_name")),
            "handling_agency": clean_optional_str(args.get("handling_agency")),
            "judge_or_officer_name": clean_optional_str(args.get("judge_or_officer_name")),
            "judge_or_officer_phone": clean_optional_str(args.get("judge_or_officer_phone")),
            "is_foreign_related": bool(args.get("is_foreign_related", False)),
            "custody_status": clean_optional_str(args.get("custody_status")),
            "custody_place": clean_optional_str(args.get("custody_place")),
            "crime_type": crime_type,
            "charge_name": clean_optional_str(args.get("charge_name")),
            "trial_mode": clean_optional_str(args.get("trial_mode")),
        }
        changes = [
            {
                "label": _CASE_FIELD_LABELS[k],
                "old_value": "（新建）",
                "new_value": _format_case_field_val(k, v),
            }
            for k, v in create_fields.items()
            if v is not None and v != "" and (k != "is_foreign_related" or v is True)
        ]

        proposal = _create_proposal(
            ctx,
            action_type="create_or_update_case",
            risk_level="normal",
            title=f"新建案件：{case_title}",
            summary=f"拟新建案件《{case_title}》（委托人：{client_name}，阶段：{stage}），确认后将自动创建卷宗目录。",
            payload_json={
                "mode": "create",
                "fields": create_fields,
                "changes": changes,
            },
            evidence_quote=evidence_quote,
        )
        ser = serialize_proposal(proposal)
        return ToolExecutionResult(
            ok=True,
            data={"proposal_id": proposal.id, "status": "pending", "summary": proposal.summary},
            display_summary=f"已生成新建案件确认单《{case_title}》",
            proposal=ser,
        )

    # mode == "update"
    if case_id_raw is None:
        raise ValueError("修改案件必须提供 case_id")
    case_id = int(case_id_raw)
    case = check_case_access(ctx.db.get(Case, case_id), ctx.current_user, ctx.db)

    editable_keys = set(_CASE_FIELD_LABELS.keys())
    raw_updates: dict[str, Any] = {}
    for key in editable_keys:
        if key in args and args[key] is not None:
            raw_updates[key] = args[key]
    # Also support nested "updates" dict if LLM sends it
    if isinstance(args.get("updates"), dict):
        for k, v in args["updates"].items():
            if k in editable_keys:
                raw_updates[k] = v

    if not raw_updates:
        raise ValueError("未提供任何需要修改的案件字段")

    # Validate sensitive fields requiring manage permission
    normalized_updates: dict[str, Any] = {}
    changes: list[dict[str, Any]] = []
    sensitive_changed = False

    for field, new_val in raw_updates.items():
        if field == "case_category":
            try:
                enum_val = CaseCategory(str(new_val).strip())
            except ValueError as exc:
                raise ValueError(f"不支持的案件类别：{new_val}") from exc
            old_val: Any = case.case_category.value
            val_store: Any = enum_val.value
            if old_val != val_store:
                sensitive_changed = True
        elif field == "visibility":
            try:
                vis_val = CaseVisibility(str(new_val).strip().lower())
            except ValueError as exc:
                raise ValueError(f"可见范围仅支持 team 或 private：{new_val}") from exc
            old_val = case.visibility.value
            val_store = vis_val.value
            if old_val != val_store:
                sensitive_changed = True
                if vis_val == CaseVisibility.PRIVATE and case.owner_id != ctx.current_user.id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="仅案件负责人可将案件可见范围设为私密",
                    )
        elif field == "is_archived":
            old_val = bool(case.is_archived)
            val_store = bool(new_val)
            if old_val != val_store:
                sensitive_changed = True
        elif field == "is_foreign_related":
            old_val = bool(case.is_foreign_related)
            val_store = bool(new_val)
        elif field == "crime_type":
            val_store = clean_optional_str(new_val)
            if val_store is not None and val_store not in ALLOWED_CRIME_TYPES:
                raise ValueError(f"犯罪类型仅支持：{'、'.join(ALLOWED_CRIME_TYPES)}")
            old_val = case.crime_type
        elif field == "client_id_last4":
            val_store = clean_optional_str(new_val, max_len=4)
            old_val = case.client_id_last4
        else:
            old_val = getattr(case, field)
            if isinstance(new_val, str):
                stripped = new_val.strip()
                if field in ("case_title", "client_name", "procedure_subtype", "current_stage") and not stripped:
                    raise ValueError(f"{_CASE_FIELD_LABELS[field]}不能为空")
                val_store = stripped or None
            else:
                val_store = new_val

        if old_val != val_store:
            normalized_updates[field] = val_store
            changes.append(
                {
                    "label": _CASE_FIELD_LABELS[field],
                    "old_value": _format_case_field_val(field, old_val),
                    "new_value": _format_case_field_val(field, val_store),
                }
            )

    if not normalized_updates:
        raise ValueError("所提字段与当前案件信息一致，无需修改")

    if sensitive_changed:
        check_case_access(case, ctx.current_user, ctx.db, require_manage=True)

    proposal = _create_proposal(
        ctx,
        action_type="create_or_update_case",
        risk_level="normal",
        title=f"修改案件信息：{case.case_title}",
        summary=f"拟更新案件《{case.case_title}》的 {len(changes)} 项信息，请核对新旧值后确认。",
        payload_json={
            "mode": "update",
            "case_id": case.id,
            "updates": normalized_updates,
            "changes": changes,
        },
        evidence_quote=evidence_quote,
    )
    ser = serialize_proposal(proposal)
    return ToolExecutionResult(
        ok=True,
        data={"proposal_id": proposal.id, "status": "pending", "changes": changes},
        display_summary=f"已生成案件修改确认单《{case.case_title}》",
        proposal=ser,
    )


# ---------------------------------------------------------------------------
# Tool 10: propose_delete_case (strictly single-case, destructive, double require_manage)
# ---------------------------------------------------------------------------
async def _tool_propose_delete_case(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    if "case_ids" in args:
        raise ValueError("出于安全要求，严禁批量删除案件，每次仅可提议删除单个案件")
    raw_id = args.get("case_id")
    if raw_id is None or isinstance(raw_id, list):
        raise ValueError("请提供单个要删除的案件编号 (case_id)")
    case_id = int(raw_id)

    # First require_manage check (before creating proposal)
    case = check_case_access(
        ctx.db.get(Case, case_id),
        ctx.current_user,
        ctx.db,
        require_manage=True,
    )
    assert case.id is not None

    deadlines_count = len(
        ctx.db.exec(select(Deadline.id).where(Deadline.case_id == case.id)).all()
    )
    events_count = len(
        ctx.db.exec(select(CaseEvent.id).where(CaseEvent.case_id == case.id)).all()
    )
    schedules_count = len(
        ctx.db.exec(select(ScheduleItem.id).where(ScheduleItem.case_id == case.id)).all()
    )
    documents_count = len(
        ctx.db.exec(select(Document.id).where(Document.case_id == case.id)).all()
    )
    files_tree = file_bridge.list_case_files(case.folder_rel_path)
    disk_files_count = sum(len(v) for v in files_tree.values())

    reason = clean_optional_str(args.get("reason"), max_len=300)
    impact_stats = {
        "case_id": case.id,
        "case_title": case.case_title,
        "case_number": case.case_number,
        "client_name": case.client_name,
        "deadlines_count": deadlines_count,
        "events_count": events_count,
        "schedules_count": schedules_count,
        "documents_count": documents_count,
        "disk_files_count": disk_files_count,
    }
    changes = [
        {"label": "待永久删除案件", "old_value": f"{case.case_title}（{case.case_number or '无案号'}）", "new_value": "永久删除（不可恢复）"},
        {"label": "关联期限 / 程序事件", "old_value": f"{deadlines_count} 条期限 / {events_count} 条事件", "new_value": "一并清除"},
        {"label": "关联日程 / 归档文书", "old_value": f"{schedules_count} 条日程 / {documents_count} 条文书索引", "new_value": "一并清除"},
        {"label": "本地卷宗磁盘文件", "old_value": f"{disk_files_count} 个文件", "new_value": "永久删除目录及文件"},
    ]

    proposal = _create_proposal(
        ctx,
        action_type="delete_case",
        risk_level="destructive",
        title=f"永久删除案件：{case.case_title}",
        summary=(
            f"高危操作：将永久删除案件《{case.case_title}》，连带清除 {deadlines_count} 条期限、"
            f"{schedules_count} 条日程、{documents_count} 份文书记录及 {disk_files_count} 个本地文件，删除后无法恢复。"
        ),
        payload_json={
            "case_id": case.id,
            "reason": reason,
            "impact_stats": impact_stats,
            "changes": changes,
        },
        evidence_quote=reason,
    )
    ser = serialize_proposal(proposal)
    return ToolExecutionResult(
        ok=True,
        data={
            "proposal_id": proposal.id,
            "status": "pending",
            "risk_level": "destructive",
            "impact_stats": impact_stats,
        },
        display_summary=f"已生成高危删案确认单《{case.case_title}》",
        proposal=ser,
    )


# ---------------------------------------------------------------------------
# Tool 11: propose_update_or_delete_schedule
# ---------------------------------------------------------------------------
def _check_schedule_access(session: Session, sched: Optional[ScheduleItem], user: User) -> ScheduleItem:
    if sched is None or sched.id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到对应日程")
    if sched.case_id is not None:
        check_case_access(session.get(Case, sched.case_id), user, session)
    elif sched.owner_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="无权修改或删除他人的私人日程",
        )
    return sched


async def _tool_propose_update_or_delete_schedule(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    raw_id = args.get("schedule_id")
    if raw_id is None:
        raise ValueError("请提供日程编号 (schedule_id)")
    schedule_id = int(raw_id)
    operation = str(args.get("operation") or "update").strip().lower()
    if operation not in ("update", "delete"):
        raise ValueError("operation 必须为 update 或 delete")

    sched = _check_schedule_access(ctx.db, ctx.db.get(ScheduleItem, schedule_id), ctx.current_user)
    evidence_quote = clean_optional_str(args.get("evidence_quote"), max_len=1000)

    old_start_sh = _to_shanghai(sched.start_time)
    old_end_sh = _to_shanghai(sched.end_time)

    if operation == "delete":
        changes = [
            {"label": "日程标题", "old_value": sched.title, "new_value": "删除"},
            {
                "label": "原定时间",
                "old_value": f"{old_start_sh.strftime('%Y-%m-%d %H:%M')} - {old_end_sh.strftime('%H:%M')}",
                "new_value": "移除",
            },
            {"label": "地点", "old_value": _format_display_val(sched.location), "new_value": "移除"},
        ]
        proposal = _create_proposal(
            ctx,
            action_type="update_or_delete_schedule",
            risk_level="normal",
            title=f"删除日程：{sched.title}",
            summary=f"拟删除日程《{sched.title}》（原定 {old_start_sh.strftime('%Y-%m-%d %H:%M')}）。",
            payload_json={
                "operation": "delete",
                "schedule_id": sched.id,
                "changes": changes,
            },
            evidence_quote=evidence_quote,
        )
        ser = serialize_proposal(proposal)
        return ToolExecutionResult(
            ok=True,
            data={"proposal_id": proposal.id, "status": "pending", "operation": "delete"},
            display_summary=f"已生成删除日程确认单《{sched.title}》",
            proposal=ser,
        )

    # operation == "update"
    updates: dict[str, Any] = {}
    changes: list[dict[str, Any]] = []

    new_start_utc = _db_to_utc(sched.start_time)
    new_end_utc = _db_to_utc(sched.end_time)

    if args.get("start_time"):
        new_start_utc = _parse_iso_datetime(args["start_time"], "start_time")
        updates["start_time"] = new_start_utc.isoformat()
    if args.get("end_time"):
        new_end_utc = _parse_iso_datetime(args["end_time"], "end_time")
        updates["end_time"] = new_end_utc.isoformat()
    elif "start_time" in updates:
        # Preserve original duration if only start_time was moved
        orig_dur = _db_to_utc(sched.end_time) - _db_to_utc(sched.start_time)
        new_end_utc = new_start_utc + max(orig_dur, timedelta(minutes=30))
        updates["end_time"] = new_end_utc.isoformat()

    if new_end_utc <= new_start_utc:
        raise ValueError("修改后的结束时间必须晚于开始时间")

    if "start_time" in updates or "end_time" in updates:
        new_st_sh = _to_shanghai(new_start_utc)
        new_en_sh = _to_shanghai(new_end_utc)
        changes.append(
            {
                "label": "日程时间",
                "old_value": f"{old_start_sh.strftime('%Y-%m-%d %H:%M')} - {old_end_sh.strftime('%H:%M')}",
                "new_value": f"{new_st_sh.strftime('%Y-%m-%d %H:%M')} - {new_en_sh.strftime('%H:%M')}",
            }
        )

    if "title" in args and args["title"] is not None:
        new_title = str(args["title"]).strip()
        if not new_title:
            raise ValueError("日程标题不能为空")
        if new_title != sched.title:
            updates["title"] = new_title
            changes.append({"label": "日程标题", "old_value": sched.title, "new_value": new_title})

    if "location" in args:
        new_loc = clean_optional_str(args["location"], max_len=200)
        if new_loc != sched.location:
            updates["location"] = new_loc
            changes.append(
                {
                    "label": "地点",
                    "old_value": _format_display_val(sched.location),
                    "new_value": _format_display_val(new_loc),
                }
            )

    if "category" in args and args["category"]:
        cat = str(args["category"]).strip().lower()
        if cat not in SCHEDULE_CATEGORY_LABELS:
            raise ValueError(f"不支持的日程分类：{cat}")
        if cat != sched.category:
            updates["category"] = cat
            changes.append(
                {
                    "label": "日程分类",
                    "old_value": get_schedule_category_label(sched.category),
                    "new_value": get_schedule_category_label(cat),
                }
            )

    if "risk_level" in args and args["risk_level"]:
        try:
            rl = RiskLevel(str(args["risk_level"]).strip().lower())
        except ValueError as exc:
            raise ValueError(f"不支持的重要程度：{args['risk_level']}") from exc
        if rl != sched.risk_level:
            updates["risk_level"] = rl.value
            changes.append(
                {
                    "label": "重要程度",
                    "old_value": RISK_LEVEL_LABELS.get(sched.risk_level, "常规"),
                    "new_value": RISK_LEVEL_LABELS.get(rl, "常规"),
                }
            )

    if not updates:
        raise ValueError("未检测到日程字段变化")

    proposal = _create_proposal(
        ctx,
        action_type="update_or_delete_schedule",
        risk_level="normal",
        title=f"变更日程：{sched.title}",
        summary=f"拟更新日程《{sched.title}》的 {len(changes)} 项信息，请核对后确认。",
        payload_json={
            "operation": "update",
            "schedule_id": sched.id,
            "updates": updates,
            "changes": changes,
        },
        evidence_quote=evidence_quote,
    )
    ser = serialize_proposal(proposal)
    return ToolExecutionResult(
        ok=True,
        data={"proposal_id": proposal.id, "status": "pending", "changes": changes},
        display_summary=f"已生成日程变更确认单《{sched.title}》",
        proposal=ser,
    )


# ---------------------------------------------------------------------------
# Tool 12: propose_record_event_or_deadline (deterministic deadline_engine calculation!)
# ---------------------------------------------------------------------------
async def _tool_propose_record_event_or_deadline(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    raw_cid = args.get("case_id")
    if raw_cid is None:
        raise ValueError("请提供关联案件编号 (case_id)")
    case = check_case_access(ctx.db.get(Case, int(raw_cid)), ctx.current_user, ctx.db)
    assert case.id is not None

    mode = str(args.get("mode") or "").strip().lower()
    if mode not in ("event", "custom_deadline"):
        raise ValueError("mode 必须为 event（标准程序事件）或 custom_deadline（规则外自定义期限）")

    evidence_quote = clean_optional_str(args.get("evidence_quote"), max_len=1000)

    if mode == "event":
        event_type = str(args.get("event_type") or "").strip()
        if not event_type:
            raise ValueError("录入程序事件必须提供事件类型 (event_type)")
        event_date = _parse_iso_date(args.get("event_date"))
        if event_date is None:
            raise ValueError("录入程序事件必须提供发生/送达日期 (event_date)")
        service_method = str(args.get("service_method") or "electronic").strip().lower()
        if service_method not in ("electronic", "direct", "announcement_30", "announcement_60"):
            service_method = "electronic"

        auth_days_raw = args.get("authority_specified_days")
        auth_days: Optional[int] = None
        if auth_days_raw is not None and auth_days_raw != "":
            auth_days = int(auth_days_raw)
            if auth_days <= 0:
                raise ValueError("机关指定天数必须为正整数")

        notes = clean_optional_str(args.get("notes"), max_len=500)

        # Deterministically preview derived deadlines via deadline_engine
        candidate_rules = list(
            ctx.db.exec(
                select(DeadlineRule).where(
                    DeadlineRule.case_category == case.case_category,
                    DeadlineRule.trigger_event_type == event_type,
                    DeadlineRule.is_enabled == True,  # noqa: E712
                )
            ).all()
        )
        matched = [r for r in candidate_rules if rule_matches_case(r, case)]
        preview_deadlines: list[dict[str, Any]] = []
        for r in matched:
            allows_spec = (
                r.duration_unit == "days"
                and (
                    r.rule_code == "CIVIL_EVIDENCE"
                    or event_type == "evidence_notice_served"
                    or bool((r.condition_match or {}).get("authority_specifiable"))
                )
            )
            calc = calculate_due_date(
                event_date=event_date,
                duration_value=r.duration_value,
                duration_unit=r.duration_unit,
                holiday_roll_mode=r.holiday_roll_mode,
                service_method=service_method,
                authority_specified_days=auth_days if allows_spec else None,
            )
            preview_deadlines.append(
                {
                    "title": r.name,
                    "due_date": calc.due_date.isoformat(),
                    "raw_due_date": calc.raw_due_date.isoformat(),
                    "roll_reason": calc.roll_reason,
                    "legal_basis": r.legal_basis,
                }
            )

        changes = [
            {"label": "目标案件", "old_value": case.case_title, "new_value": f"录入程序事件（{event_date.isoformat()}）"},
            {"label": "送达方式", "old_value": "—", "new_value": _SERVICE_METHOD_LABELS.get(service_method, service_method)},
        ]
        if auth_days:
            changes.append({"label": "机关指定天数", "old_value": "—", "new_value": f"{auth_days} 日"})
        for pdl in preview_deadlines:
            note_part = f"（{pdl['roll_reason']}）" if pdl.get("roll_reason") else ""
            changes.append(
                {
                    "label": f"派生期限：{pdl['title']}",
                    "old_value": f"原到期 {pdl['raw_due_date']}",
                    "new_value": f"最终到期 {pdl['due_date']}{note_part}",
                }
            )

        proposal = _create_proposal(
            ctx,
            action_type="record_event_or_deadline",
            risk_level="normal",
            title=f"录入程序事件：{case.case_title}",
            summary=(
                f"拟在案件《{case.case_title}》录入程序事件（基准日 {event_date.isoformat()}），"
                f"预计自动派生 {len(preview_deadlines)} 条法定期限（不覆写已有人工调整期限）。"
            ),
            payload_json={
                "mode": "event",
                "case_id": case.id,
                "event_type": event_type,
                "event_date": event_date.isoformat(),
                "service_method": service_method,
                "authority_specified_days": auth_days,
                "notes": notes,
                "preview": {"derived_deadlines": preview_deadlines},
                "changes": changes,
            },
            evidence_quote=evidence_quote,
        )
        ser = serialize_proposal(proposal)
        return ToolExecutionResult(
            ok=True,
            data={
                "proposal_id": proposal.id,
                "status": "pending",
                "preview_deadlines": preview_deadlines,
            },
            display_summary=f"已生成程序事件确认单（预计派生 {len(preview_deadlines)} 条期限）",
            proposal=ser,
        )

    # mode == "custom_deadline": ALWAYS compute exact due_date via deadline_engine!
    title = str(args.get("title") or "").strip()
    if not title:
        raise ValueError("录入自定义期限必须提供期限名称 (title)")

    raw_roll = str(args.get("holiday_roll_mode") or "roll_workday").strip().lower()
    try:
        roll_mode = HolidayRollMode(raw_roll)
    except ValueError as exc:
        raise ValueError("顺延方式仅支持 roll_workday / no_roll_custody / calendar_exact") from exc

    raw_risk = str(args.get("risk_level") or "high").strip().lower()
    try:
        risk_level = RiskLevel(raw_risk)
    except ValueError:
        risk_level = RiskLevel.HIGH

    service_method = str(args.get("service_method") or "electronic").strip().lower()
    base_date_parsed = _parse_iso_date(args.get("base_date"))
    explicit_due_parsed = _parse_iso_date(args.get("due_date"))

    if base_date_parsed is not None and args.get("duration_value") is not None:
        duration_value = int(args["duration_value"])
        if duration_value < 0:
            raise ValueError("期限时长不能为负数")
        duration_unit = str(args.get("duration_unit") or "days").strip().lower()
        if duration_unit not in ("days", "months", "years"):
            raise ValueError("时长单位仅支持 days / months / years")
        calc = calculate_due_date(
            event_date=base_date_parsed,
            duration_value=duration_value,
            duration_unit=duration_unit,
            holiday_roll_mode=roll_mode,
            service_method=service_method,
        )
        calc_params = {
            "calc_kind": "relative",
            "base_date": base_date_parsed.isoformat(),
            "duration_value": duration_value,
            "duration_unit": duration_unit,
            "service_method": service_method,
        }
    elif explicit_due_parsed is not None:
        calc = calculate_due_date(
            event_date=explicit_due_parsed,
            duration_value=0,
            duration_unit="days",
            holiday_roll_mode=roll_mode,
            service_method="electronic",
        )
        calc_params = {
            "calc_kind": "explicit",
            "base_date": explicit_due_parsed.isoformat(),
            "duration_value": 0,
            "duration_unit": "days",
            "service_method": "electronic",
        }
    else:
        raise ValueError("自定义期限必须提供（base_date + duration_value）或明确截止日（due_date）")

    legal_basis = clean_optional_str(args.get("legal_basis"), max_len=300)
    override_reason = clean_optional_str(args.get("override_reason"), max_len=300)

    changes = [
        {"label": "目标案件", "old_value": case.case_title, "new_value": title},
        {"label": "起算基准日", "old_value": "—", "new_value": calc.base_date.isoformat()},
        {"label": "原始到期日", "old_value": "—", "new_value": calc.raw_due_date.isoformat()},
        {"label": "最终到期日（含法定顺延）", "old_value": "—", "new_value": calc.due_date.isoformat()},
    ]
    if calc.roll_reason:
        changes.append({"label": "节假日与顺延说明", "old_value": "—", "new_value": calc.roll_reason})
    if legal_basis:
        changes.append({"label": "依据说明", "old_value": "—", "new_value": legal_basis})

    proposal = _create_proposal(
        ctx,
        action_type="record_event_or_deadline",
        risk_level="normal",
        title=f"新增自定义期限：{title}",
        summary=(
            f"已按中国法定节假日表精确测算：案件《{case.case_title}》期限「{title}」"
            f"最终到期日为 {calc.due_date.isoformat()}"
            f"{'（' + calc.roll_reason + '）' if calc.roll_reason else ''}。"
        ),
        payload_json={
            "mode": "custom_deadline",
            "case_id": case.id,
            "title": title,
            "holiday_roll_mode": roll_mode.value,
            "risk_level": risk_level.value,
            "legal_basis": legal_basis,
            "override_reason": override_reason,
            "calc_params": calc_params,
            "preview": {
                "base_date": calc.base_date.isoformat(),
                "raw_due_date": calc.raw_due_date.isoformat(),
                "due_date": calc.due_date.isoformat(),
                "roll_reason": calc.roll_reason,
            },
            "changes": changes,
        },
        evidence_quote=evidence_quote,
    )
    ser = serialize_proposal(proposal)
    return ToolExecutionResult(
        ok=True,
        data={
            "proposal_id": proposal.id,
            "status": "pending",
            "calculated": {
                "base_date": calc.base_date.isoformat(),
                "raw_due_date": calc.raw_due_date.isoformat(),
                "due_date": calc.due_date.isoformat(),
                "roll_reason": calc.roll_reason,
            },
        },
        display_summary=f"已测算期限《{title}》到期日 {calc.due_date.isoformat()}，待确认",
        proposal=ser,
    )


# ---------------------------------------------------------------------------
# Tool 13: propose_confirm_triage_or_attach_file
# ---------------------------------------------------------------------------
async def _tool_propose_confirm_triage_or_attach_file(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    assert ctx.current_user.id is not None
    mode = str(args.get("mode") or "").strip().lower()
    if mode not in ("confirm_triage", "attach_file"):
        raise ValueError("mode 必须为 confirm_triage 或 attach_file")

    raw_cid = args.get("case_id")
    if raw_cid is None:
        raise ValueError("请提供目标案件编号 (case_id)")
    target_case = check_case_access(ctx.db.get(Case, int(raw_cid)), ctx.current_user, ctx.db)
    assert target_case.id is not None
    evidence_quote = clean_optional_str(args.get("evidence_quote"), max_len=1000)

    if mode == "confirm_triage":
        raw_tid = args.get("triage_id")
        if raw_tid is None:
            raise ValueError("确认收件箱条目入案必须提供 triage_id")
        triage_id = int(raw_tid)
        item = check_triage_access(ctx.db, ctx.current_user, ctx.db.get(InboxTriageItem, triage_id))
        if item.status == TriageStatus.CONFIRMED:
            raise ValueError("该收件箱条目已确认入案，无需重复操作")
        if (
            target_case.visibility == CaseVisibility.PRIVATE
            and item.owner_user_id != ctx.current_user.id
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="禁止将他人的收件箱条目归入私密案件",
            )

        subfolder = clean_optional_str(args.get("file_subfolder"))
        if subfolder and subfolder not in file_bridge.STANDARD_CASE_SUBFOLDERS:
            raise ValueError(f"归档目录必须是 5 个标准目录之一：{', '.join(file_bridge.STANDARD_CASE_SUBFOLDERS)}")

        default_kwargs = build_confirm_kwargs_from_triage(item, target_case)
        eff_subfolder = subfolder or default_kwargs.get("file_subfolder") or "01_司法与程序文书"
        doc_hint = str((item.extracted_payload or {}).get("doc_title_hint") or "收件箱条目")
        file_names = [Path(p).name for p in (item.downloaded_files or [])]

        changes = [
            {"label": "收件箱条目", "old_value": f"#{item.id} {doc_hint}", "new_value": f"确认入案 → 《{target_case.case_title}》"},
            {"label": "归档子目录", "old_value": "待分拣暂存", "new_value": eff_subfolder},
        ]
        if file_names:
            changes.append({"label": "归档文件", "old_value": f"{len(file_names)} 个文件", "new_value": "、".join(file_names[:5])})

        proposal = _create_proposal(
            ctx,
            action_type="confirm_triage_or_attach_file",
            risk_level="normal",
            title=f"确认收件箱入案：{target_case.case_title}",
            summary=f"拟将收件箱条目 #{item.id}（{doc_hint}）归入案件《{target_case.case_title}》的「{eff_subfolder}」目录并同步登记事件/期限。",
            payload_json={
                "mode": "confirm_triage",
                "triage_id": item.id,
                "case_id": target_case.id,
                "file_subfolder": eff_subfolder,
                "event_type": clean_optional_str(args.get("event_type")),
                "event_date": str(args.get("event_date")) if args.get("event_date") else None,
                "authority_specified_days": args.get("authority_specified_days"),
                "hearing_start": str(args.get("hearing_start")) if args.get("hearing_start") else None,
                "hearing_end": str(args.get("hearing_end")) if args.get("hearing_end") else None,
                "hearing_location": clean_optional_str(args.get("hearing_location")),
                "hearing_title": clean_optional_str(args.get("hearing_title")),
                "changes": changes,
            },
            evidence_quote=evidence_quote,
        )
        ser = serialize_proposal(proposal)
        return ToolExecutionResult(
            ok=True,
            data={"proposal_id": proposal.id, "status": "pending", "triage_id": item.id},
            display_summary=f"已生成收件箱入案确认单（归入《{target_case.case_title}》）",
            proposal=ser,
        )

    # mode == "attach_file"
    attachment_id = str(args.get("attachment_id") or "").strip()
    if not attachment_id:
        raise ValueError("归档对话附件必须提供 attachment_id")
    subfolder = str(args.get("subfolder") or "01_司法与程序文书").strip()
    if subfolder not in file_bridge.STANDARD_CASE_SUBFOLDERS:
        raise ValueError(f"归档目录必须是 5 个标准目录之一：{', '.join(file_bridge.STANDARD_CASE_SUBFOLDERS)}")

    try:
        att = get_session_attachment(
            user_id=ctx.current_user.id,
            session_id=ctx.agent_session_id,
            attachment_id=attachment_id,
        )
    except AttachmentError as exc:
        raise ValueError(str(exc)) from exc

    desired_name = clean_optional_str(args.get("file_name"), max_len=120) or att.file_name
    doc_subtype = clean_optional_str(args.get("doc_subtype"), max_len=80)

    changes = [
        {"label": "待归档附件", "old_value": att.file_name, "new_value": desired_name},
        {"label": "目标案件与目录", "old_value": "会话临时附件", "new_value": f"《{target_case.case_title}》/ {subfolder}"},
    ]
    proposal = _create_proposal(
        ctx,
        action_type="confirm_triage_or_attach_file",
        risk_level="normal",
        title=f"归档附件至案件：{target_case.case_title}",
        summary=f"拟将临时附件《{att.file_name}》归档至案件《{target_case.case_title}》的「{subfolder}」目录。",
        payload_json={
            "mode": "attach_file",
            "attachment_id": att.attachment_id,
            "session_id": ctx.agent_session_id,
            "case_id": target_case.id,
            "subfolder": subfolder,
            "file_name": desired_name,
            "doc_subtype": doc_subtype,
            "changes": changes,
        },
        evidence_quote=evidence_quote,
    )
    ser = serialize_proposal(proposal)
    return ToolExecutionResult(
        ok=True,
        data={"proposal_id": proposal.id, "status": "pending", "attachment_id": att.attachment_id},
        display_summary=f"已生成附件归档确认单《{att.file_name}》",
        proposal=ser,
    )


# ---------------------------------------------------------------------------
# Tool 14: propose_update_settings (strict allowlist; blocks password/role/webhook SSRF)
# ---------------------------------------------------------------------------
def _validate_hhmm_str(val: Any, label: str) -> str:
    raw = str(val or "").strip()
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", raw):
        raise ValueError(f"{label} 必须为 24 小时制 HH:MM 格式（如 08:30）")
    return raw


async def _tool_propose_update_settings(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    scope = str(args.get("scope") or "personal").strip().lower()
    if scope not in ("personal", "team_triage_policy"):
        raise ValueError("scope 必须为 personal 或 team_triage_policy")

    # Block any forbidden key anywhere in args or args.settings
    raw_settings = args.get("settings") if isinstance(args.get("settings"), dict) else {}
    combined_keys = {str(k).strip().lower() for k in args.keys()} | {
        str(k).strip().lower() for k in raw_settings.keys()
    }
    forbidden_hit = combined_keys & _FORBIDDEN_SETTINGS_KEYS
    if forbidden_hit:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="安全限制：禁止通过 AI 助手修改密码、系统角色、账号启停或推送 Webhook 地址/密钥",
        )

    if scope == "team_triage_policy":
        if ctx.current_user.system_role != SystemRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="仅管理员可调整团队自动分拣策略开关",
            )
        policy_key = str(args.get("policy_key") or raw_settings.get("policy_key") or "").strip()
        mode = str(args.get("policy_mode") or args.get("mode") or raw_settings.get("mode") or "").strip()
        if not policy_key or mode not in ("auto_archive", "require_confirm"):
            raise ValueError("调整团队分拣策略必须提供 policy_key 及有效 mode（auto_archive 或 require_confirm）")

        seed_auto_triage_policies(ctx.db)
        policy = ctx.db.exec(
            select(AutoTriagePolicy).where(AutoTriagePolicy.policy_key == policy_key)
        ).first()
        if policy is None:
            raise ValueError(f"未找到指定的团队分拣策略：{policy_key}")

        mode_label = {"auto_archive": "默认自动归档", "require_confirm": "转人工二次复核"}
        changes = [
            {
                "label": f"分拣策略：{policy.label}",
                "old_value": mode_label.get(policy.mode, policy.mode),
                "new_value": mode_label.get(mode, mode),
            }
        ]
        proposal = _create_proposal(
            ctx,
            action_type="update_settings",
            risk_level="normal",
            title=f"调整团队分拣策略：{policy.label}",
            summary=f"拟将「{policy.label}」处理方式调整为「{mode_label[mode]}」。",
            payload_json={
                "scope": "team_triage_policy",
                "policy_key": policy.policy_key,
                "mode": mode,
                "changes": changes,
            },
        )
        ser = serialize_proposal(proposal)
        return ToolExecutionResult(
            ok=True,
            data={"proposal_id": proposal.id, "status": "pending", "changes": changes},
            display_summary=f"已生成团队策略调整确认单《{policy.label}》",
            proposal=ser,
        )

    # scope == "personal"
    user = ctx.db.get(User, ctx.current_user.id) or ctx.current_user
    prefs = parse_user_notify_preferences(user)
    updates_in: dict[str, Any] = {}
    for k, v in raw_settings.items():
        if k in _ALLOWED_PERSONAL_SETTINGS_KEYS:
            updates_in[k] = v
    for k in _ALLOWED_PERSONAL_SETTINGS_KEYS:
        if k in args and args[k] is not None and k not in updates_in:
            updates_in[k] = args[k]

    if not updates_in:
        raise ValueError("未提供可修改的个人设置项")

    validated: dict[str, Any] = {}
    changes: list[dict[str, Any]] = []

    if "deadline_notify_time" in updates_in:
        new_t = _validate_hhmm_str(updates_in["deadline_notify_time"], "期限每日提醒时间")
        old_t = user.deadline_notify_time or "09:00"
        if new_t != old_t:
            validated["deadline_notify_time"] = new_t
            changes.append({"label": _PERSONAL_SETTING_LABELS["deadline_notify_time"], "old_value": old_t, "new_value": new_t})

    if "daily_digest_enabled" in updates_in:
        new_b = bool(updates_in["daily_digest_enabled"])
        if new_b != prefs.daily_digest_enabled:
            validated["daily_digest_enabled"] = new_b
            changes.append({"label": _PERSONAL_SETTING_LABELS["daily_digest_enabled"], "old_value": _format_display_val(prefs.daily_digest_enabled), "new_value": _format_display_val(new_b)})

    if "daily_digest_time" in updates_in:
        new_dt = _validate_hhmm_str(updates_in["daily_digest_time"], "每日晨报推送时间")
        if new_dt != prefs.daily_digest_time:
            validated["daily_digest_time"] = new_dt
            changes.append({"label": _PERSONAL_SETTING_LABELS["daily_digest_time"], "old_value": prefs.daily_digest_time, "new_value": new_dt})

    if "phone_last4" in updates_in:
        new_p4 = clean_optional_str(updates_in["phone_last4"], max_len=4)
        if new_p4 != user.phone_last4:
            validated["phone_last4"] = new_p4
            changes.append({"label": _PERSONAL_SETTING_LABELS["phone_last4"], "old_value": _format_display_val(user.phone_last4), "new_value": _format_display_val(new_p4)})

    if "phone_os" in updates_in:
        new_os = str(updates_in["phone_os"]).strip().lower()
        if new_os not in ("ios", "android"):
            raise ValueError("手机系统类型仅支持 ios 或 android")
        if new_os != user.phone_os:
            validated["phone_os"] = new_os
            changes.append({"label": _PERSONAL_SETTING_LABELS["phone_os"], "old_value": user.phone_os, "new_value": new_os})

    if "court_auto_fetch_mode" in updates_in:
        raw_mode = updates_in["court_auto_fetch_mode"]
        mode_val = str(raw_mode).strip().lower() if raw_mode is not None else ""
        if mode_val and mode_val not in ALLOWED_COURT_AUTO_FETCH_MODES:
            raise ValueError(f"法院抓取策略仅支持：{'、'.join(ALLOWED_COURT_AUTO_FETCH_MODES)}")
        new_mode = mode_val or None
        if new_mode != user.court_auto_fetch_mode:
            validated["court_auto_fetch_mode"] = new_mode
            changes.append({"label": _PERSONAL_SETTING_LABELS["court_auto_fetch_mode"], "old_value": _format_display_val(user.court_auto_fetch_mode), "new_value": _format_display_val(new_mode)})

    if "default_deadline_offsets_days" in updates_in:
        raw_days = updates_in["default_deadline_offsets_days"]
        if not isinstance(raw_days, list):
            raise ValueError("default_deadline_offsets_days 必须为整数数组")
        new_days = sorted({int(x) for x in raw_days if 0 <= int(x) <= 365}, reverse=True)
        old_days = list(user.default_deadline_offsets_days or [])
        if new_days != old_days:
            validated["default_deadline_offsets_days"] = new_days
            changes.append({"label": _PERSONAL_SETTING_LABELS["default_deadline_offsets_days"], "old_value": _format_display_val(old_days), "new_value": _format_display_val(new_days)})

    if "default_schedule_offsets_minutes" in updates_in:
        raw_mins = updates_in["default_schedule_offsets_minutes"]
        if not isinstance(raw_mins, list):
            raise ValueError("default_schedule_offsets_minutes 必须为整数数组")
        new_mins = sorted({int(x) for x in raw_mins if 0 <= int(x) <= 43200}, reverse=True)
        old_mins = list(user.default_schedule_offsets_minutes or [])
        if new_mins != old_mins:
            validated["default_schedule_offsets_minutes"] = new_mins
            changes.append({"label": _PERSONAL_SETTING_LABELS["default_schedule_offsets_minutes"], "old_value": _format_display_val(old_mins), "new_value": _format_display_val(new_mins)})

    if "default_reminder_rules" in updates_in:
        raw_rules = updates_in["default_reminder_rules"]
        if not isinstance(raw_rules, list):
            raise ValueError("default_reminder_rules 必须为规则数组")
        norm_rules = normalize_reminder_rules(
            raw_rules,
            allow_sub_day=True,
            default_at_time=validated.get("deadline_notify_time") or user.deadline_notify_time or "09:00",
        )
        validated["default_reminder_rules"] = norm_rules
        changes.append({"label": _PERSONAL_SETTING_LABELS["default_reminder_rules"], "old_value": f"{len(user.default_reminder_rules or [])} 条规则", "new_value": f"{len(norm_rules)} 条规则"})

    if "notify_events" in updates_in:
        raw_ev = updates_in["notify_events"]
        if not isinstance(raw_ev, dict):
            raise ValueError("notify_events 必须为布尔开关字典")
        cur_events = prefs.events.model_dump()
        updated_events = dict(cur_events)
        ev_changed = False
        for ek, ev_val in raw_ev.items():
            if ek in cur_events:
                bval = bool(ev_val)
                if cur_events[ek] != bval:
                    updated_events[ek] = bval
                    ev_changed = True
        if ev_changed:
            validated["notify_events"] = updated_events
            changes.append({"label": _PERSONAL_SETTING_LABELS["notify_events"], "old_value": "当前开关", "new_value": "已调整通知事件开关"})

    if not validated:
        raise ValueError("个人设置与当前配置一致，无需变更")

    proposal = _create_proposal(
        ctx,
        action_type="update_settings",
        risk_level="normal",
        title="更新个人偏好设置",
        summary=f"拟更新您的 {len(changes)} 项个人提醒/抓取偏好设置，请核对后确认。",
        payload_json={
            "scope": "personal",
            "validated": validated,
            "changes": changes,
        },
    )
    ser = serialize_proposal(proposal)
    return ToolExecutionResult(
        ok=True,
        data={"proposal_id": proposal.id, "status": "pending", "changes": changes},
        display_summary=f"已生成个人设置修改确认单（{len(changes)} 项变更）",
        proposal=ser,
    )


# ---------------------------------------------------------------------------
# Proposal Confirmation & Cancellation Execution Engine
# ---------------------------------------------------------------------------
def _exec_create_or_update_case(
    session: Session, payload: dict[str, Any], user: User
) -> dict[str, Any]:
    assert user.id is not None
    mode = payload.get("mode")
    if mode == "create":
        fields = dict(payload.get("fields") or {})
        case_cat = CaseCategory(fields.get("case_category", "civil"))
        vis = CaseVisibility(fields.get("visibility", "team"))
        crime_type = clean_optional_str(fields.get("crime_type"))
        if case_cat == CaseCategory.CRIMINAL:
            crime_type = crime_type or ALLOWED_CRIME_TYPES[0]
        if crime_type is not None and crime_type not in ALLOWED_CRIME_TYPES:
            raise HTTPException(status_code=400, detail="犯罪类型不合法")

        subtype, stage = resolve_default_subtype_and_stage(
            case_cat,
            fields.get("procedure_subtype"),
            fields.get("current_stage"),
        )
        now = utcnow()
        existing_paths = {p for p in session.exec(select(Case.folder_rel_path)).all() if p}
        folder_rel_path = file_bridge.build_case_folder_rel_path(
            case_number=fields.get("case_number"),
            client_name=fields["client_name"],
            case_title=fields["case_title"],
            existing_paths=existing_paths,
        )
        case = Case(
            case_title=str(fields["case_title"]).strip(),
            case_number=clean_optional_str(fields.get("case_number")),
            case_category=case_cat,
            procedure_subtype=subtype,
            current_stage=stage,
            stage_entered_at=now,
            visibility=vis,
            owner_id=user.id,
            client_name=str(fields["client_name"]).strip(),
            client_id_last4=clean_optional_str(fields.get("client_id_last4"), max_len=4),
            case_side=clean_optional_str(fields.get("case_side")),
            opponent_name=clean_optional_str(fields.get("opponent_name")),
            handling_agency=clean_optional_str(fields.get("handling_agency")),
            judge_or_officer_name=clean_optional_str(fields.get("judge_or_officer_name")),
            judge_or_officer_phone=clean_optional_str(fields.get("judge_or_officer_phone")),
            is_foreign_related=bool(fields.get("is_foreign_related", False)),
            custody_status=clean_optional_str(fields.get("custody_status")),
            custody_place=clean_optional_str(fields.get("custody_place")),
            crime_type=crime_type,
            charge_name=clean_optional_str(fields.get("charge_name")),
            trial_mode=clean_optional_str(fields.get("trial_mode")),
            folder_rel_path=folder_rel_path,
            created_at=now,
            updated_at=now,
        )
        try:
            session.add(case)
            session.flush()
            assert case.id is not None
            session.add(CaseMember(case_id=case.id, user_id=user.id, role_in_case=CaseMemberRole.LEAD))
            record_audit_log(
                session,
                actor_user_id=user.id,
                action=AuditAction.CASE_CREATE,
                entity_type="case",
                entity_id=case.id,
                case_id=case.id,
                detail={"case_title": case.case_title, "source": "agent_proposal"},
            )
            file_bridge.ensure_case_directories(folder_rel_path)
        except Exception:
            file_bridge.release_empty_reserved_folder(folder_rel_path)
            raise
        return {"case_id": case.id, "case_title": case.case_title, "mode": "create"}

    # mode == "update"
    case_id = int(payload["case_id"])
    case = check_case_access(session.get(Case, case_id), user, session)
    assert case.id is not None
    updates = dict(payload.get("updates") or {})

    # Re-verify manage permission for sensitive changes
    sensitive_fields = {"visibility", "is_archived", "case_category"}
    if any(f in updates for f in sensitive_fields):
        check_case_access(case, user, session, require_manage=True)
    if updates.get("visibility") == CaseVisibility.PRIVATE.value and case.owner_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅案件负责人可将案件可见范围设为私密",
        )

    old_stage = case.current_stage
    old_visibility = case.visibility
    rule_affecting = ("case_category", "is_foreign_related", "custody_status", "crime_type")
    old_rule_snap = {f: getattr(case, f) for f in rule_affecting}

    for field, val in updates.items():
        if field == "case_category":
            case.case_category = CaseCategory(val)
        elif field == "visibility":
            case.visibility = CaseVisibility(val)
        elif field in _CASE_FIELD_LABELS:
            setattr(case, field, val)

    if case.case_category == CaseCategory.CRIMINAL:
        case.crime_type = clean_optional_str(case.crime_type) or ALLOWED_CRIME_TYPES[0]
    if case.crime_type is not None and case.crime_type not in ALLOWED_CRIME_TYPES:
        raise HTTPException(status_code=400, detail="犯罪类型不合法")

    if old_visibility != CaseVisibility.PRIVATE and case.visibility == CaseVisibility.PRIVATE:
        for om in session.exec(
            select(CaseMember).where(CaseMember.case_id == case.id, CaseMember.user_id != case.owner_id)
        ).all():
            session.delete(om)
        for cdl in session.exec(select(Deadline).where(Deadline.case_id == case.id)).all():
            cdl.personal_custom_alerts = [
                a for a in (cdl.personal_custom_alerts or [])
                if isinstance(a, dict) and a.get("user_id") == case.owner_id
            ]
            session.add(cdl)

    if "current_stage" in updates and case.current_stage != old_stage:
        case.stage_entered_at = utcnow()
    case.updated_at = utcnow()
    session.add(case)
    session.flush()

    if any(getattr(case, f) != old_rule_snap[f] for f in rule_affecting):
        for ev in session.exec(select(CaseEvent).where(CaseEvent.case_id == case.id)).all():
            derive_deadlines_for_event(session, case, ev)

    record_audit_log(
        session,
        actor_user_id=user.id,
        action=AuditAction.CASE_STAGE_CHANGE if case.current_stage != old_stage else AuditAction.CASE_UPDATE,
        entity_type="case",
        entity_id=case.id,
        case_id=case.id,
        detail={"updates": updates, "source": "agent_proposal"},
    )
    return {"case_id": case.id, "case_title": case.case_title, "mode": "update"}


def _exec_delete_case(
    session: Session, payload: dict[str, Any], user: User
) -> dict[str, Any]:
    case_id = int(payload["case_id"])
    # Second require_manage check at confirmation execution time
    case = check_case_access(
        session.get(Case, case_id),
        user,
        session,
        require_manage=True,
    )
    title = case.case_title
    deleted_ids = _delete_cases_cascade(session, [case], user)
    return {"deleted_case_id": deleted_ids[0] if deleted_ids else case_id, "case_title": title}


def _exec_update_or_delete_schedule(
    session: Session, payload: dict[str, Any], user: User
) -> dict[str, Any]:
    assert user.id is not None
    schedule_id = int(payload["schedule_id"])
    operation = str(payload.get("operation") or "update")
    sched = _check_schedule_access(session, session.get(ScheduleItem, schedule_id), user)

    if operation == "delete":
        title = sched.title
        cid = sched.case_id
        record_audit_log(
            session,
            actor_user_id=user.id,
            action=AuditAction.SCHEDULE_DELETE,
            entity_type="schedule_item",
            entity_id=sched.id,
            case_id=cid,
            detail={"title": title, "source": "agent_proposal"},
        )
        session.delete(sched)
        return {"deleted_schedule_id": schedule_id, "title": title}

    updates = dict(payload.get("updates") or {})
    if "title" in updates:
        sched.title = str(updates["title"]).strip()
    if "category" in updates:
        sched.category = str(updates["category"]).strip()
    if "location" in updates:
        sched.location = updates["location"]
    if "risk_level" in updates:
        sched.risk_level = RiskLevel(updates["risk_level"])
    if "start_time" in updates:
        sched.start_time = _parse_iso_datetime(updates["start_time"], "start_time")
    else:
        sched.start_time = _db_to_utc(sched.start_time)
    if "end_time" in updates:
        sched.end_time = _parse_iso_datetime(updates["end_time"], "end_time")
    else:
        sched.end_time = _db_to_utc(sched.end_time)
    if sched.end_time <= sched.start_time:
        raise HTTPException(status_code=400, detail="日程结束时间必须晚于开始时间")

    session.add(sched)
    record_audit_log(
        session,
        actor_user_id=user.id,
        action=AuditAction.SCHEDULE_UPDATE,
        entity_type="schedule_item",
        entity_id=sched.id,
        case_id=sched.case_id,
        detail={"title": sched.title, "updates": updates, "source": "agent_proposal"},
    )
    return {"schedule_id": sched.id, "title": sched.title}


def _exec_record_event_or_deadline(
    session: Session, payload: dict[str, Any], user: User
) -> dict[str, Any]:
    assert user.id is not None
    case = check_case_access(session.get(Case, int(payload["case_id"])), user, session)
    assert case.id is not None
    mode = payload.get("mode")

    if mode == "event":
        ev_date = date.fromisoformat(str(payload["event_date"])[:10])
        ev = CaseEvent(
            case_id=case.id,
            event_type=str(payload["event_type"]).strip(),
            event_date=ev_date,
            service_method=str(payload.get("service_method") or "electronic"),
            authority_specified_days=payload.get("authority_specified_days"),
            notes=payload.get("notes"),
            created_by=user.id,
        )
        session.add(ev)
        session.flush()
        derived = derive_deadlines_for_event(session, case, ev)

        suggested = suggest_stage_for_event(
            case.case_category.value,
            ev.event_type,
            procedure_subtype=case.procedure_subtype,
            current_stage=case.current_stage,
        )
        if suggested and suggested != case.current_stage:
            now = utcnow()
            case.current_stage = suggested
            case.stage_entered_at = now
            case.updated_at = now
            session.add(case)

        record_audit_log(
            session,
            actor_user_id=user.id,
            action=AuditAction.CASE_EVENT_CREATE,
            entity_type="case_event",
            entity_id=ev.id,
            case_id=case.id,
            detail={
                "event_type": ev.event_type,
                "event_date": ev.event_date.isoformat(),
                "derived_deadlines": len(derived),
                "source": "agent_proposal",
            },
        )
        return {
            "event_id": ev.id,
            "derived_deadline_ids": [d.id for d in derived],
            "derived_count": len(derived),
        }

    # mode == "custom_deadline": deterministic calculation via deadline_engine
    calc_params = dict(payload.get("calc_params") or {})
    roll_mode = HolidayRollMode(payload.get("holiday_roll_mode", "roll_workday"))
    risk_level = RiskLevel(payload.get("risk_level", "high"))
    base_d = date.fromisoformat(str(calc_params["base_date"])[:10])
    calc = calculate_due_date(
        event_date=base_d,
        duration_value=int(calc_params.get("duration_value", 0)),
        duration_unit=str(calc_params.get("duration_unit", "days")),
        holiday_roll_mode=roll_mode,
        service_method=str(calc_params.get("service_method", "electronic")),
    )
    dl = Deadline(
        case_id=case.id,
        source_event_id=None,
        rule_code="CUSTOM",
        title=str(payload["title"]).strip(),
        legal_basis=payload.get("legal_basis"),
        base_date=calc.base_date,
        raw_due_date=calc.raw_due_date,
        due_date=calc.due_date,
        holiday_roll_mode=roll_mode,
        roll_reason=calc.roll_reason,
        risk_level=risk_level,
        is_manual_override=True,
        override_by=user.id,
        override_at=utcnow(),
        override_reason=payload.get("override_reason") or "AI 助手确认录入自定义期限",
        is_completed=False,
        notify_target_type=NotifyTargetType.CASE_TEAM,
        custom_notify_user_ids=[],
        reminder_offsets_days=list(user.default_deadline_offsets_days or [7, 3, 1, 0]),
        reminder_rules=[],
        personal_custom_alerts=[],
    )
    session.add(dl)
    session.flush()
    record_audit_log(
        session,
        actor_user_id=user.id,
        action=AuditAction.DEADLINE_CREATE,
        entity_type="deadline",
        entity_id=dl.id,
        case_id=case.id,
        detail={
            "title": dl.title,
            "due_date": dl.due_date.isoformat(),
            "rule_code": "CUSTOM",
            "source": "agent_proposal",
        },
    )
    return {
        "deadline_id": dl.id,
        "title": dl.title,
        "due_date": dl.due_date.isoformat(),
        "roll_reason": dl.roll_reason,
    }


def _exec_confirm_triage_or_attach_file(
    session: Session, payload: dict[str, Any], user: User
) -> dict[str, Any]:
    assert user.id is not None
    target_case = check_case_access(session.get(Case, int(payload["case_id"])), user, session)
    assert target_case.id is not None
    mode = payload.get("mode")

    if mode == "confirm_triage":
        triage_id = int(payload["triage_id"])
        locked = session.exec(
            select(InboxTriageItem)
            .where(InboxTriageItem.id == triage_id)
            .with_for_update()
        ).first()
        item = check_triage_access(session, user, locked)
        if item.status == TriageStatus.CONFIRMED:
            raise HTTPException(status_code=409, detail="该收件箱条目已确认入案")
        if target_case.visibility == CaseVisibility.PRIVATE and item.owner_user_id != user.id:
            raise HTTPException(status_code=403, detail="禁止将他人的收件箱条目归入私密案件")

        kwargs = build_confirm_kwargs_from_triage(item, target_case)
        if payload.get("file_subfolder"):
            kwargs["file_subfolder"] = payload["file_subfolder"]
        if payload.get("event_type"):
            kwargs["event_type"] = payload["event_type"]
        if payload.get("event_date"):
            kwargs["event_date"] = date.fromisoformat(str(payload["event_date"])[:10])
        if payload.get("authority_specified_days") is not None:
            kwargs["authority_specified_days"] = int(payload["authority_specified_days"])
        if payload.get("hearing_start"):
            hs = _parse_iso_datetime(payload["hearing_start"], "hearing_start")
            he = (
                _parse_iso_datetime(payload["hearing_end"], "hearing_end")
                if payload.get("hearing_end")
                else hs + timedelta(minutes=90)
            )
            kwargs["hearing_start"] = hs
            kwargs["hearing_end"] = he
            kwargs["hearing_title"] = payload.get("hearing_title") or kwargs.get("hearing_title") or "开庭审理"
            kwargs["hearing_location"] = payload.get("hearing_location") or kwargs.get("hearing_location")

        res = apply_triage_to_case(
            session,
            item=item,
            actor_user=user,
            target_case=target_case,
            **kwargs,
        )
        return {
            "triage_id": triage_id,
            "case_id": res.case_id,
            "created_event_id": res.created_event_id,
            "generated_deadline_count": res.generated_deadline_count,
            "created_schedule_id": res.created_schedule_id,
            "archived_documents": res.archived_documents,
        }

    # mode == "attach_file"
    attachment_id = str(payload["attachment_id"])
    sess_id = int(payload["session_id"])
    subfolder = str(payload["subfolder"])
    if subfolder not in file_bridge.STANDARD_CASE_SUBFOLDERS:
        raise HTTPException(status_code=400, detail="目标归档子目录不合法")
    try:
        att = get_session_attachment(user_id=user.id, session_id=sess_id, attachment_id=attachment_id)
    except AttachmentError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    desired_name = clean_optional_str(payload.get("file_name"), max_len=120) or att.file_name
    new_rel = file_bridge.move_rel_file_to_case(
        att.rel_path,
        target_case.folder_rel_path,
        subfolder,
        desired_filename=desired_name,
    )
    doc = Document(
        case_id=target_case.id,
        folder_category=subfolder,
        file_name=Path(new_rel).name,
        rel_file_path=new_rel,
        doc_subtype=clean_optional_str(payload.get("doc_subtype"), max_len=80),
        uploaded_by=user.id,
    )
    session.add(doc)
    session.flush()
    record_audit_log(
        session,
        actor_user_id=user.id,
        action=AuditAction.CASE_FILE_UPLOAD,
        entity_type="document",
        entity_id=doc.id,
        case_id=target_case.id,
        detail={"subfolder": subfolder, "rel_file_path": new_rel, "source": "agent_proposal"},
    )
    return {
        "document_id": doc.id,
        "case_id": target_case.id,
        "subfolder": subfolder,
        "file_name": doc.file_name,
        "rel_file_path": new_rel,
    }


def _exec_update_settings(
    session: Session, payload: dict[str, Any], user: User
) -> dict[str, Any]:
    assert user.id is not None
    scope = payload.get("scope")

    if scope == "team_triage_policy":
        if user.system_role != SystemRole.ADMIN:
            raise HTTPException(status_code=403, detail="仅管理员可调整团队自动分拣策略")
        policy_key = str(payload["policy_key"])
        mode = str(payload["mode"])
        if mode not in ("auto_archive", "require_confirm"):
            raise HTTPException(status_code=400, detail="策略模式不合法")
        seed_auto_triage_policies(session)
        policy = session.exec(
            select(AutoTriagePolicy).where(AutoTriagePolicy.policy_key == policy_key)
        ).first()
        if policy is None:
            raise HTTPException(status_code=404, detail="团队分拣策略不存在")
        policy.mode = mode
        policy.updated_by = user.id
        policy.updated_at = utcnow()
        session.add(policy)
        record_audit_log(
            session,
            actor_user_id=user.id,
            action=AuditAction.TRIAGE_POLICY_UPDATE,
            entity_type="auto_triage_policy",
            entity_id=policy.id,
            detail={"policy_key": policy.policy_key, "mode": mode, "source": "agent_proposal"},
        )
        return {"policy_key": policy.policy_key, "mode": policy.mode}

    validated = dict(payload.get("validated") or {})
    # Re-enforce forbidden keys at execution time
    if set(validated.keys()) & _FORBIDDEN_SETTINGS_KEYS:
        raise HTTPException(status_code=403, detail="禁止修改受保护的安全配置项")

    db_user = session.get(User, user.id)
    if db_user is None:
        raise HTTPException(status_code=404, detail="用户不存在")

    prefs = parse_user_notify_preferences(db_user)
    prefs_dirty = False
    legacy_changed = False

    if "deadline_notify_time" in validated:
        db_user.deadline_notify_time = str(validated["deadline_notify_time"])
        legacy_changed = True
    if "default_deadline_offsets_days" in validated:
        db_user.default_deadline_offsets_days = list(validated["default_deadline_offsets_days"])
        legacy_changed = True
    if "default_schedule_offsets_minutes" in validated:
        db_user.default_schedule_offsets_minutes = list(validated["default_schedule_offsets_minutes"])
        legacy_changed = True
    if "default_reminder_rules" in validated:
        norm = normalize_reminder_rules(
            validated["default_reminder_rules"],
            allow_sub_day=True,
            default_at_time=db_user.deadline_notify_time or "09:00",
        )
        db_user.default_reminder_rules = norm
        dl_days, first_at, sched_mins = split_rules_to_legacy_offsets(norm)
        db_user.default_deadline_offsets_days = dl_days
        if first_at:
            db_user.deadline_notify_time = first_at
        db_user.default_schedule_offsets_minutes = sched_mins
        legacy_changed = False
    elif legacy_changed:
        db_user.default_reminder_rules = rules_from_legacy_user_prefs(
            list(db_user.default_deadline_offsets_days or []),
            db_user.deadline_notify_time or "09:00",
            list(db_user.default_schedule_offsets_minutes or []),
        )

    if "daily_digest_enabled" in validated:
        prefs.daily_digest_enabled = bool(validated["daily_digest_enabled"])
        prefs_dirty = True
    if "daily_digest_time" in validated:
        prefs.daily_digest_time = str(validated["daily_digest_time"])
        prefs_dirty = True
    if "notify_events" in validated:
        ev_map = validated["notify_events"]
        for k, v in ev_map.items():
            if hasattr(prefs.events, k):
                setattr(prefs.events, k, bool(v))
                prefs_dirty = True
    if prefs_dirty:
        db_user.notify_preferences = normalize_notify_preferences(prefs).model_dump()

    if "phone_last4" in validated:
        db_user.phone_last4 = validated["phone_last4"]
    if "phone_os" in validated:
        db_user.phone_os = str(validated["phone_os"])
    if "court_auto_fetch_mode" in validated:
        db_user.court_auto_fetch_mode = validated["court_auto_fetch_mode"]

    session.add(db_user)
    record_audit_log(
        session,
        actor_user_id=user.id,
        action=AuditAction.USER_UPDATE,
        entity_type="user",
        entity_id=db_user.id,
        detail={"updated_keys": sorted(validated.keys()), "source": "agent_proposal"},
    )
    return {"updated_keys": sorted(validated.keys())}


def confirm_proposal(
    session: Session,
    proposal_id: int,
    current_user: User,
) -> AgentProposal:
    """Atomically verify ownership, 24h expiry, and permissions, then execute the proposal."""
    locked = session.exec(
        select(AgentProposal)
        .where(AgentProposal.id == proposal_id)
        .with_for_update()
    ).first()
    if locked is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="确认卡片不存在")
    if locked.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅发起人本人可确认此操作")
    if locked.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该操作已处理，请勿重复确认",
        )
    if is_proposal_expired(locked):
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="该确认卡片已超过 24 小时过期，请重新发起请求",
        )

    action = locked.action_type
    payload = dict(locked.payload_json or {})

    if action == "create_or_update_case":
        result = _exec_create_or_update_case(session, payload, current_user)
    elif action == "delete_case":
        result = _exec_delete_case(session, payload, current_user)
    elif action == "update_or_delete_schedule":
        result = _exec_update_or_delete_schedule(session, payload, current_user)
    elif action == "record_event_or_deadline":
        result = _exec_record_event_or_deadline(session, payload, current_user)
    elif action == "confirm_triage_or_attach_file":
        result = _exec_confirm_triage_or_attach_file(session, payload, current_user)
    elif action == "update_settings":
        result = _exec_update_settings(session, payload, current_user)
    else:
        raise HTTPException(status_code=400, detail=f"不支持的确认操作类型：{action}")

    # Re-fetch in case _exec_delete_case already committed
    proposal_obj = session.get(AgentProposal, proposal_id)
    assert proposal_obj is not None
    proposal_obj.status = "confirmed"
    proposal_obj.resolved_at = utcnow()
    proposal_obj.result_json = result
    session.add(proposal_obj)
    session.commit()
    session.refresh(proposal_obj)
    return proposal_obj


def cancel_proposal(
    session: Session,
    proposal_id: int,
    current_user: User,
) -> AgentProposal:
    """Cancel a pending proposal owned by current_user."""
    locked = session.exec(
        select(AgentProposal)
        .where(AgentProposal.id == proposal_id)
        .with_for_update()
    ).first()
    if locked is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="确认卡片不存在")
    if locked.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="仅发起人本人可取消此操作")
    if locked.status != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该操作已处理，无法取消")

    locked.status = "cancelled"
    locked.resolved_at = utcnow()
    session.add(locked)
    session.commit()
    session.refresh(locked)
    return locked


def register_confirm_tools(registry: ToolRegistry) -> None:
    registry.register(
        RegisteredTool(
            name="propose_create_or_update_case",
            tier="confirm_write",
            display_title="生成案件变更确认单",
            description="提议新建案件或修改已有案件信息（生成确认卡片，点击确认后生效；修改可见性/归档状态/案件类别需管理权限）。",
            parameters={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["create", "update"], "description": "create 新建 / update 修改"},
                    "case_id": {"type": "integer", "description": "修改案件时必填"},
                    "case_title": {"type": "string", "description": "案件名称"},
                    "case_number": {"type": "string", "description": "案号"},
                    "case_category": {"type": "string", "enum": [c.value for c in CaseCategory]},
                    "procedure_subtype": {"type": "string", "description": "程序子类型（如 一审/二审/侦查/审查起诉）"},
                    "current_stage": {"type": "string", "description": "当前办案阶段"},
                    "visibility": {"type": "string", "enum": ["team", "private"]},
                    "client_name": {"type": "string", "description": "委托人名称"},
                    "opponent_name": {"type": "string", "description": "对方当事人"},
                    "handling_agency": {"type": "string", "description": "办案机关"},
                    "judge_or_officer_name": {"type": "string", "description": "承办法官/检察官/警官"},
                    "judge_or_officer_phone": {"type": "string", "description": "承办人电话"},
                    "is_foreign_related": {"type": "boolean"},
                    "custody_status": {"type": "string"},
                    "custody_place": {"type": "string"},
                    "crime_type": {"type": "string", "enum": list(ALLOWED_CRIME_TYPES)},
                    "charge_name": {"type": "string"},
                    "trial_mode": {"type": "string"},
                    "is_archived": {"type": "boolean"},
                    "evidence_quote": {"type": "string", "description": "原文摘录或变更说明"},
                },
            },
            handler=_tool_propose_create_or_update_case,
        )
    )

    registry.register(
        RegisteredTool(
            name="propose_delete_case",
            tier="confirm_write",
            display_title="生成删案确认单",
            description="提议永久删除单个案件（高危操作，仅支持单案且需管理权限；卡片展示将被永久清理的期限/日程/文书及磁盘文件数量）。",
            parameters={
                "type": "object",
                "properties": {
                    "case_id": {"type": "integer", "description": "待永久删除的单个案件 ID"},
                    "reason": {"type": "string", "description": "删除原因说明"},
                },
                "required": ["case_id"],
            },
            handler=_tool_propose_delete_case,
        )
    )

    registry.register(
        RegisteredTool(
            name="propose_update_or_delete_schedule",
            tier="confirm_write",
            display_title="生成日程变更确认单",
            description="提议修改已有日程（如开庭改期、改地点）或删除日程，生成确认卡片；禁止操作他人私人日程。",
            parameters={
                "type": "object",
                "properties": {
                    "operation": {"type": "string", "enum": ["update", "delete"]},
                    "schedule_id": {"type": "integer", "description": "日程 ID"},
                    "title": {"type": "string"},
                    "category": {"type": "string", "enum": list(SCHEDULE_CATEGORY_LABELS.keys())},
                    "start_time": {"type": "string", "description": "新开始时间 ISO 格式"},
                    "end_time": {"type": "string", "description": "新结束时间 ISO 格式"},
                    "location": {"type": "string", "description": "新地点"},
                    "risk_level": {"type": "string", "enum": [r.value for r in RiskLevel]},
                    "evidence_quote": {"type": "string", "description": "改期或取消的原文依据"},
                },
                "required": ["operation", "schedule_id"],
            },
            handler=_tool_propose_update_or_delete_schedule,
        )
    )

    registry.register(
        RegisteredTool(
            name="propose_record_event_or_deadline",
            tier="confirm_write",
            display_title="生成事件与期限确认单",
            description="提议录入标准程序事件（由系统期限引擎自动派生法定期限），或录入规则外自定义期限（由系统期限引擎按中国法定节假日/调休表精确计算最终到期日）。严禁自行心算到期日。",
            parameters={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["event", "custom_deadline"]},
                    "case_id": {"type": "integer", "description": "案件 ID"},
                    "event_type": {"type": "string", "description": "mode=event 时的标准事件标识"},
                    "event_date": {"type": "string", "description": "mode=event 时的事件/送达日期 YYYY-MM-DD"},
                    "service_method": {"type": "string", "enum": ["electronic", "direct", "announcement_30", "announcement_60"]},
                    "authority_specified_days": {"type": "integer", "description": "办案机关特别指定的天数"},
                    "notes": {"type": "string"},
                    "title": {"type": "string", "description": "mode=custom_deadline 时的期限名称"},
                    "base_date": {"type": "string", "description": "mode=custom_deadline 相对时长起算日 YYYY-MM-DD"},
                    "duration_value": {"type": "integer", "description": "相对时长数值"},
                    "duration_unit": {"type": "string", "enum": ["days", "months", "years"]},
                    "due_date": {"type": "string", "description": "文书已明确写死的截止日 YYYY-MM-DD"},
                    "holiday_roll_mode": {
                        "type": "string",
                        "enum": [m.value for m in HolidayRollMode],
                        "description": "节假日顺延方式（默认 roll_workday）",
                    },
                    "legal_basis": {"type": "string"},
                    "risk_level": {"type": "string", "enum": [r.value for r in RiskLevel]},
                    "override_reason": {"type": "string"},
                    "evidence_quote": {"type": "string", "description": "文书原文摘录"},
                },
                "required": ["mode", "case_id"],
            },
            handler=_tool_propose_record_event_or_deadline,
        )
    )

    registry.register(
        RegisteredTool(
            name="propose_confirm_triage_or_attach_file",
            tier="confirm_write",
            display_title="生成归档确认单",
            description="提议确认收件箱条目入案，或将本次对话上传的临时附件归档到指定案件的 5 个标准子目录之一。",
            parameters={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["confirm_triage", "attach_file"]},
                    "case_id": {"type": "integer", "description": "目标案件 ID"},
                    "triage_id": {"type": "integer", "description": "mode=confirm_triage 时必填"},
                    "attachment_id": {"type": "string", "description": "mode=attach_file 时必填"},
                    "subfolder": {
                        "type": "string",
                        "enum": list(file_bridge.STANDARD_CASE_SUBFOLDERS),
                        "description": "目标标准子目录",
                    },
                    "file_subfolder": {
                        "type": "string",
                        "enum": list(file_bridge.STANDARD_CASE_SUBFOLDERS),
                        "description": "confirm_triage 时的目标子目录",
                    },
                    "file_name": {"type": "string", "description": "归档文件名（可选）"},
                    "doc_subtype": {"type": "string", "description": "文书子类说明（可选）"},
                    "event_type": {"type": "string"},
                    "event_date": {"type": "string"},
                    "authority_specified_days": {"type": "integer"},
                    "hearing_start": {"type": "string"},
                    "hearing_end": {"type": "string"},
                    "hearing_location": {"type": "string"},
                    "hearing_title": {"type": "string"},
                    "evidence_quote": {"type": "string"},
                },
                "required": ["mode", "case_id"],
            },
            handler=_tool_propose_confirm_triage_or_attach_file,
        )
    )

    registry.register(
        RegisteredTool(
            name="propose_update_settings",
            tier="confirm_write",
            display_title="生成设置修改确认单",
            description="提议修改当前用户的提醒/晨报/手机号后4位/法院抓取偏好，或由管理员调整团队自动分拣策略开关（禁止改密码、角色与 Webhook 地址）。",
            parameters={
                "type": "object",
                "properties": {
                    "scope": {"type": "string", "enum": ["personal", "team_triage_policy"]},
                    "settings": {"type": "object", "description": "personal 模式下待修改字段"},
                    "deadline_notify_time": {"type": "string"},
                    "daily_digest_enabled": {"type": "boolean"},
                    "daily_digest_time": {"type": "string"},
                    "phone_last4": {"type": "string"},
                    "phone_os": {"type": "string", "enum": ["ios", "android"]},
                    "court_auto_fetch_mode": {"type": "string", "enum": list(ALLOWED_COURT_AUTO_FETCH_MODES)},
                    "default_deadline_offsets_days": {"type": "array", "items": {"type": "integer"}},
                    "default_schedule_offsets_minutes": {"type": "array", "items": {"type": "integer"}},
                    "notify_events": {"type": "object"},
                    "policy_key": {"type": "string", "description": "team_triage_policy 模式下的策略键"},
                    "mode": {"type": "string", "enum": ["auto_archive", "require_confirm"]},
                },
                "required": ["scope"],
            },
            handler=_tool_propose_update_settings,
        )
    )
