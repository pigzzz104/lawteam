"""Deterministic ±2h schedule conflict detection service.

Single source of truth shared by Calendar API and Agent tools.
Strictly enforces calendar visibility rules so other users' PRIVATE case
schedules and personal schedules are never leaked (not even to ADMIN).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlmodel import Session, col, select

from app.core.security import get_accessible_case_ids_filter
from app.models.entities import Case, NotifyTargetType, ScheduleItem, User

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_CONFLICT_WINDOW_HOURS: float = 2.0


class ScheduleConflictItem(BaseModel):
    """Compact user-friendly representation of a deterministic schedule conflict."""

    schedule_id: int
    title: str
    start_time: str
    end_time: str
    case_id: Optional[int] = None
    case_title: Optional[str] = None
    location: Optional[str] = None
    overlap_type: Literal["overlap", "nearby"]
    gap_minutes: int
    summary: str


def _normalize_input_utc(dt: datetime) -> datetime:
    """Normalize user/API input datetime to UTC (naive inputs default to Asia/Shanghai)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=SHANGHAI_TZ).astimezone(timezone.utc)
    return dt.astimezone(timezone.utc)


def _db_to_utc(dt: datetime) -> datetime:
    """Interpret naive DB datetimes as UTC per project convention."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_shanghai(dt: datetime) -> datetime:
    return _db_to_utc(dt).astimezone(SHANGHAI_TZ)


def _is_schedule_visible(
    sched: ScheduleItem,
    current_user: User,
    accessible_case_ids: set[int],
) -> bool:
    """Strict calendar visibility check matching calendar.py & PRIVATE case isolation."""
    if sched.case_id is not None:
        return sched.case_id in accessible_case_ids
    # Personal schedule (not bound to a case): only owner or explicit custom recipients
    if sched.owner_id == current_user.id:
        return True
    if (
        sched.notify_target_type == NotifyTargetType.CUSTOM_USERS
        and current_user.id is not None
        and current_user.id in (sched.custom_notify_user_ids or [])
    ):
        return True
    return False


def _evaluate_pair(
    a_start: datetime,
    a_end: datetime,
    b_start: datetime,
    b_end: datetime,
    *,
    window: timedelta,
    same_day_only: bool = False,
) -> Optional[tuple[Literal["overlap", "nearby"], int]]:
    """Return (overlap_type, gap_minutes) if two intervals overlap or fall within ±window."""
    overlaps = a_start < b_end and a_end > b_start
    if overlaps:
        return "overlap", 0

    gap_before = (a_start - b_end).total_seconds()
    gap_after = (b_start - a_end).total_seconds()
    gap_seconds = gap_before if gap_before >= 0 else gap_after
    if gap_seconds < 0:
        gap_seconds = 0.0

    if gap_seconds > window.total_seconds():
        return None

    if same_day_only:
        a_day = a_start.astimezone(SHANGHAI_TZ).date()
        b_start_day = b_start.astimezone(SHANGHAI_TZ).date()
        b_end_day = b_end.astimezone(SHANGHAI_TZ).date()
        if b_start_day != a_day and b_end_day != a_day:
            return None

    return "nearby", int(gap_seconds // 60)


def _build_conflict_dict(
    other: ScheduleItem,
    *,
    overlap_type: Literal["overlap", "nearby"],
    gap_minutes: int,
    case_title: Optional[str],
) -> dict[str, Any]:
    assert other.id is not None
    start_sh = _to_shanghai(other.start_time)
    end_sh = _to_shanghai(other.end_time)
    if overlap_type == "overlap":
        summary = f"与《{other.title}》时间重叠"
    elif gap_minutes == 0:
        summary = f"与《{other.title}》紧密衔接（间隔不足 1 分钟）"
    else:
        summary = f"与《{other.title}》仅间隔 {gap_minutes} 分钟"

    return {
        "schedule_id": other.id,
        "title": other.title,
        "start_time": start_sh.isoformat(),
        "end_time": end_sh.isoformat(),
        "case_id": other.case_id,
        "case_title": case_title,
        "location": other.location,
        "overlap_type": overlap_type,
        "gap_minutes": gap_minutes,
        "summary": summary,
    }


def find_schedule_conflicts(
    session: Session,
    current_user: User,
    start_time: datetime,
    end_time: datetime,
    *,
    exclude_schedule_id: Optional[int] = None,
    window_hours: float = DEFAULT_CONFLICT_WINDOW_HOURS,
    same_day_only: bool = False,
) -> list[dict[str, Any]]:
    """Find incomplete visible schedules overlapping or within ±window_hours of [start_time, end_time]."""
    start_utc = _normalize_input_utc(start_time)
    end_utc = _normalize_input_utc(end_time)
    if end_utc < start_utc:
        start_utc, end_utc = end_utc, start_utc

    window = timedelta(hours=max(0.0, float(window_hours)))
    # Pad SQL query by 1 day on each side so naive/UTC DB comparisons never miss boundary rows
    sql_pad = window + timedelta(days=1)
    stmt = (
        select(ScheduleItem)
        .where(ScheduleItem.is_completed == False)  # noqa: E712
        .where(ScheduleItem.end_time >= start_utc - sql_pad)
        .where(ScheduleItem.start_time <= end_utc + sql_pad)
        .order_by(col(ScheduleItem.start_time), col(ScheduleItem.id))
    )
    candidates = list(session.exec(stmt).all())
    if not candidates:
        return []

    accessible_case_ids = set(get_accessible_case_ids_filter(current_user, session))
    matched: list[tuple[ScheduleItem, Literal["overlap", "nearby"], int]] = []
    case_ids_needed: set[int] = set()

    for sched in candidates:
        if sched.id is None or sched.id == exclude_schedule_id or sched.is_completed:
            continue
        if not _is_schedule_visible(sched, current_user, accessible_case_ids):
            continue
        s_start = _db_to_utc(sched.start_time)
        s_end = _db_to_utc(sched.end_time)
        res = _evaluate_pair(
            start_utc,
            end_utc,
            s_start,
            s_end,
            window=window,
            same_day_only=same_day_only,
        )
        if res is not None:
            overlap_type, gap_minutes = res
            matched.append((sched, overlap_type, gap_minutes))
            if sched.case_id is not None:
                case_ids_needed.add(sched.case_id)

    case_title_map: dict[int, str] = {}
    if case_ids_needed:
        for c in session.exec(select(Case).where(col(Case.id).in_(case_ids_needed))).all():
            if c.id is not None:
                case_title_map[c.id] = c.case_title

    matched.sort(
        key=lambda item: (
            0 if item[1] == "overlap" else 1,
            item[2],
            _db_to_utc(item[0].start_time),
            item[0].id or 0,
        )
    )
    return [
        _build_conflict_dict(
            sched,
            overlap_type=overlap_type,
            gap_minutes=gap_minutes,
            case_title=case_title_map.get(sched.case_id) if sched.case_id else None,
        )
        for sched, overlap_type, gap_minutes in matched
    ]


def build_schedule_conflict_map(
    schedules: list[ScheduleItem],
    window_hours: float = DEFAULT_CONFLICT_WINDOW_HOURS,
    *,
    case_title_map: Optional[dict[int, str]] = None,
    same_day_only: bool = False,
) -> dict[int, list[dict[str, Any]]]:
    """Compute a deterministic ±window_hours conflict map for an already visibility-filtered list.

    Only incomplete schedules participate. Returns ``{schedule_id: [conflict_dict, ...]}``.
    """
    active = [s for s in schedules if not s.is_completed and s.id is not None]
    if len(active) < 2:
        return {}

    window = timedelta(hours=max(0.0, float(window_hours)))
    titles = case_title_map or {}
    sorted_items = sorted(
        [(s, _db_to_utc(s.start_time), _db_to_utc(s.end_time)) for s in active],
        key=lambda x: (x[1], x[0].id or 0),
    )

    conflict_map: dict[int, list[dict[str, Any]]] = {}
    for i, (a, a_start, a_end) in enumerate(sorted_items):
        assert a.id is not None
        for b, b_start, b_end in sorted_items[i + 1 :]:
            assert b.id is not None
            if b_start > a_end + window:
                break
            res = _evaluate_pair(
                a_start,
                a_end,
                b_start,
                b_end,
                window=window,
                same_day_only=same_day_only,
            )
            if res is None:
                continue
            overlap_type, gap_minutes = res
            conflict_map.setdefault(a.id, []).append(
                _build_conflict_dict(
                    b,
                    overlap_type=overlap_type,
                    gap_minutes=gap_minutes,
                    case_title=titles.get(b.case_id) if b.case_id else None,
                )
            )
            conflict_map.setdefault(b.id, []).append(
                _build_conflict_dict(
                    a,
                    overlap_type=overlap_type,
                    gap_minutes=gap_minutes,
                    case_title=titles.get(a.case_id) if a.case_id else None,
                )
            )

    for sid, items in conflict_map.items():
        items.sort(
            key=lambda x: (
                0 if x["overlap_type"] == "overlap" else 1,
                int(x["gap_minutes"]),
                str(x["start_time"]),
                int(x["schedule_id"]),
            )
        )
        conflict_map[sid] = items

    return conflict_map
