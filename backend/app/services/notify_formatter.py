"""Per-user notification event toggles, daily digest preferences, and message format rendering."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from app.models.entities import User
from app.services.reminder_rules import validate_hhmm

NotifyEventType = Literal[
    "deadline_reminder",
    "deadline_overdue",
    "schedule_reminder",
    "personal_alert",
    "triage_manual_fetch",
    "triage_pending_confirm",
    "triage_auto_archived",
    "daily_digest",
]

NotifyFormatStyle = Literal["standard", "compact", "custom"]

DEFAULT_CUSTOM_TITLE_TEMPLATE = "【类型】 - 【标题】"
DEFAULT_CUSTOM_BODY_TEMPLATE = (
    "案件：【案件】【案号】\n"
    "时间：【时间】\n"
    "说明：【说明】"
)


class NotifyEventToggles(BaseModel):
    deadline_reminder: bool = True
    deadline_overdue: bool = True
    schedule_reminder: bool = True
    personal_alert: bool = True
    triage_manual_fetch: bool = True
    triage_pending_confirm: bool = True
    triage_auto_archived: bool = False


class NotifyMessageFormat(BaseModel):
    style: NotifyFormatStyle = "standard"
    title_prefix: str = "LawTeam"
    include_case_info: bool = True
    include_detail_link: bool = True
    custom_title_template: Optional[str] = None
    custom_body_template: Optional[str] = None


class NotifyPreferences(BaseModel):
    events: NotifyEventToggles = Field(default_factory=NotifyEventToggles)
    daily_digest_enabled: bool = False
    daily_digest_time: str = "08:30"
    message_format: NotifyMessageFormat = Field(default_factory=NotifyMessageFormat)


def normalize_notify_preferences(raw: Any) -> NotifyPreferences:
    """Parse and validate user notify_preferences JSON into a canonical NotifyPreferences model."""
    if isinstance(raw, NotifyPreferences):
        data = raw.model_dump()
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        data = {}

    prefs = NotifyPreferences.model_validate(data)
    prefs.daily_digest_time = validate_hhmm(prefs.daily_digest_time or "08:30")

    prefix = (prefs.message_format.title_prefix or "").strip()[:24]
    prefs.message_format.title_prefix = prefix

    if prefs.message_format.custom_title_template is not None:
        cleaned_title = prefs.message_format.custom_title_template.strip()[:120]
        prefs.message_format.custom_title_template = cleaned_title or None
    if prefs.message_format.custom_body_template is not None:
        cleaned_body = prefs.message_format.custom_body_template.strip()[:600]
        prefs.message_format.custom_body_template = cleaned_body or None

    return prefs


def parse_user_notify_preferences(user: User) -> NotifyPreferences:
    """Safely load a user's NotifyPreferences with defaults on malformed legacy JSON."""
    try:
        return normalize_notify_preferences(getattr(user, "notify_preferences", None))
    except Exception:  # noqa: BLE001
        return NotifyPreferences()


def should_notify_user_for_event(user: User, event_type: NotifyEventType) -> bool:
    """Return whether the user enabled notifications for the given event_type."""
    prefs = parse_user_notify_preferences(user)
    if event_type == "daily_digest":
        return prefs.daily_digest_enabled
    return bool(getattr(prefs.events, event_type, True))


@dataclass
class NotificationContext:
    event_type: NotifyEventType
    type_label: str
    title: str
    case_title: str = ""
    case_number: str = ""
    time_text: str = ""
    risk_label: str = ""
    detail_text: str = ""
    detail_url: Optional[str] = None
    extra_lines: list[str] = field(default_factory=list)


def _format_prefixed_title(prefix: str, type_label: str, item_title: str) -> str:
    tag = f"{prefix} {type_label}".strip() if prefix else type_label
    return f"【{tag}】{item_title}"


def _clean_template_text(text: str) -> str:
    lines = [line.rstrip() for line in text.splitlines()]
    non_empty = [line for line in lines if line.strip()]
    return "\n".join(non_empty)


