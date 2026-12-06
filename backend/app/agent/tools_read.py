"""6 read-only native Agent tools (strict PRIVATE isolation and zero secret leakage)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlmodel import Session, col, select

from app.agent.attachments import (
    DEFAULT_PAGES_PER_READ,
    MAX_PAGES_PER_READ,
    AttachmentError,
    extract_file_pages,
    get_session_attachment,
)
from app.agent.registry import RegisteredTool, ToolContext, ToolExecutionResult, ToolRegistry
from app.api.calendar import (
    _case_lawyer_participants,
    _db_to_utc,
    _detect_schedule_conflicts,
    _load_calendar_data,
    _to_shanghai,
)
from app.api.cases import _compute_stage_days, _fetch_case_members
from app.config import get_settings
from app.core.constants import ALLOWED_NOTIFY_CHANNELS, RISK_LEVEL_LABELS, get_schedule_category_label
from app.core.security import (
    check_case_access,
    filter_visible_triage_items,
    get_accessible_case_ids_filter,
)
from app.core.seed import seed_auto_triage_policies
from app.models.entities import (
    AutoTriagePolicy,
    Case,
    CaseCategory,
    CaseEvent,
    Deadline,
    Document,
    InboxTriageItem,
    ScheduleItem,
    SystemRole,
    TriageStatus,
    User,
)
from app.services import file_bridge
from app.services.notify_formatter import parse_user_notify_preferences
from app.services.reminder_rules import rules_from_legacy_user_prefs
from app.services.wecom_notifier import get_user_notify_targets

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
NEARBY_CONFLICT_WINDOW_MINUTES = 120


def _parse_iso_date(raw: Any, default: Optional[date] = None) -> Optional[date]:
    if raw is None or raw == "":
        return default
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    text = str(raw).strip()
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10])
        except ValueError as exc:
            raise ValueError(f"日期格式无效，应为 YYYY-MM-DD：{text}") from exc
    raise ValueError(f"日期格式无效，应为 YYYY-MM-DD：{text}")


def find_same_day_nearby_conflicts(
    session: Session,
    user: User,
    *,
    start_utc: datetime,
    end_utc: datetime,
    exclude_schedule_id: Optional[int] = None,
    window_minutes: int = NEARBY_CONFLICT_WINDOW_MINUTES,
) -> list[dict[str, Any]]:
    """Find same-day overlapping or within-±2h schedules visible to the user."""
    st_sh = _to_shanghai(start_utc)
    day_target = st_sh.date()
    _, schedules, case_map, _, _ = _load_calendar_data(
        user=user,
        session=session,
        scope="my",
        start=day_target,
        end=day_target,
        include_completed=False,
    )
    window = timedelta(minutes=window_minutes)
    alerts: list[dict[str, Any]] = []
    for sched in schedules:
        if sched.id is None or sched.id == exclude_schedule_id:
            continue
        s_start = _db_to_utc(sched.start_time)
        s_end = _db_to_utc(sched.end_time)
        # Direct overlap or gap <= window_minutes on the same Shanghai date
        overlaps = s_start < end_utc and s_end > start_utc
        gap_before = abs((start_utc - s_end).total_seconds()) / 60.0
        gap_after = abs((s_start - end_utc).total_seconds()) / 60.0
        if overlaps or (s_start <= end_utc + window and s_end >= start_utc - window):
            s_sh = _to_shanghai(s_start)
            e_sh = _to_shanghai(s_end)
            if s_sh.date() != day_target and e_sh.date() != day_target:
                continue
            c = case_map.get(sched.case_id) if sched.case_id else None
            relation = "时间重叠" if overlaps else f"间隔约 {int(min(gap_before, gap_after))} 分钟（同日 ±2 小时内）"
            alerts.append(
                {
                    "schedule_id": sched.id,
                    "title": sched.title,
                    "category_label": get_schedule_category_label(sched.category),
                    "start_time": s_sh.isoformat(),
                    "end_time": e_sh.isoformat(),
                    "location": sched.location,
                    "case_title": c.case_title if c else None,
                    "relation": relation,
                }
            )
    return alerts


def find_nearby_pairs_in_schedules(
    schedules: list[ScheduleItem],
    *,
    window_minutes: int = NEARBY_CONFLICT_WINDOW_MINUTES,
) -> list[dict[str, Any]]:
    """Detect same-day ±2h nearby/overlapping pairs among an already-filtered schedule list."""
    active = [s for s in schedules if not s.is_completed and s.id is not None]
    active.sort(key=lambda s: (_db_to_utc(s.start_time), s.id or 0))
    window = timedelta(minutes=window_minutes)
    warnings: list[dict[str, Any]] = []
    for i, a in enumerate(active):
        a_st = _db_to_utc(a.start_time)
        a_en = _db_to_utc(a.end_time)
        a_day = _to_shanghai(a_st).date()
        for b in active[i + 1 :]:
            b_st = _db_to_utc(b.start_time)
            b_en = _db_to_utc(b.end_time)
            if b_st > a_en + window:
                break
            if _to_shanghai(b_st).date() != a_day:
                continue
            overlaps = b_st < a_en
            gap_mins = 0 if overlaps else int((b_st - a_en).total_seconds() // 60)
            warnings.append(
                {
                    "schedule_id_a": a.id,
                    "title_a": a.title,
                    "start_a": _to_shanghai(a_st).isoformat(),
                    "end_a": _to_shanghai(a_en).isoformat(),
                    "schedule_id_b": b.id,
                    "title_b": b.title,
                    "start_b": _to_shanghai(b_st).isoformat(),
                    "end_b": _to_shanghai(b_en).isoformat(),
                    "overlap": overlaps,
                    "gap_minutes": gap_mins,
                    "message": (
                        f"《{a.title}》与《{b.title}》时间重叠"
                        if overlaps
                        else f"《{a.title}》与《{b.title}》同日仅间隔 {gap_mins} 分钟（±2小时内）"
                    ),
                }
            )
    return warnings


# ---------------------------------------------------------------------------
# Tool 1: search_cases
# ---------------------------------------------------------------------------
async def _tool_search_cases(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    accessible_ids = get_accessible_case_ids_filter(ctx.current_user, ctx.db)
    if not accessible_ids:
        return ToolExecutionResult(
            ok=True,
            data={"total": 0, "cases": []},
            display_summary="已检索案件（0 条匹配）",
        )

    stmt = select(Case).where(col(Case.id).in_(accessible_ids))
    raw_cat = args.get("case_category")
    if raw_cat:
        try:
            stmt = stmt.where(Case.case_category == CaseCategory(str(raw_cat).strip()))
        except ValueError as exc:
            raise ValueError(f"不支持的案件类别：{raw_cat}") from exc

    is_archived = args.get("is_archived")
    if is_archived is not None:
        stmt = stmt.where(Case.is_archived == bool(is_archived))

    cases = list(ctx.db.exec(stmt.order_by(col(Case.updated_at).desc(), col(Case.id).desc())).all())

    keyword = str(args.get("keyword") or "").strip().lower()
    case_number = str(args.get("case_number") or "").strip().lower()
    client_name = str(args.get("client_name") or "").strip().lower()
    opponent_name = str(args.get("opponent_name") or "").strip().lower()
    current_stage = str(args.get("current_stage") or "").strip().lower()

    filtered: list[Case] = []
    for c in cases:
        if case_number and case_number not in (c.case_number or "").lower():
            continue
        if client_name and client_name not in (c.client_name or "").lower():
            continue
        if opponent_name and opponent_name not in (c.opponent_name or "").lower():
            continue
        if current_stage and current_stage not in (c.current_stage or "").lower():
            continue
        if keyword:
            haystack = " ".join(
                [
                    c.case_title or "",
                    c.case_number or "",
                    c.client_name or "",
                    c.opponent_name or "",
                    c.handling_agency or "",
                    c.judge_or_officer_name or "",
                    c.charge_name or "",
                ]
            ).lower()
            if keyword not in haystack:
                continue
        filtered.append(c)

    limit = max(1, min(int(args.get("limit") or 20), 50))
    total = len(filtered)
    sliced = filtered[:limit]
    case_ids = [c.id for c in sliced if c.id is not None]

    open_deadlines = (
        ctx.db.exec(
            select(Deadline).where(
                col(Deadline.case_id).in_(case_ids),
                Deadline.is_completed == False,  # noqa: E712
            )
        ).all()
        if case_ids
        else []
    )
    dl_counts: dict[int, int] = {}
    next_dl: dict[int, date] = {}
    for dl in open_deadlines:
        dl_counts[dl.case_id] = dl_counts.get(dl.case_id, 0) + 1
        prev = next_dl.get(dl.case_id)
        if prev is None or dl.due_date < prev:
            next_dl[dl.case_id] = dl.due_date

    items: list[dict[str, Any]] = []
    for c in sliced:
        assert c.id is not None
        elapsed, is_stale = _compute_stage_days(c)
        items.append(
            {
                "id": c.id,
                "case_title": c.case_title,
                "case_number": c.case_number,
                "case_category": c.case_category.value,
                "procedure_subtype": c.procedure_subtype,
                "current_stage": c.current_stage,
                "stage_days_elapsed": elapsed,
                "stale_warning": is_stale,
                "visibility": c.visibility.value,
                "client_name": c.client_name,
                "opponent_name": c.opponent_name,
                "handling_agency": c.handling_agency,
                "judge_or_officer_name": c.judge_or_officer_name,
                "judge_or_officer_phone": c.judge_or_officer_phone,
                "custody_status": c.custody_status,
                "charge_name": c.charge_name,
                "is_archived": c.is_archived,
                "open_deadlines_count": dl_counts.get(c.id, 0),
                "next_deadline_date": next_dl[c.id].isoformat() if c.id in next_dl else None,
            }
        )

    return ToolExecutionResult(
        ok=True,
        data={"total": total, "returned": len(items), "cases": items},
        display_summary=f"已检索到 {total} 个案件",
    )


# ---------------------------------------------------------------------------
# Tool 2: get_case_detail
# ---------------------------------------------------------------------------
async def _tool_get_case_detail(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    raw_id = args.get("case_id")
    if raw_id is None:
        if ctx.bound_case_id is not None:
            raw_id = ctx.bound_case_id
        else:
            raise ValueError("请提供要查询的案件编号 (case_id)")
    case_id = int(raw_id)
    case = check_case_access(ctx.db.get(Case, case_id), ctx.current_user, ctx.db)
    assert case.id is not None

    elapsed, is_stale = _compute_stage_days(case)
    members = _fetch_case_members(ctx.db, [case.id]).get(case.id, [])
    events = list(
        ctx.db.exec(
            select(CaseEvent)
            .where(CaseEvent.case_id == case.id)
            .order_by(col(CaseEvent.event_date).desc(), col(CaseEvent.id).desc())
            .limit(30)
        ).all()
    )
    deadlines = list(
        ctx.db.exec(
            select(Deadline)
            .where(Deadline.case_id == case.id)
            .order_by(col(Deadline.is_completed), col(Deadline.due_date))
        ).all()
    )
    schedules = list(
        ctx.db.exec(
            select(ScheduleItem)
            .where(ScheduleItem.case_id == case.id)
            .order_by(col(ScheduleItem.is_completed), col(ScheduleItem.start_time))
            .limit(30)
        ).all()
    )
    documents = list(
        ctx.db.exec(
            select(Document)
            .where(Document.case_id == case.id)
            .order_by(col(Document.created_at).desc())
            .limit(50)
        ).all()
    )
    files_tree = file_bridge.list_case_files(case.folder_rel_path)
    folder_counts = {sub: len(entries) for sub, entries in files_tree.items()}

    data: dict[str, Any] = {
        "case": {
            "id": case.id,
            "case_title": case.case_title,
            "case_number": case.case_number,
            "case_category": case.case_category.value,
            "procedure_subtype": case.procedure_subtype,
            "current_stage": case.current_stage,
            "stage_days_elapsed": elapsed,
            "stale_warning": is_stale,
            "visibility": case.visibility.value,
            "owner_id": case.owner_id,
            "client_name": case.client_name,
            "client_id_last4": case.client_id_last4,
            "case_side": case.case_side,
            "opponent_name": case.opponent_name,
            "handling_agency": case.handling_agency,
            "judge_or_officer_name": case.judge_or_officer_name,
            "judge_or_officer_phone": case.judge_or_officer_phone,
            "is_foreign_related": case.is_foreign_related,
            "custody_status": case.custody_status,
            "custody_place": case.custody_place,
            "crime_type": case.crime_type,
            "charge_name": case.charge_name,
            "trial_mode": case.trial_mode,
            "is_archived": case.is_archived,
        },
        "members": [
            {
                "user_id": m.user_id,
                "full_name": m.full_name,
                "role_in_case": m.role_in_case.value,
            }
            for m in members
        ],
        "events": [
            {
                "id": ev.id,
                "event_type": ev.event_type,
                "event_date": ev.event_date.isoformat(),
                "service_method": ev.service_method,
                "authority_specified_days": ev.authority_specified_days,
                "notes": ev.notes,
            }
            for ev in events
        ],
        "deadlines": [
            {
                "id": dl.id,
                "title": dl.title,
                "due_date": dl.due_date.isoformat(),
                "raw_due_date": dl.raw_due_date.isoformat(),
                "base_date": dl.base_date.isoformat(),
                "holiday_roll_mode": dl.holiday_roll_mode.value,
                "roll_reason": dl.roll_reason,
                "legal_basis": dl.legal_basis,
                "risk_level": dl.risk_level.value,
                "risk_label": RISK_LEVEL_LABELS.get(dl.risk_level, "常规"),
                "is_manual_override": dl.is_manual_override,
                "is_completed": dl.is_completed,
            }
            for dl in deadlines
        ],
        "schedules": [
            {
                "id": s.id,
                "title": s.title,
                "category": s.category,
                "category_label": get_schedule_category_label(s.category),
                "start_time": _to_shanghai(s.start_time).isoformat(),
                "end_time": _to_shanghai(s.end_time).isoformat(),
                "location": s.location,
                "risk_level": s.risk_level.value,
                "is_completed": s.is_completed,
            }
            for s in schedules
        ],
        "documents": [
            {
                "doc_id": d.id,
                "file_name": d.file_name,
                "folder_category": d.folder_category,
                "doc_subtype": d.doc_subtype,
                "created_at": _to_shanghai(d.created_at).isoformat(),
            }
            for d in documents
        ],
        "folder_file_counts": folder_counts,
    }
    return ToolExecutionResult(
        ok=True,
        data=data,
        display_summary=f"已读取案件《{case.case_title}》详情",
    )


# ---------------------------------------------------------------------------
# Tool 3: query_calendar_and_deadlines
# ---------------------------------------------------------------------------
async def _tool_query_calendar_and_deadlines(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    today = datetime.now(SHANGHAI_TZ).date()
    start_date = _parse_iso_date(args.get("start_date"), default=today)
    end_date = _parse_iso_date(args.get("end_date"), default=(start_date or today) + timedelta(days=14))
    scope = str(args.get("scope") or "my").strip().lower()
    if scope not in ("my", "team"):
        scope = "my"
    include_completed = bool(args.get("include_completed", False))
    include_overdue = bool(args.get("include_overdue_deadlines", True))

    deadlines, schedules, case_map, members_by_case, users_by_id = _load_calendar_data(
        user=ctx.current_user,
        session=ctx.db,
        scope=scope,
        start=start_date,
        end=end_date,
        include_completed=include_completed,
    )

    overdue_deadlines: list[Deadline] = []
    if include_overdue and start_date is not None:
        all_before, _, _, _, _ = _load_calendar_data(
            user=ctx.current_user,
            session=ctx.db,
            scope=scope,
            start=None,
            end=min(today - timedelta(days=1), start_date - timedelta(days=1))
            if start_date > today
            else today - timedelta(days=1),
            include_completed=False,
        )
        seen_dl_ids = {d.id for d in deadlines if d.id is not None}
        overdue_deadlines = [d for d in all_before if d.id not in seen_dl_ids]

    case_participants = _case_lawyer_participants(case_map, members_by_case)
    overlap_conflicts = _detect_schedule_conflicts(schedules, case_participants, users_by_id)
    nearby_warnings = find_nearby_pairs_in_schedules(schedules)

    def _fmt_dl(dl: Deadline) -> dict[str, Any]:
        c = case_map.get(dl.case_id)
        days_left = (dl.due_date - today).days
        return {
            "id": dl.id,
            "case_id": dl.case_id,
            "case_title": c.case_title if c else None,
            "case_number": c.case_number if c else None,
            "title": dl.title,
            "due_date": dl.due_date.isoformat(),
            "raw_due_date": dl.raw_due_date.isoformat(),
            "days_remaining": days_left,
            "is_overdue": (not dl.is_completed) and days_left < 0,
            "roll_reason": dl.roll_reason,
            "risk_level": dl.risk_level.value,
            "is_manual_override": dl.is_manual_override,
            "is_completed": dl.is_completed,
        }

    def _fmt_sched(s: ScheduleItem) -> dict[str, Any]:
        c = case_map.get(s.case_id) if s.case_id else None
        owner = users_by_id.get(s.owner_id)
        return {
            "id": s.id,
            "case_id": s.case_id,
            "case_title": c.case_title if c else None,
            "title": s.title,
            "category": s.category,
            "category_label": get_schedule_category_label(s.category),
            "start_time": _to_shanghai(s.start_time).isoformat(),
            "end_time": _to_shanghai(s.end_time).isoformat(),
            "location": s.location,
            "owner_name": owner.full_name if owner else None,
            "risk_level": s.risk_level.value,
            "is_completed": s.is_completed,
        }

    data = {
        "today": today.isoformat(),
        "range": {
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "scope": scope,
        },
        "schedules": [_fmt_sched(s) for s in schedules],
        "deadlines": [_fmt_dl(d) for d in deadlines],
        "overdue_deadlines": [_fmt_dl(d) for d in overdue_deadlines],
        "overlap_conflicts": [c.model_dump() for c in overlap_conflicts],
        "same_day_nearby_warnings": nearby_warnings,
    }
    return ToolExecutionResult(
        ok=True,
        data=data,
        display_summary=(
            f"已查询 {len(schedules)} 条日程与 {len(deadlines) + len(overdue_deadlines)} 条期限"
        ),
    )


# ---------------------------------------------------------------------------
# Tool 4: list_inbox_triage
# ---------------------------------------------------------------------------
async def _tool_list_inbox_triage(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    raw_status = str(args.get("status") or "pending_and_manual").strip().lower()
    item_type = str(args.get("item_type") or "").strip() or None
    limit = max(1, min(int(args.get("limit") or 20), 50))

    stmt = select(InboxTriageItem).order_by(col(InboxTriageItem.created_at).desc())
    if raw_status == "pending_and_manual":
        stmt = stmt.where(
            col(InboxTriageItem.status).in_(
                [TriageStatus.PENDING, TriageStatus.MANUAL_FETCH_REQUIRED]
            )
        )
    elif raw_status != "all":
        try:
            stmt = stmt.where(InboxTriageItem.status == TriageStatus(raw_status))
        except ValueError as exc:
            raise ValueError(f"不支持的收件箱状态：{raw_status}") from exc

    if item_type:
        stmt = stmt.where(InboxTriageItem.item_type == item_type)

    all_rows = list(ctx.db.exec(stmt.limit(300)).all())
    visible = filter_visible_triage_items(ctx.db, ctx.current_user, all_rows)
    total = len(visible)
    sliced = visible[:limit]

    case_ids = {it.matched_case_id for it in sliced if it.matched_case_id is not None}
    cases_map = (
        {
            c.id: c
            for c in ctx.db.exec(select(Case).where(col(Case.id).in_(case_ids))).all()
            if c.id is not None
        }
        if case_ids
        else {}
    )

    items: list[dict[str, Any]] = []
    for it in sliced:
        payload = it.extracted_payload or {}
        c = cases_map.get(it.matched_case_id) if it.matched_case_id else None
        items.append(
            {
                "triage_id": it.id,
                "status": it.status.value,
                "item_type": it.item_type,
                "matched_case_id": it.matched_case_id,
                "matched_case_title": c.case_title if c else None,
                "matched_case_number": c.case_number if c else payload.get("case_number"),
                "doc_title_hint": payload.get("doc_title_hint"),
                "agency": payload.get("agency"),
                "event_type_guess": payload.get("event_type_guess"),
                "event_date": payload.get("event_date"),
                "hearing_time": payload.get("hearing_time"),
                "hearing_location": payload.get("hearing_location"),
                "authority_specified_days": payload.get("authority_specified_days"),
                "downloaded_file_names": [
                    str(p).rsplit("/", 1)[-1] for p in (it.downloaded_files or [])
                ],
                "error_or_manual_reason": it.error_or_manual_reason,
                "created_at": _to_shanghai(it.created_at).isoformat(),
            }
        )

    return ToolExecutionResult(
        ok=True,
        data={"total": total, "returned": len(items), "items": items},
        display_summary=f"已查询 {len(items)} 条收件箱记录",
    )


# ---------------------------------------------------------------------------
# Tool 5: read_document_pages
# ---------------------------------------------------------------------------
async def _tool_read_document_pages(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    doc_id = args.get("doc_id")
    attachment_id = str(args.get("attachment_id") or "").strip() or None
    start_page = max(1, int(args.get("start_page") or 1))
    max_pages = max(1, min(int(args.get("max_pages") or DEFAULT_PAGES_PER_READ), MAX_PAGES_PER_READ))

    if doc_id is None and not attachment_id:
        raise ValueError("请提供已归档文书编号 (doc_id) 或会话临时附件编号 (attachment_id)")

    if doc_id is not None:
        doc = ctx.db.get(Document, int(doc_id))
        if doc is None:
            raise ValueError("未找到对应的已归档文书")
        if doc.case_id is not None:
            check_case_access(ctx.db.get(Case, doc.case_id), ctx.current_user, ctx.db)
        else:
            if (
                doc.uploaded_by != ctx.current_user.id
                and ctx.current_user.system_role not in (SystemRole.ADMIN, SystemRole.ASSISTANT)
            ):
                raise ValueError("无权读取该未归属文档")
        try:
            resolved = file_bridge.resolve_safe_path(doc.rel_file_path, must_exist=True)
        except (file_bridge.PathSecurityError, FileNotFoundError) as exc:
            raise ValueError("归档文件不存在或路径不可访问") from exc
        result = await extract_file_pages(
            resolved, start_page=start_page, max_pages=max_pages
        )
        return ToolExecutionResult(
            ok=True,
            data={"source_type": "case_document", "doc_id": doc.id, **result.model_dump()},
            display_summary=f"已读取《{result.file_name}》第 {result.start_page}-{result.end_page} 页",
        )

    assert attachment_id is not None
    assert ctx.current_user.id is not None
    try:
        rec = get_session_attachment(
            user_id=ctx.current_user.id,
            session_id=ctx.agent_session_id,
            attachment_id=attachment_id,
        )
    except AttachmentError as exc:
        raise ValueError(str(exc)) from exc
    resolved = file_bridge.resolve_safe_path(rec.rel_path, must_exist=True)
    result = await extract_file_pages(
        resolved, start_page=start_page, max_pages=max_pages
    )
    return ToolExecutionResult(
        ok=True,
        data={
            "source_type": "session_attachment",
            "attachment_id": rec.attachment_id,
            **result.model_dump(),
        },
        display_summary=f"已读取附件《{result.file_name}》第 {result.start_page}-{result.end_page} 页",
    )


# ---------------------------------------------------------------------------
# Tool 6: get_my_settings
# ---------------------------------------------------------------------------
async def _tool_get_my_settings(
    ctx: ToolContext, args: dict[str, Any]
) -> ToolExecutionResult:
    user = ctx.db.get(User, ctx.current_user.id) or ctx.current_user
    settings = get_settings()
    targets = get_user_notify_targets(user)
    prefs = parse_user_notify_preferences(user)

    # Strictly redact all secrets / webhook URLs / tokens; expose booleans only
    configured_channels = {ch: bool(targets.get(ch)) for ch in ALLOWED_NOTIFY_CHANNELS}
    reminder_rules = (
        list(user.default_reminder_rules)
        if user.default_reminder_rules
        else rules_from_legacy_user_prefs(
            list(user.default_deadline_offsets_days or []),
            user.deadline_notify_time or "09:00",
            list(user.default_schedule_offsets_minutes or []),
        )
    )

    data: dict[str, Any] = {
        "user": {
            "id": user.id,
            "full_name": user.full_name,
            "system_role": user.system_role.value,
            "phone_os": user.phone_os,
            "phone_last4": user.phone_last4,
            "has_id_card_last4": bool(user.id_card_last4),
            "court_auto_fetch_mode": user.court_auto_fetch_mode or settings.court_auto_fetch_mode,
            "notify_channel": user.notify_channel,
            "configured_channels": configured_channels,
            "deadline_notify_time": user.deadline_notify_time or "09:00",
            "default_deadline_offsets_days": list(user.default_deadline_offsets_days or []),
            "default_schedule_offsets_minutes": list(user.default_schedule_offsets_minutes or []),
            "default_reminder_rules": reminder_rules,
            "daily_digest_enabled": prefs.daily_digest_enabled,
            "daily_digest_time": prefs.daily_digest_time,
            "notify_events": prefs.events.model_dump(),
        },
        "is_admin": user.system_role == SystemRole.ADMIN,
    }

    if user.system_role == SystemRole.ADMIN:
        seed_auto_triage_policies(ctx.db)
        policies = ctx.db.exec(
            select(AutoTriagePolicy).order_by(
                col(AutoTriagePolicy.sort_order), col(AutoTriagePolicy.id)
            )
        ).all()
        data["team_auto_triage_policies"] = [
            {
                "policy_key": p.policy_key,
                "label": p.label,
                "mode": p.mode,
            }
            for p in policies
        ]

    return ToolExecutionResult(
        ok=True,
        data=data,
        display_summary="已读取个人设置与推送状态",
    )


def register_read_tools(registry: ToolRegistry) -> None:
    registry.register(
        RegisteredTool(
            name="search_cases",
            tier="read",
            display_title="检索案件",
            description="按关键词、案号、委托人、对方当事人、案件类别、当前阶段或归档状态检索当前用户有权查看的案件列表。",
            parameters={
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "综合关键词（匹配案件名、案号、委托人、对方、办案机关、法官或罪名）"},
                    "case_number": {"type": "string", "description": "案号片段"},
                    "client_name": {"type": "string", "description": "委托人名称片段"},
                    "opponent_name": {"type": "string", "description": "对方当事人名称片段"},
                    "case_category": {
                        "type": "string",
                        "enum": [c.value for c in CaseCategory],
                        "description": "案件类别",
                    },
                    "current_stage": {"type": "string", "description": "当前办案阶段关键词"},
                    "is_archived": {"type": "boolean", "description": "是否已归档（不传则同时查在办与已归档）"},
                    "limit": {"type": "integer", "description": "返回数量上限（1-50，默认 20）"},
                },
            },
            handler=_tool_search_cases,
        )
    )

    registry.register(
        RegisteredTool(
            name="get_case_detail",
            tier="read",
            display_title="读取案件详情",
            description="查询单个案件的完整信息，包括当事人、承办法官与电话、办案成员、程序事件、法定期限、日程安排及已归档文书列表。",
            parameters={
                "type": "object",
                "properties": {
                    "case_id": {"type": "integer", "description": "案件 ID"},
                },
                "required": ["case_id"],
            },
            handler=_tool_get_case_detail,
        )
    )

    registry.register(
        RegisteredTool(
            name="query_calendar_and_deadlines",
            tier="read",
            display_title="查询日程与期限",
            description="查询指定日期范围内的日程、临界与逾期期限，并自动检测时间重叠与同日 ±2 小时内撞期提示。",
            parameters={
                "type": "object",
                "properties": {
                    "start_date": {"type": "string", "description": "开始日期 YYYY-MM-DD（默认今天）"},
                    "end_date": {"type": "string", "description": "结束日期 YYYY-MM-DD（默认开始日期后 14 天）"},
                    "scope": {
                        "type": "string",
                        "enum": ["my", "team"],
                        "description": "查询范围：my（与我相关）或 team（团队可见）",
                    },
                    "include_completed": {"type": "boolean", "description": "是否包含已办结项（默认 false）"},
                    "include_overdue_deadlines": {"type": "boolean", "description": "是否附带已逾期的未办结期限（默认 true）"},
                },
            },
            handler=_tool_query_calendar_and_deadlines,
        )
    )

    registry.register(
        RegisteredTool(
            name="list_inbox_triage",
            tier="read",
            display_title="查询收件箱",
            description="查询当前用户可见的收件箱条目（待确认、待手动取件或近期已归档的短信/文书/发票）。",
            parameters={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["pending_and_manual", "pending", "manual", "confirmed", "ignored", "all"],
                        "description": "条目状态筛选（默认 pending_and_manual）",
                    },
                    "item_type": {
                        "type": "string",
                        "enum": ["judicial_stage_and_doc", "invoice_archive"],
                        "description": "条目类型筛选",
                    },
                    "limit": {"type": "integer", "description": "返回上限（1-50，默认 20）"},
                },
            },
            handler=_tool_list_inbox_triage,
        )
    )

    registry.register(
        RegisteredTool(
            name="read_document_pages",
            tier="read",
            display_title="读取文书正文",
            description="分页读取案件已归档文书（按 doc_id）或本次对话上传的临时 PDF/图片附件（按 attachment_id）正文，扫描件自动本地 OCR 转录。",
            parameters={
                "type": "object",
                "properties": {
                    "doc_id": {"type": "integer", "description": "案件已归档文书 ID"},
                    "attachment_id": {"type": "string", "description": "本次对话上传的临时附件 ID"},
                    "start_page": {"type": "integer", "description": "起始页码（从 1 开始，默认 1）"},
                    "max_pages": {"type": "integer", "description": "单次读取页数（1-10，默认 5）"},
                },
            },
            handler=_tool_read_document_pages,
        )
    )

    registry.register(
        RegisteredTool(
            name="get_my_settings",
            tier="read",
            display_title="读取个人设置",
            description="读取当前登录用户的个人提醒偏好、晨报设置、法院抓取策略、推送渠道开启状态（不含任何密钥明文），管理员同时返回团队自动分拣策略。",
            parameters={"type": "object", "properties": {}},
            handler=_tool_get_my_settings,
        )
    )
