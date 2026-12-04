"""Unified reminder rule normalization, formatting, and legacy-field synchronization."""

from __future__ import annotations

import re
from typing import Any, Literal, Optional

from pydantic import BaseModel

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

ReminderUnit = Literal["minute", "hour", "day", "week"]


class ReminderRuleItem(BaseModel):
    unit: ReminderUnit
    value: int
    at_time: Optional[str] = None


def parse_notify_hhmm(raw: Optional[str], *, default: tuple[int, int] = (9, 0)) -> tuple[int, int]:
    """Parse HH:MM into (hour, minute), falling back to default."""
    text = (raw or "").strip()
    if _HHMM_RE.fullmatch(text):
        return int(text[:2]), int(text[3:])
    return default


def validate_hhmm(raw: str) -> str:
    """Validate and return a canonical HH:MM string or raise ValueError."""
    text = raw.strip()
    if not _HHMM_RE.fullmatch(text):
        raise ValueError("Reminder time must be in HH:MM 24-hour format")
    return text


def rule_total_days(rule: dict[str, Any]) -> Optional[int]:
    unit = str(rule.get("unit") or "").lower()
    val = int(rule.get("value") or 0)
    if unit == "day":
        return val
    if unit == "week":
        return val * 7
    return None


def rule_total_minutes(rule: dict[str, Any]) -> Optional[int]:
    unit = str(rule.get("unit") or "").lower()
    val = int(rule.get("value") or 0)
    if unit == "minute":
        return val
    if unit == "hour":
        return val * 60
    return None


def normalize_reminder_rules(
    raw_rules: list[Any],
    *,
    allow_sub_day: bool = True,
    default_at_time: str = "09:00",
) -> list[dict[str, Any]]:
    """Validate, deduplicate, and sort unified reminder rules."""
    fallback_hhmm = default_at_time if _HHMM_RE.fullmatch(default_at_time) else "09:00"
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, int, Optional[str]]] = set()

    for raw in raw_rules:
        if isinstance(raw, BaseModel):
            item = raw.model_dump()
        elif isinstance(raw, dict):
            item = raw
        else:
            continue

        unit = str(item.get("unit") or "").strip().lower()
        if unit not in ("minute", "hour", "day", "week"):
            raise ValueError(f"Unsupported reminder rule unit: {unit!r}")
        if not allow_sub_day and unit in ("minute", "hour"):
            continue

        try:
            val = int(item.get("value", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError("Reminder rule value must be an integer") from exc
        if val < 0:
            raise ValueError("Reminder rule value must be >= 0")

        if unit in ("day", "week"):
            total_days = val * 7 if unit == "week" else val
            if total_days > 365:
                raise ValueError("Day/week reminder offset cannot exceed 365 days")
            raw_at = item.get("at_time")
            at_time = validate_hhmm(str(raw_at)) if raw_at else fallback_hhmm
            dedup_key = ("day", total_days, at_time)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            normalized.append({"unit": unit, "value": val, "at_time": at_time})
        else:
            total_mins = val * 60 if unit == "hour" else val
            if total_mins > 43200:
                raise ValueError("Minute/hour reminder offset cannot exceed 30 days")
            dedup_key = ("minute", total_mins, None)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            normalized.append({"unit": unit, "value": val, "at_time": None})

    def _sort_key(r: dict[str, Any]) -> tuple[int, int, str]:
        d = rule_total_days(r)
        if d is not None:
            return (0, -d, str(r.get("at_time") or "09:00"))
        m = rule_total_minutes(r) or 0
        return (1, -m, "")

    normalized.sort(key=_sort_key)
    return normalized


def rules_from_legacy_user_prefs(
    deadline_days: list[int],
    deadline_time: str,
    schedule_minutes: list[int],
) -> list[dict[str, Any]]:
    """Build unified reminder rules from legacy user offset columns."""
    at_time = deadline_time if _HHMM_RE.fullmatch(deadline_time or "") else "09:00"
    raw: list[dict[str, Any]] = []
    for d in sorted({int(x) for x in (deadline_days or []) if 0 <= int(x) <= 365}, reverse=True):
        raw.append({"unit": "day", "value": d, "at_time": at_time})
    for m in sorted({int(x) for x in (schedule_minutes or []) if 0 <= int(x) <= 43200}, reverse=True):
        if m > 0 and m % 60 == 0:
            raw.append({"unit": "hour", "value": m // 60, "at_time": None})
        else:
            raw.append({"unit": "minute", "value": m, "at_time": None})
    return normalize_reminder_rules(raw, allow_sub_day=True, default_at_time=at_time)


def rules_from_legacy_deadline_offsets(
    days: list[int],
    *,
    at_time: str = "09:00",
) -> list[dict[str, Any]]:
    raw = [
        {"unit": "day", "value": int(d), "at_time": at_time}
        for d in sorted({int(x) for x in (days or []) if 0 <= int(x) <= 365}, reverse=True)
    ]
    return normalize_reminder_rules(raw, allow_sub_day=False, default_at_time=at_time)


def rules_from_legacy_schedule_offsets(
    minutes: list[int],
    *,
    at_time: Optional[str] = None,
) -> list[dict[str, Any]]:
    raw: list[dict[str, Any]] = []
    for m in sorted({int(x) for x in (minutes or []) if 0 <= int(x) <= 43200}, reverse=True):
        if at_time and m > 0 and m % 1440 == 0:
            raw.append({"unit": "day", "value": m // 1440, "at_time": at_time})
        elif m > 0 and m % 60 == 0:
            raw.append({"unit": "hour", "value": m // 60, "at_time": None})
        else:
            raw.append({"unit": "minute", "value": m, "at_time": None})
    return normalize_reminder_rules(raw, allow_sub_day=True, default_at_time=at_time or "09:00")


def split_rules_to_legacy_offsets(
    rules: list[dict[str, Any]],
) -> tuple[list[int], Optional[str], list[int]]:
    """Derive (deadline_days, first_at_time, schedule_minutes) for backwards compatibility."""
    days: set[int] = set()
    mins: set[int] = set()
    first_at_time: Optional[str] = None
    for r in rules:
        d = rule_total_days(r)
        if d is not None:
            days.add(d)
            if first_at_time is None and r.get("at_time"):
                first_at_time = str(r["at_time"])
            if d > 0 and d * 1440 <= 43200:
                mins.add(d * 1440)
        else:
            m = rule_total_minutes(r)
            if m is not None:
                mins.add(m)
    return sorted(days, reverse=True), first_at_time, sorted(mins, reverse=True)


def format_day_rule_label(total_days: int, at_time: str) -> str:
    if total_days <= 0:
        return f"当天 {at_time}"
    if total_days % 7 == 0:
        return f"提前 {total_days // 7} 周 {at_time}"
    return f"提前 {total_days} 天 {at_time}"


def format_schedule_offset_label(offset_min: int) -> str:
    """Format schedule reminder offset in minutes accurately with days/hours/minutes."""
    if offset_min <= 0:
        return "开始时准点提醒"
    days, rem = divmod(offset_min, 1440)
    hours, mins = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days} 天")
    if hours:
        parts.append(f"{hours} 小时")
    if mins:
        parts.append(f"{mins} 分钟")
    return "提前 " + " ".join(parts)