def render_notification_for_user(
    user: User,
    ctx: NotificationContext,
) -> tuple[str, str, Optional[str]]:
    """Render (title, markdown_body, effective_url) tailored to a single user's format settings."""
    prefs = parse_user_notify_preferences(user)
    fmt = prefs.message_format
    eff_url = ctx.detail_url if fmt.include_detail_link else None
    case_no_bracket = f"（{ctx.case_number}）" if ctx.case_number else ""
    case_display = f"{ctx.case_title}{case_no_bracket}" if ctx.case_title else ctx.case_number

    if fmt.style == "custom":
        title_tpl = fmt.custom_title_template or DEFAULT_CUSTOM_TITLE_TEMPLATE
        body_tpl = fmt.custom_body_template or DEFAULT_CUSTOM_BODY_TEMPLATE
        replacements = {
            "【类型】": f"{fmt.title_prefix} {ctx.type_label}".strip()
            if fmt.title_prefix
            else ctx.type_label,
            "【标题】": ctx.title,
            "【案件】": ctx.case_title or "无关联案件",
            "【案号】": case_no_bracket,
            "【时间】": ctx.time_text or "-",
            "【重要程度】": ctx.risk_label or "常规",
            "【说明】": ctx.detail_text or "-",
            "【链接】": eff_url or "",
        }
        rendered_title = title_tpl
        rendered_body = body_tpl
        for token, val in replacements.items():
            rendered_title = rendered_title.replace(token, val)
            rendered_body = rendered_body.replace(token, val)
        rendered_title = rendered_title.strip() or _format_prefixed_title(
            fmt.title_prefix, ctx.type_label, ctx.title
        )
        rendered_body = _clean_template_text(rendered_body)
        if ctx.extra_lines:
            extra_block = "\n".join(line for line in ctx.extra_lines if line.strip())
            if extra_block:
                rendered_body = f"{rendered_body}\n{extra_block}" if rendered_body else extra_block
        if not rendered_body:
            rendered_body = f"- **事项**：{ctx.title}"
        return rendered_title[:120], rendered_body, eff_url

    if fmt.style == "compact":
        title = _format_prefixed_title(fmt.title_prefix, ctx.type_label, ctx.title)
        parts: list[str] = []
        if ctx.risk_label:
            parts.append(f"[{ctx.risk_label}]")
        if fmt.include_case_info and case_display:
            parts.append(case_display)
        if ctx.time_text:
            parts.append(ctx.time_text)
        if ctx.detail_text:
            parts.append(ctx.detail_text)
        summary_line = "｜".join(parts) if parts else ctx.title
        lines = [summary_line]
        if ctx.extra_lines:
            lines.extend(line for line in ctx.extra_lines if line.strip())
        return title[:120], "\n".join(lines), eff_url

    # Default: standard detail style
    title = _format_prefixed_title(fmt.title_prefix, ctx.type_label, ctx.title)
    lines = []
    if fmt.include_case_info and case_display:
        lines.append(f"- **案件**：{case_display}")
    risk_suffix = f"（{ctx.risk_label}）" if ctx.risk_label else ""
    lines.append(f"- **事项**：{ctx.title}{risk_suffix}")
    if ctx.time_text:
        lines.append(f"- **时间**：{ctx.time_text}")
    if ctx.detail_text:
        lines.append(f"- **说明**：{ctx.detail_text}")
    if ctx.extra_lines:
        lines.extend(line for line in ctx.extra_lines if line.strip())
    return title[:120], "\n".join(lines), eff_url


def build_sample_notification_context(detail_url: Optional[str] = None) -> NotificationContext:
    """Sample context used by test-push so users can verify their custom message format live."""
    return NotificationContext(
        event_type="deadline_reminder",
        type_label="测试通知",
        title="一审判决上诉期届满",
        case_title="张某诉某科技公司买卖合同纠纷案",
        case_number="（2026）沪01民初1288号",
        time_text="2026-12-20（剩余 3 天）",
        risk_label="紧急",
        detail_text="民事诉讼法第171条（十五日上诉期）",
        detail_url=detail_url,
    )
