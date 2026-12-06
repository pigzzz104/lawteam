from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.config import Settings, get_settings
from app.core.security import create_triage_action_token
from app.models.entities import (
    Case,
    CaseMember,
    CaseMemberRole,
    CaseVisibility,
    Deadline,
    InboxTriageItem,
    NotifyTargetType,
    ReminderDelivery,
    RiskLevel,
    ScheduleItem,
    SystemRole,
    TriageStatus,
    User,
    utcnow,
)
from app.core.constants import RISK_LEVEL_LABELS, get_schedule_category_label
from app.services.notify_formatter import (
    NotificationContext,
    NotifyEventType,
    parse_user_notify_preferences,
    should_notify_user_for_event,
)
from app.services.reminder_rules import (
    format_day_rule_label,
    format_schedule_offset_label,
    parse_notify_hhmm,
    rule_total_days,
    rule_total_minutes,
)
from app.services.wecom_notifier import dispatch_notification_to_users

logger = logging.getLogger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_DEADLINE_NOTIFY_HOUR = 9
MAX_DELIVERY_RETRIES = 3


@dataclass
class ReminderSweepSummary:
    evaluated_at: datetime
    sent_count: int = 0
    skipped_completed_count: int = 0
    failed_count: int = 0
    already_processed_count: int = 0
    delivery_keys: list[str] = field(default_factory=list)


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=SHANGHAI_TZ).astimezone(timezone.utc)
    return dt.astimezone(timezone.utc)


def _db_to_utc(dt: datetime) -> datetime:
    """Interpret naive DB datetimes as UTC rather than Asia/Shanghai."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_iso_datetime_utc(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _to_utc(parsed)


def _load_active_users_map(session: Session) -> dict[int, User]:
    users = session.exec(select(User).where(User.is_active == True)).all()  # noqa: E712
    return {u.id: u for u in users if u.id is not None}


def _load_case_members_by_role(session: Session, case_id: int) -> dict[CaseMemberRole, list[int]]:
    grouped: dict[CaseMemberRole, list[int]] = {
        CaseMemberRole.LEAD: [],
        CaseMemberRole.CO_COUNSEL: [],
    }
    rows = session.exec(select(CaseMember).where(CaseMember.case_id == case_id)).all()
    for row in rows:
        grouped.setdefault(row.role_in_case, []).append(row.user_id)
    return grouped


def resolve_deadline_recipients(
    session: Session,
    case: Case,
    deadline: Deadline,
) -> list[int]:
    """Resolve recipient user IDs for a deadline."""
    if case.visibility == CaseVisibility.PRIVATE:
        return [case.owner_id]

    members_by_role = _load_case_members_by_role(session, deadline.case_id)
    lead_and_cocounsel = set(members_by_role[CaseMemberRole.LEAD]) | set(
        members_by_role[CaseMemberRole.CO_COUNSEL]
    )

    target_type = deadline.notify_target_type
    recipient_ids: set[int] = set()

    if target_type == NotifyTargetType.SELF:
        recipient_ids.add(deadline.notify_owner_id or deadline.override_by or case.owner_id)
    elif target_type == NotifyTargetType.CUSTOM_USERS:
        recipient_ids.update(deadline.custom_notify_user_ids or [])
        if not recipient_ids:
            recipient_ids.add(case.owner_id)
    elif target_type == NotifyTargetType.CASE_TEAM:
        recipient_ids.update(lead_and_cocounsel)
        if not recipient_ids:
            recipient_ids.add(case.owner_id)

    return sorted(recipient_ids)


def resolve_schedule_recipients(
    session: Session,
    case: Optional[Case],
    sched: ScheduleItem,
) -> list[int]:
    """Resolve recipient user IDs for a calendar ScheduleItem."""
    if case is not None and case.visibility == CaseVisibility.PRIVATE:
        return [case.owner_id]

    target_type = sched.notify_target_type
    recipient_ids: set[int] = set()

    if target_type == NotifyTargetType.SELF:
        recipient_ids.add(sched.owner_id)
    elif target_type == NotifyTargetType.CUSTOM_USERS:
        recipient_ids.update(sched.custom_notify_user_ids or [])
        if not recipient_ids:
            recipient_ids.add(sched.owner_id)
    else:
        recipient_ids.add(sched.owner_id)
        if sched.case_id is not None:
            members_by_role = _load_case_members_by_role(session, sched.case_id)
            recipient_ids.update(members_by_role[CaseMemberRole.LEAD])
            recipient_ids.update(members_by_role[CaseMemberRole.CO_COUNSEL])
            if case is not None:
                recipient_ids.add(case.owner_id)

    return sorted(recipient_ids)


def _deliver_with_idempotency(
    *,
    session: Session,
    idempotency_key: str,
    source_type: str,
    source_id: int,
    recipient_ids: list[int],
    scheduled_at_utc: datetime,
    is_completed_skip: bool,
    title: str,
    markdown_body: str,
    users_by_id: dict[int, User],
    summary: ReminderSweepSummary,
    settings: Settings,
    http_client: Optional[httpx.Client],
    textcard_url: Optional[str] = None,
    card_buttons: Optional[list[dict[str, Any]]] = None,
    notification_ctx: Optional[NotificationContext] = None,
    event_type: Optional[NotifyEventType] = None,
    now_utc: Optional[datetime] = None,
) -> None:
    current_now = _to_utc(now_utc) if now_utc is not None else utcnow()
    active_recipient_ids = sorted(
        {
            int(uid)
            for uid in recipient_ids
            if uid in users_by_id
            and (
                event_type is None
                or should_notify_user_for_event(users_by_id[uid], event_type)
            )
        }
    )
    if not is_completed_skip and not active_recipient_ids:
        return

    existing = session.exec(
        select(ReminderDelivery).where(ReminderDelivery.idempotency_key == idempotency_key)
    ).first()
    if existing is not None:
        if existing.status in ("pending", "sent", "skipped_completed"):
            summary.already_processed_count += 1
            return
        if existing.status == "failed":
            if int(existing.retry_count or 0) >= MAX_DELIVERY_RETRIES:
                summary.already_processed_count += 1
                return
            if existing.next_retry_at is not None and _db_to_utc(existing.next_retry_at) > current_now:
                summary.already_processed_count += 1
                return
            locked_existing = session.exec(
                select(ReminderDelivery)
                .where(ReminderDelivery.id == existing.id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            ).first()
            if locked_existing is None or locked_existing.status != "failed":
                summary.already_processed_count += 1
                return
            if int(locked_existing.retry_count or 0) >= MAX_DELIVERY_RETRIES:
                summary.already_processed_count += 1
                return
            if (
                locked_existing.next_retry_at is not None
                and _db_to_utc(locked_existing.next_retry_at) > current_now
            ):
                summary.already_processed_count += 1
                return
            delivery = locked_existing
        else:
            delivery = existing

        delivery.recipient_user_ids = active_recipient_ids
        delivery.scheduled_at = scheduled_at_utc

        if is_completed_skip:
            delivery.status = "skipped_completed"
            delivery.sent_at = None
            delivery.error_msg = None
            delivery.next_retry_at = None
            session.add(delivery)
            session.commit()
            summary.skipped_completed_count += 1
            summary.delivery_keys.append(idempotency_key)
            return

        already_sent = {int(uid) for uid in (delivery.sent_user_ids or [])}
        pending_ids = [uid for uid in active_recipient_ids if uid not in already_sent]
        if not pending_ids:
            if already_sent:
                delivery.sent_user_ids = sorted(already_sent)
                delivery.status = "sent"
                delivery.sent_at = current_now
                delivery.error_msg = None
                delivery.next_retry_at = None
                session.add(delivery)
                session.commit()
                summary.sent_count += 1
                summary.delivery_keys.append(idempotency_key)
            return

        delivery.status = "pending"
        session.add(delivery)
        session.commit()
    else:
        if not is_completed_skip and not active_recipient_ids:
            return
        delivery = ReminderDelivery(
            idempotency_key=idempotency_key,
            source_type=source_type,
            source_id=source_id,
            recipient_user_ids=active_recipient_ids,
            sent_user_ids=[],
            retry_count=0,
            scheduled_at=scheduled_at_utc,
            status="skipped_completed" if is_completed_skip else "pending",
        )
        try:
            with session.begin_nested():
                session.add(delivery)
                session.flush()
        except IntegrityError:
            summary.already_processed_count += 1
            return

        session.commit()
        if is_completed_skip:
            summary.skipped_completed_count += 1
            summary.delivery_keys.append(idempotency_key)
            return
        already_sent = set()
        pending_ids = list(active_recipient_ids)

    recipient_users = [users_by_id[uid] for uid in pending_ids if uid in users_by_id]
    try:
        dispatch_res = dispatch_notification_to_users(
            users=recipient_users,
            title=title,
            markdown_body=markdown_body,
            textcard_url=textcard_url,
            card_buttons=card_buttons,
            notification_ctx=notification_ctx,
            treat_unconfigured_as_error=False,
            settings=settings,
            http_client=http_client,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Unhandled notification dispatch error for %s", idempotency_key)
        delivery.retry_count = int(delivery.retry_count or 0) + 1
        backoff_min = 5 * (2 ** max(delivery.retry_count - 1, 0))
        delivery.next_retry_at = (
            None
            if delivery.retry_count >= MAX_DELIVERY_RETRIES
            else (current_now + timedelta(minutes=backoff_min))
        )
        delivery.status = "failed"
        delivery.sent_at = None
        delivery.error_msg = str(exc)[:300]
        session.add(delivery)
        session.commit()
        summary.failed_count += 1
        summary.delivery_keys.append(idempotency_key)
        return

    failed_ids = [int(uid) for uid in (dispatch_res.failed_user_ids or [])]
    newly_sent = [int(uid) for uid in (dispatch_res.succeeded_user_ids or [])]
    skipped_unconfigured = [
        int(uid) for uid in (getattr(dispatch_res, "skipped_unconfigured_user_ids", None) or [])
    ]
    if dispatch_res.ok and not failed_ids and not newly_sent and skipped_unconfigured and not already_sent:
        # All recipients lack push target configuration; drop placeholder row without polluting failed logs.
        session.delete(delivery)
        session.commit()
        return

    if dispatch_res.ok and not failed_ids and not newly_sent and not skipped_unconfigured:
        newly_sent = list(pending_ids)
    merged_sent = sorted(already_sent | set(newly_sent))
    delivery.sent_user_ids = merged_sent

    if dispatch_res.ok and not failed_ids:
        delivery.status = "sent"
        delivery.sent_at = current_now
        delivery.error_msg = None
        delivery.next_retry_at = None
        summary.sent_count += 1
    else:
        delivery.retry_count = int(delivery.retry_count or 0) + 1
        backoff_min = 5 * (2 ** max(delivery.retry_count - 1, 0))
        delivery.next_retry_at = (
            None
            if delivery.retry_count >= MAX_DELIVERY_RETRIES
            else (current_now + timedelta(minutes=backoff_min))
        )
        delivery.status = "failed"
        delivery.sent_at = None
        delivery.error_msg = dispatch_res.error_msg or "Notification dispatch failed"
        summary.failed_count += 1

    session.add(delivery)
    session.commit()
    summary.delivery_keys.append(idempotency_key)


def _evaluate_deadlines(
    *,
    session: Session,
    now_utc: datetime,
    now_sh: datetime,
    today_sh: date,
    cases_by_id: dict[int, Case],
    users_by_id: dict[int, User],
    summary: ReminderSweepSummary,
    settings: Settings,
    http_client: Optional[httpx.Client],
) -> None:
    horizon_min = today_sh - timedelta(days=7)
    deadlines = session.exec(
        select(Deadline).where(Deadline.due_date >= horizon_min).order_by(Deadline.due_date, Deadline.id)
    ).all()

    for dl in deadlines:
        if dl.id is None:
            continue
        case = cases_by_id.get(dl.case_id)
        if case is None or case.is_archived:
            continue
        days_remaining = (dl.due_date - today_sh).days
        recipient_ids = resolve_deadline_recipients(session, case, dl)
        active_recipient_ids = [uid for uid in recipient_ids if uid in users_by_id]
        base_url = settings.frontend_base_url.rstrip("/")
        case_url = f"{base_url}/cases/{dl.case_id}"
        risk_label = RISK_LEVEL_LABELS.get(dl.risk_level, "重要")
        case_no = f"（{case.case_number}）" if case.case_number else ""

        # 1) Deadline day/week triggers (item's own rules only; clearing all rules truly mutes the item)
        explicit_dl_rules = [
            r for r in (dl.reminder_rules or []) if isinstance(r, dict) and rule_total_days(r) is not None
        ]
        if explicit_dl_rules:
            for rule in explicit_dl_rules:
                total_days = rule_total_days(rule)
                if total_days is None:
                    continue
                notify_h, notify_m = parse_notify_hhmm(rule.get("at_time"))
                if days_remaining != total_days:
                    continue
                fire_date_sh = dl.due_date - timedelta(days=total_days)
                trigger_sh = datetime.combine(
                    fire_date_sh,
                    time(hour=notify_h, minute=notify_m),
                    tzinfo=SHANGHAI_TZ,
                )
                if now_sh < trigger_sh:
                    continue
                title = f"【LawTeam 期限提醒】{dl.title}"
                remaining_text = "今天到期" if days_remaining == 0 else f"剩余 {days_remaining} 天"
                markdown_body = (
                    f"- **案件**：{case.case_title}{case_no}\n"
                    f"- **事项**：{dl.title}（{risk_label}）\n"
                    f"- **到期日**：{dl.due_date.isoformat()}（{remaining_text}）\n"
                    f"- **依据**：{dl.legal_basis or '自定义/程序规则'}"
                )
                ctx = NotificationContext(
                    event_type="deadline_reminder",
                    type_label="期限提醒",
                    title=dl.title,
                    case_title=case.case_title,
                    case_number=case.case_number or "",
                    time_text=f"{dl.due_date.isoformat()}（{remaining_text}）",
                    risk_label=risk_label,
                    detail_text=dl.legal_basis or "自定义/程序规则",
                    detail_url=case_url,
                )
                time_suffix = (
                    ""
                    if (notify_h, notify_m) == (DEFAULT_DEADLINE_NOTIFY_HOUR, 0)
                    else f":{notify_h:02d}{notify_m:02d}"
                )
                _deliver_with_idempotency(
                    session=session,
                    idempotency_key=f"deadline:{dl.id}:offset:{total_days}:{dl.due_date.isoformat()}{time_suffix}",
                    source_type="deadline",
                    source_id=dl.id,
                    recipient_ids=active_recipient_ids,
                    scheduled_at_utc=trigger_sh.astimezone(timezone.utc),
                    is_completed_skip=dl.is_completed,
                    title=title,
                    markdown_body=markdown_body,
                    users_by_id=users_by_id,
                    summary=summary,
                    settings=settings,
                    http_client=http_client,
                    textcard_url=case_url,
                    notification_ctx=ctx,
                    event_type="deadline_reminder",
                    now_utc=now_utc,
                )
        else:
            offsets = sorted({int(x) for x in (dl.reminder_offsets_days or [])}, reverse=True)
            recipients_by_hhmm: dict[tuple[int, int], list[int]] = {}
            for uid in active_recipient_ids:
                hhmm = parse_notify_hhmm(getattr(users_by_id[uid], "deadline_notify_time", None))
                recipients_by_hhmm.setdefault(hhmm, []).append(uid)

            for offset in offsets:
                if days_remaining != offset:
                    continue
                fire_date_sh = dl.due_date - timedelta(days=offset)
                for (notify_h, notify_m), group_uids in recipients_by_hhmm.items():
                    trigger_sh = datetime.combine(
                        fire_date_sh,
                        time(hour=notify_h, minute=notify_m),
                        tzinfo=SHANGHAI_TZ,
                    )
                    if now_sh < trigger_sh:
                        continue

                    title = f"【LawTeam 期限提醒】{dl.title}"
                    remaining_text = "今天到期" if days_remaining == 0 else f"剩余 {days_remaining} 天"
                    markdown_body = (
                        f"- **案件**：{case.case_title}{case_no}\n"
                        f"- **事项**：{dl.title}（{risk_label}）\n"
                        f"- **到期日**：{dl.due_date.isoformat()}（{remaining_text}）\n"
                        f"- **依据**：{dl.legal_basis or '自定义/程序规则'}"
                    )
                    ctx = NotificationContext(
                        event_type="deadline_reminder",
                        type_label="期限提醒",
                        title=dl.title,
                        case_title=case.case_title,
                        case_number=case.case_number or "",
                        time_text=f"{dl.due_date.isoformat()}（{remaining_text}）",
                        risk_label=risk_label,
                        detail_text=dl.legal_basis or "自定义/程序规则",
                        detail_url=case_url,
                    )
                    time_suffix = (
                        ""
                        if (notify_h, notify_m) == (DEFAULT_DEADLINE_NOTIFY_HOUR, 0)
                        else f":{notify_h:02d}{notify_m:02d}"
                    )
                    _deliver_with_idempotency(
                        session=session,
                        idempotency_key=f"deadline:{dl.id}:offset:{offset}:{dl.due_date.isoformat()}{time_suffix}",
                        source_type="deadline",
                        source_id=dl.id,
                        recipient_ids=group_uids,
                        scheduled_at_utc=trigger_sh.astimezone(timezone.utc),
                        is_completed_skip=dl.is_completed,
                        title=title,
                        markdown_body=markdown_body,
                        users_by_id=users_by_id,
                        summary=summary,
                        settings=settings,
                        http_client=http_client,
                        textcard_url=case_url,
                        notification_ctx=ctx,
                        event_type="deadline_reminder",
                        now_utc=now_utc,
                    )

        # 1.5) Next-day overdue alert for uncompleted CRITICAL / HIGH deadlines
        if (
            not dl.is_completed
            and days_remaining == -1
            and dl.risk_level in (RiskLevel.CRITICAL, RiskLevel.HIGH)
        ):
            for uid in active_recipient_ids:
                notify_h, notify_m = parse_notify_hhmm(
                    getattr(users_by_id[uid], "deadline_notify_time", None)
                )
                trigger_sh = datetime.combine(
                    today_sh,
                    time(hour=notify_h, minute=notify_m),
                    tzinfo=SHANGHAI_TZ,
                )
                if now_sh < trigger_sh:
                    continue
                overdue_title = f"【LawTeam 逾期告警】{dl.title}"
                overdue_body = (
                    f"- **案件**：{case.case_title}{case_no}\n"
                    f"- **事项**：{dl.title}（{risk_label}）\n"
                    f"- **到期日**：{dl.due_date.isoformat()}（已逾期 1 天，尚未办结）\n"
                    f"- **依据**：{dl.legal_basis or '自定义/程序规则'}"
                )
                overdue_ctx = NotificationContext(
                    event_type="deadline_overdue",
                    type_label="逾期告警",
                    title=dl.title,
                    case_title=case.case_title,
                    case_number=case.case_number or "",
                    time_text=f"{dl.due_date.isoformat()}（已逾期 1 天，尚未办结）",
                    risk_label=risk_label,
                    detail_text=dl.legal_basis or "自定义/程序规则",
                    detail_url=case_url,
                )
                _deliver_with_idempotency(
                    session=session,
                    idempotency_key=f"deadline_overdue:{dl.id}:u{uid}:{dl.due_date.isoformat()}",
                    source_type="deadline",
                    source_id=dl.id,
                    recipient_ids=[uid],
                    scheduled_at_utc=trigger_sh.astimezone(timezone.utc),
                    is_completed_skip=False,
                    title=overdue_title,
                    markdown_body=overdue_body,
                    users_by_id=users_by_id,
                    summary=summary,
                    settings=settings,
                    http_client=http_client,
                    textcard_url=case_url,
                    notification_ctx=overdue_ctx,
                    event_type="deadline_overdue",
                    now_utc=now_utc,
                )

        # 2) Personal custom timestamp alerts (ignore stale alarms older than 2 hours)
        if dl.personal_custom_alerts:
            member_uid_set = set(
                session.exec(select(CaseMember.user_id).where(CaseMember.case_id == dl.case_id)).all()
            )
        else:
            member_uid_set = set()

        for alert in dl.personal_custom_alerts or []:
            if not isinstance(alert, dict):
                continue
            raw_uid = alert.get("user_id")
            fire_utc = _parse_iso_datetime_utc(alert.get("fire_at"))
            if not isinstance(raw_uid, int) or raw_uid not in users_by_id or fire_utc is None:
                continue
            if case.visibility == CaseVisibility.PRIVATE and raw_uid != case.owner_id:
                continue
            if case.visibility == CaseVisibility.TEAM:
                target_user = users_by_id[raw_uid]
                if (
                    raw_uid != case.owner_id
                    and target_user.system_role != SystemRole.ADMIN
                    and raw_uid not in member_uid_set
                ):
                    continue
            if now_utc < fire_utc or (now_utc - fire_utc) > timedelta(hours=2):
                continue

            markdown_body = (
                f"- **案件**：{case.case_title}{case_no}\n"
                f"- **个人定制闹钟**：{dl.title}\n"
                f"- **期限到期日**：{dl.due_date.isoformat()}"
            )
            personal_ctx = NotificationContext(
                event_type="personal_alert",
                type_label="个人期限闹钟",
                title=dl.title,
                case_title=case.case_title,
                case_number=case.case_number or "",
                time_text=f"到期日 {dl.due_date.isoformat()}",
                risk_label=risk_label,
                detail_text=dl.legal_basis or "指定时间提醒",
                detail_url=case_url,
            )
            _deliver_with_idempotency(
                session=session,
                idempotency_key=f"deadline_personal:{dl.id}:u{raw_uid}:{fire_utc.isoformat()}",
                source_type="deadline",
                source_id=dl.id,
                recipient_ids=[raw_uid],
                scheduled_at_utc=fire_utc,
                is_completed_skip=dl.is_completed,
                title=f"【个人期限闹钟】{dl.title}",
                markdown_body=markdown_body,
                users_by_id=users_by_id,
                summary=summary,
                settings=settings,
                http_client=http_client,
                textcard_url=case_url,
                notification_ctx=personal_ctx,
                event_type="personal_alert",
                now_utc=now_utc,
            )


def _evaluate_schedules(
    *,
    session: Session,
    now_utc: datetime,
    cases_by_id: dict[int, Case],
    users_by_id: dict[int, User],
    summary: ReminderSweepSummary,
    settings: Settings,
    http_client: Optional[httpx.Client],
) -> None:
    window_start = now_utc - timedelta(days=2)
    schedules = session.exec(
        select(ScheduleItem).where(ScheduleItem.end_time >= window_start).order_by(ScheduleItem.start_time, ScheduleItem.id)
    ).all()

    for sched in schedules:
        if sched.id is None:
            continue
        case = cases_by_id.get(sched.case_id) if sched.case_id is not None else None
        if sched.case_id is not None and (case is None or case.is_archived):
            continue
        recipient_ids = [
            uid for uid in resolve_schedule_recipients(session, case, sched) if uid in users_by_id
        ]
        start_utc = _db_to_utc(sched.start_time)
        start_sh = start_utc.astimezone(SHANGHAI_TZ)

        base_url = settings.frontend_base_url.rstrip("/")
        sched_url = (
            f"{base_url}/cases/{sched.case_id}?tab=schedules"
            if sched.case_id
            else f"{base_url}/calendar"
        )
        case_line = f"- **关联案件**：{case.case_title}\n" if case is not None else ""
        cat_label = get_schedule_category_label(sched.category)
        risk_label = RISK_LEVEL_LABELS.get(sched.risk_level, "重要")
        loc_text = sched.location or "待定"

        # Build item-level trigger candidates (skip stale pre-start reminders once started >15 min ago)
        if now_utc <= start_utc + timedelta(minutes=15):
            item_triggers: list[tuple[datetime, str, str]] = []
            explicit_sched_rules = [r for r in (sched.reminder_rules or []) if isinstance(r, dict)]
            if explicit_sched_rules:
                for rule in explicit_sched_rules:
                    d_val = rule_total_days(rule)
                    if d_val is not None:
                        hh, mm = parse_notify_hhmm(rule.get("at_time"))
                        at_str = f"{hh:02d}:{mm:02d}"
                        fire_sh = datetime.combine(
                            start_sh.date() - timedelta(days=d_val),
                            time(hour=hh, minute=mm),
                            tzinfo=SHANGHAI_TZ,
                        )
                        item_triggers.append(
                            (
                                fire_sh.astimezone(timezone.utc),
                                f"schedule:{sched.id}:day:{d_val}:{hh:02d}{mm:02d}:{start_utc.isoformat()}",
                                format_day_rule_label(d_val, at_str),
                            )
                        )
                    else:
                        m_val = rule_total_minutes(rule)
                        if m_val is None:
                            continue
                        item_triggers.append(
                            (
                                start_utc - timedelta(minutes=m_val),
                                f"schedule:{sched.id}:min:{m_val}:{start_utc.isoformat()}",
                                format_schedule_offset_label(m_val),
                            )
                        )
            else:
                for offset_min in sorted(
                    {int(m) for m in (sched.reminder_offsets_minutes or [])}, reverse=True
                ):
                    item_triggers.append(
                        (
                            start_utc - timedelta(minutes=offset_min),
                            f"schedule:{sched.id}:min:{offset_min}:{start_utc.isoformat()}",
                            format_schedule_offset_label(offset_min),
                        )
                    )

            passed_item = sorted(
                [t for t in item_triggers if now_utc >= t[0]],
                key=lambda x: x[0],
            )
            # Only fire the most recent passed trigger to prevent burst notifications
            if passed_item:
                fire_utc, idem_key, lead_desc = passed_item[-1]
                markdown_body = (
                    f"{case_line}"
                    f"- **日程类别**：{cat_label}\n"
                    f"- **开始时间**：{start_sh.strftime('%Y-%m-%d %H:%M')}（{lead_desc}）\n"
                    f"- **地点**：{loc_text}"
                )
                sched_ctx = NotificationContext(
                    event_type="schedule_reminder",
                    type_label="日程提醒",
                    title=sched.title,
                    case_title=case.case_title if case is not None else "",
                    case_number=(case.case_number or "") if case is not None else "",
                    time_text=f"{start_sh.strftime('%Y-%m-%d %H:%M')}（{lead_desc}）",
                    risk_label=risk_label,
                    detail_text=f"{cat_label} · 地点：{loc_text}",
                    detail_url=sched_url,
                )
                _deliver_with_idempotency(
                    session=session,
                    idempotency_key=idem_key,
                    source_type="schedule",
                    source_id=sched.id,
                    recipient_ids=recipient_ids,
                    scheduled_at_utc=fire_utc,
                    is_completed_skip=sched.is_completed,
                    title=f"【LawTeam 日程提醒】{sched.title}",
                    markdown_body=markdown_body,
                    users_by_id=users_by_id,
                    summary=summary,
                    settings=settings,
                    http_client=http_client,
                    textcard_url=sched_url,
                    notification_ctx=sched_ctx,
                    event_type="schedule_reminder",
                    now_utc=now_utc,
                )

        # Personal custom exact timestamp alerts on schedule (ignore stale alarms older than 2 hours)
        if sched.personal_custom_alerts:
            member_uid_set = (
                set(
                    session.exec(
                        select(CaseMember.user_id).where(CaseMember.case_id == sched.case_id)
                    ).all()
                )
                if sched.case_id is not None
                else set()
            )
            for alert in sched.personal_custom_alerts or []:
                if not isinstance(alert, dict):
                    continue
                raw_uid = alert.get("user_id")
                fire_utc = _parse_iso_datetime_utc(alert.get("fire_at"))
                if not isinstance(raw_uid, int) or raw_uid not in users_by_id or fire_utc is None:
                    continue
                if case is None:
                    if raw_uid != sched.owner_id:
                        continue
                elif case.visibility == CaseVisibility.PRIVATE:
                    if raw_uid != case.owner_id:
                        continue
                else:
                    target_user = users_by_id[raw_uid]
                    if (
                        raw_uid != sched.owner_id
                        and raw_uid != case.owner_id
                        and target_user.system_role != SystemRole.ADMIN
                        and raw_uid not in member_uid_set
                    ):
                        continue
                if now_utc < fire_utc or (now_utc - fire_utc) > timedelta(hours=2):
                    continue

                sched_personal_ctx = NotificationContext(
                    event_type="personal_alert",
                    type_label="个人日程闹钟",
                    title=sched.title,
                    case_title=case.case_title if case is not None else "",
                    case_number=(case.case_number or "") if case is not None else "",
                    time_text=start_sh.strftime("%Y-%m-%d %H:%M"),
                    risk_label=risk_label,
                    detail_text=f"{cat_label} · 地点：{loc_text}",
                    detail_url=sched_url,
                )
                _deliver_with_idempotency(
                    session=session,
                    idempotency_key=f"schedule_personal:{sched.id}:u{raw_uid}:{fire_utc.isoformat()}",
                    source_type="schedule",
                    source_id=sched.id,
                    recipient_ids=[raw_uid],
                    scheduled_at_utc=fire_utc,
                    is_completed_skip=sched.is_completed,
                    title=f"【个人日程闹钟】{sched.title}",
                    markdown_body=(
                        f"{case_line}"
                        f"- **日程类别**：{cat_label}\n"
                        f"- **开始时间**：{start_sh.strftime('%Y-%m-%d %H:%M')}\n"
                        f"- **地点**：{loc_text}"
                    ),
                    users_by_id=users_by_id,
                    summary=summary,
                    settings=settings,
                    http_client=http_client,
                    textcard_url=sched_url,
                    notification_ctx=sched_personal_ctx,
                    event_type="personal_alert",
                    now_utc=now_utc,
                )


def _build_triage_card_actions(
    item: InboxTriageItem,
    *,
    settings: Settings,
) -> tuple[str, list[dict[str, Any]]]:
    """Generate signed quick-action links and WeCom interactive template_card buttons."""
    assert item.id is not None
    api_base = settings.public_api_url.rstrip("/")
    epoch = int((item.extracted_payload or {}).get("action_epoch") or 0)
    buttons: list[dict[str, Any]] = []
    links_md: list[str] = []

    if item.matched_case_id is not None:
        confirm_tok = create_triage_action_token(
            user_id=item.owner_user_id,
            triage_id=item.id,
            action="confirm",
            case_id=item.matched_case_id,
            action_epoch=epoch,
        )
        confirm_url = f"{api_base}/api/webhooks/triage-action?token={confirm_tok}"
        links_md.append(f"[一键确认归入推荐案件]({confirm_url})")
        buttons.append(
            {
                "text": "确认归入推荐案件",
                "style": 1,
                "key": f"triage:confirm:{item.id}:{item.matched_case_id}:{epoch}",
            }
        )

    ignore_tok = create_triage_action_token(
        user_id=item.owner_user_id,
        triage_id=item.id,
        action="ignore",
        action_epoch=epoch,
    )
    ignore_url = f"{api_base}/api/webhooks/triage-action?token={ignore_tok}"
    links_md.append(f"[忽略该条]({ignore_url})")
    buttons.append(
        {
            "text": "忽略",
            "style": 4,
            "key": f"triage:ignore:{item.id}::{epoch}",
        }
    )
    quick_line = "\n- **微信快捷操作**：" + " | ".join(links_md)
    return quick_line, buttons


def _deliver_single_manual_triage_alert(
    *,
    session: Session,
    item: InboxTriageItem,
    now_utc: datetime,
    users_by_id: dict[int, User],
    summary: ReminderSweepSummary,
    settings: Settings,
    http_client: Optional[httpx.Client],
) -> None:
    if item.id is None:
        return
    payload = item.extracted_payload or {}
    case_no = payload.get("case_number") or "未识别案号"
    agency = payload.get("agency") or "司法送达平台"
    links = payload.get("court_links") or payload.get("invoice_links") or []
    first_url = links[0].get("url") if links and isinstance(links[0], dict) else (links[0] if links else "")
    link_line = f"\n- **原始链接**：{first_url}" if first_url else ""
    quick_line, card_buttons = _build_triage_card_actions(item, settings=settings)
    markdown_body = (
        f"- **来源机关**：{agency}（{case_no}）\n"
        f"- **需要人工处理原因**：{item.error_or_manual_reason or '需人工点击核验或补充手机号后4位下载文书'}"
        f"{link_line}"
        f"{quick_line}"
    )
    base_url = settings.frontend_base_url.rstrip("/")
    inbox_url = f"{base_url}/inbox?id={item.id}"
    reason_text = item.error_or_manual_reason or "需人工点击核验或补充手机号后4位下载文书"
    extra_lines: list[str] = []
    if first_url:
        extra_lines.append(f"- **原始链接**：{first_url}")
    if quick_line.strip():
        extra_lines.append(quick_line.strip())
    triage_ctx = NotificationContext(
        event_type="triage_manual_fetch",
        type_label="需人工核验取件",
        title=f"{agency} {case_no}".strip(),
        case_number=case_no if case_no != "未识别案号" else "",
        detail_text=reason_text,
        detail_url=inbox_url,
        extra_lines=extra_lines,
    )
    _deliver_with_idempotency(
        session=session,
        idempotency_key=f"triage_manual:{item.id}",
        source_type="triage_alert",
        source_id=item.id,
        recipient_ids=[item.owner_user_id],
        scheduled_at_utc=now_utc,
        is_completed_skip=False,
        title=f"【需人工核验取件】{agency} {case_no}",
        markdown_body=markdown_body,
        users_by_id=users_by_id,
        summary=summary,
        settings=settings,
        http_client=http_client,
        textcard_url=inbox_url,
        card_buttons=card_buttons,
        notification_ctx=triage_ctx,
        event_type="triage_manual_fetch",
        now_utc=now_utc,
    )


def _evaluate_manual_triage_alerts(
    *,
    session: Session,
    now_utc: datetime,
    users_by_id: dict[int, User],
    summary: ReminderSweepSummary,
    settings: Settings,
    http_client: Optional[httpx.Client],
) -> None:
    items = session.exec(
        select(InboxTriageItem).where(InboxTriageItem.status == TriageStatus.MANUAL_FETCH_REQUIRED)
    ).all()

    for item in items:
        _deliver_single_manual_triage_alert(
            session=session,
            item=item,
            now_utc=now_utc,
            users_by_id=users_by_id,
            summary=summary,
            settings=settings,
            http_client=http_client,
        )


def push_manual_fetch_alert(
    session: Session,
    triage_item: InboxTriageItem,
    *,
    settings: Optional[Settings] = None,
    http_client: Optional[httpx.Client] = None,
) -> ReminderSweepSummary:
    """Immediately push an idempotent alert when an inbox triage item requires manual action."""
    cfg = settings or get_settings()
    now_utc = utcnow()
    summary = ReminderSweepSummary(evaluated_at=now_utc)
    if triage_item.status != TriageStatus.MANUAL_FETCH_REQUIRED or triage_item.id is None:
        return summary

    users_by_id = _load_active_users_map(session)
    _deliver_single_manual_triage_alert(
        session=session,
        item=triage_item,
        now_utc=now_utc,
        users_by_id=users_by_id,
        summary=summary,
        settings=cfg,
        http_client=http_client,
    )
    session.commit()
    return summary


def push_pending_confirm_alert(
    session: Session,
    triage_item: InboxTriageItem,
    *,
    settings: Optional[Settings] = None,
    http_client: Optional[httpx.Client] = None,
) -> ReminderSweepSummary:
    """Push an idempotent alert when an item has no covering auto-archive rule and needs human confirmation."""
    cfg = settings or get_settings()
    now_utc = utcnow()
    summary = ReminderSweepSummary(evaluated_at=now_utc)
    if triage_item.status != TriageStatus.PENDING or triage_item.id is None:
        return summary

    users_by_id = _load_active_users_map(session)
    payload = triage_item.extracted_payload or {}
    case_no = payload.get("case_number") or "未识别案号"
    hint = payload.get("doc_title_hint") or (
        "电子发票" if triage_item.item_type == "invoice_archive" else "程序短信/文书"
    )
    reason = payload.get("triage_reason") or "暂无覆盖规则或未匹配到唯一案件，请人工确认归档"
    base_url = cfg.frontend_base_url.rstrip("/")
    inbox_url = f"{base_url}/inbox?id={triage_item.id}"
    quick_line, card_buttons = _build_triage_card_actions(triage_item, settings=cfg)
    pending_ctx = NotificationContext(
        event_type="triage_pending_confirm",
        type_label="待人工确认归档",
        title=hint,
        case_number=case_no if case_no != "未识别案号" else "",
        detail_text=reason,
        detail_url=inbox_url,
        extra_lines=[quick_line.strip()] if quick_line.strip() else [],
    )

    _deliver_with_idempotency(
        session=session,
        idempotency_key=f"triage_pending:{triage_item.id}",
        source_type="triage_alert",
        source_id=triage_item.id,
        recipient_ids=[triage_item.owner_user_id],
        scheduled_at_utc=now_utc,
        is_completed_skip=False,
        title=f"【待人工确认归档】{hint}（{case_no}）",
        markdown_body=(
            f"- **事项**：{hint}\n"
            f"- **案号**：{case_no}\n"
            f"- **需确认原因**：{reason}"
            f"{quick_line}"
        ),
        users_by_id=users_by_id,
        summary=summary,
        settings=cfg,
        http_client=http_client,
        textcard_url=inbox_url,
        card_buttons=card_buttons,
        notification_ctx=pending_ctx,
        event_type="triage_pending_confirm",
        now_utc=now_utc,
    )
    session.commit()
    return summary


def push_auto_archived_alert(
    session: Session,
    triage_item: InboxTriageItem,
    *,
    settings: Optional[Settings] = None,
    http_client: Optional[httpx.Client] = None,
) -> ReminderSweepSummary:
    """Optionally push a receipt when an inbox item was auto-archived (if user opted in)."""
    cfg = settings or get_settings()
    now_utc = utcnow()
    summary = ReminderSweepSummary(evaluated_at=now_utc)
    is_auto_archived = (
        triage_item.status == TriageStatus.CONFIRMED
        and (triage_item.extracted_payload or {}).get("triage_decision") == "auto_archived"
    )
    if not is_auto_archived or triage_item.id is None:
        return summary

    users_by_id = _load_active_users_map(session)
    owner = users_by_id.get(triage_item.owner_user_id)
    if owner is None or not should_notify_user_for_event(owner, "triage_auto_archived"):
        return summary

    payload = triage_item.extracted_payload or {}
    case = (
        session.get(Case, triage_item.matched_case_id)
        if triage_item.matched_case_id is not None
        else None
    )
    case_no = (case.case_number if case is not None else None) or payload.get("case_number") or ""
    case_title = case.case_title if case is not None else ""
    hint = payload.get("doc_title_hint") or (
        "电子发票" if triage_item.item_type == "invoice_archive" else "司法文书/程序短信"
    )
    base_url = cfg.frontend_base_url.rstrip("/")
    target_url = f"{base_url}/cases/{case.id}" if case and case.id else f"{base_url}/inbox?id={triage_item.id}"
    auto_ctx = NotificationContext(
        event_type="triage_auto_archived",
        type_label="自动归档回执",
        title=hint,
        case_title=case_title,
        case_number=case_no,
        detail_text=payload.get("triage_reason") or "已自动归档并更新案件信息",
        detail_url=target_url,
    )
    _deliver_with_idempotency(
        session=session,
        idempotency_key=f"triage_auto:{triage_item.id}",
        source_type="triage_alert",
        source_id=triage_item.id,
        recipient_ids=[triage_item.owner_user_id],
        scheduled_at_utc=now_utc,
        is_completed_skip=False,
        title=f"【自动归档回执】{hint}",
        markdown_body=f"- **事项**：{hint}\n- **说明**：已自动归档入案",
        users_by_id=users_by_id,
        summary=summary,
        settings=cfg,
        http_client=http_client,
        textcard_url=target_url,
        notification_ctx=auto_ctx,
        event_type="triage_auto_archived",
        now_utc=now_utc,
    )
    session.commit()
    return summary


def _evaluate_daily_digests(
    *,
    session: Session,
    now_utc: datetime,
    now_sh: datetime,
    today_sh: date,
    cases_by_id: dict[int, Case],
    users_by_id: dict[int, User],
    summary: ReminderSweepSummary,
    settings: Settings,
    http_client: Optional[httpx.Client],
) -> None:
    """Send one consolidated morning digest per user who opted into daily_digest_enabled."""
    enabled_users: list[tuple[User, datetime]] = []
    for user in users_by_id.values():
        if user.id is None:
            continue
        prefs = parse_user_notify_preferences(user)
        if not prefs.daily_digest_enabled:
            continue
        hh, mm = parse_notify_hhmm(prefs.daily_digest_time, default=(8, 30))
        trigger_sh = datetime.combine(today_sh, time(hour=hh, minute=mm), tzinfo=SHANGHAI_TZ)
        if trigger_sh <= now_sh <= trigger_sh + timedelta(hours=2):
            enabled_users.append((user, trigger_sh))

    if not enabled_users:
        return

    dl_min = today_sh - timedelta(days=7)
    dl_max = today_sh + timedelta(days=3)
    candidate_deadlines = session.exec(
        select(Deadline)
        .where(Deadline.is_completed == False)  # noqa: E712
        .where(Deadline.due_date >= dl_min)
        .where(Deadline.due_date <= dl_max)
        .order_by(Deadline.due_date, Deadline.id)
    ).all()

    day_start_utc = datetime.combine(today_sh, time(0, 0), tzinfo=SHANGHAI_TZ).astimezone(timezone.utc)
    day_end_utc = datetime.combine(
        today_sh + timedelta(days=1), time(0, 0), tzinfo=SHANGHAI_TZ
    ).astimezone(timezone.utc)
    today_schedules = session.exec(
        select(ScheduleItem)
        .where(ScheduleItem.is_completed == False)  # noqa: E712
        .where(ScheduleItem.start_time >= day_start_utc)
        .where(ScheduleItem.start_time < day_end_utc)
        .order_by(ScheduleItem.start_time, ScheduleItem.id)
    ).all()

    pending_triage = session.exec(
        select(InboxTriageItem).where(
            InboxTriageItem.status.in_(  # type: ignore[union-attr]
                [TriageStatus.MANUAL_FETCH_REQUIRED, TriageStatus.PENDING]
            )
        )
    ).all()

    dl_recipients_cache: dict[int, set[int]] = {}
    for dl in candidate_deadlines:
        if dl.id is None:
            continue
        case = cases_by_id.get(dl.case_id)
        if case is None or case.is_archived:
            continue
        dl_recipients_cache[dl.id] = set(resolve_deadline_recipients(session, case, dl))

    sched_recipients_cache: dict[int, set[int]] = {}
    for sched in today_schedules:
        if sched.id is None:
            continue
        case = cases_by_id.get(sched.case_id) if sched.case_id is not None else None
        if sched.case_id is not None and (case is None or case.is_archived):
            continue
        sched_recipients_cache[sched.id] = set(resolve_schedule_recipients(session, case, sched))

    base_url = settings.frontend_base_url.rstrip("/")
    cal_url = f"{base_url}/calendar"

    for user, trigger_sh in enabled_users:
        assert user.id is not None
        uid = user.id
        overdue_lines: list[str] = []
        due_today_lines: list[str] = []
        upcoming_lines: list[str] = []
        sched_lines: list[str] = []

        for dl in candidate_deadlines:
            if dl.id is None or uid not in dl_recipients_cache.get(dl.id, set()):
                continue
            case = cases_by_id.get(dl.case_id)
            if case is None:
                continue
            diff = (dl.due_date - today_sh).days
            risk_label = RISK_LEVEL_LABELS.get(dl.risk_level, "重要")
            line = f"  · [{risk_label}] {dl.title}（{case.case_title}，{dl.due_date.isoformat()}）"
            if diff < 0:
                overdue_lines.append(line)
            elif diff == 0:
                due_today_lines.append(line)
            else:
                upcoming_lines.append(f"{line}，剩 {diff} 天")

        for sched in today_schedules:
            if sched.id is None or uid not in sched_recipients_cache.get(sched.id, set()):
                continue
            start_local = _db_to_utc(sched.start_time).astimezone(SHANGHAI_TZ).strftime("%H:%M")
            cat_label = get_schedule_category_label(sched.category)
            loc = f" @ {sched.location}" if sched.location else ""
            sched_lines.append(f"  · {start_local} [{cat_label}] {sched.title}{loc}")

        my_triage_count = sum(1 for item in pending_triage if item.owner_user_id == uid)

        if not (overdue_lines or due_today_lines or upcoming_lines or sched_lines or my_triage_count):
            continue

        sections: list[str] = []
        summary_parts: list[str] = []
        if overdue_lines:
            summary_parts.append(f"逾期 {len(overdue_lines)} 项")
            sections.append(f"**已逾期未办结（{len(overdue_lines)}）**\n" + "\n".join(overdue_lines[:6]))
        if due_today_lines:
            summary_parts.append(f"今日到期 {len(due_today_lines)} 项")
            sections.append(f"**今日到期期限（{len(due_today_lines)}）**\n" + "\n".join(due_today_lines[:6]))
        if sched_lines:
            summary_parts.append(f"今日日程 {len(sched_lines)} 项")
            sections.append(f"**今日日程安排（{len(sched_lines)}）**\n" + "\n".join(sched_lines[:8]))
        if upcoming_lines:
            summary_parts.append(f"3日内临期 {len(upcoming_lines)} 项")
            sections.append(f"**未来 3 日临近期限（{len(upcoming_lines)}）**\n" + "\n".join(upcoming_lines[:6]))
        if my_triage_count:
            summary_parts.append(f"待处理收件箱 {my_triage_count} 条")
            sections.append(f"**收件箱待处理**：共 {my_triage_count} 条待人工核验或确认")

        digest_summary = "、".join(summary_parts)
        digest_ctx = NotificationContext(
            event_type="daily_digest",
            type_label="每日晨报",
            title=f"{today_sh.isoformat()} 工作提醒汇总",
            time_text=today_sh.isoformat(),
            detail_text=digest_summary,
            detail_url=cal_url,
            extra_lines=sections,
        )
        _deliver_with_idempotency(
            session=session,
            idempotency_key=f"daily_digest:u{uid}:{today_sh.isoformat()}",
            source_type="daily_digest",
            source_id=uid,
            recipient_ids=[uid],
            scheduled_at_utc=trigger_sh.astimezone(timezone.utc),
            is_completed_skip=False,
            title=f"【LawTeam 每日晨报】{today_sh.isoformat()}",
            markdown_body="\n\n".join(sections),
            users_by_id=users_by_id,
            summary=summary,
            settings=settings,
            http_client=http_client,
            textcard_url=cal_url,
            notification_ctx=digest_ctx,
            event_type="daily_digest",
            now_utc=now_utc,
        )


def evaluate_due_reminders(
    session: Session,
    *,
    now: Optional[datetime] = None,
    settings: Optional[Settings] = None,
    http_client: Optional[httpx.Client] = None,
) -> ReminderSweepSummary:
    """Evaluate all due deadlines, personal alerts, schedules, and manual-fetch triage alerts."""
    cfg = settings or get_settings()
    now_utc = _to_utc(now or utcnow())
    now_sh = now_utc.astimezone(SHANGHAI_TZ)
    today_sh = now_sh.date()

    summary = ReminderSweepSummary(evaluated_at=now_utc)
    users_by_id = _load_active_users_map(session)
    cases = session.exec(select(Case)).all()
    cases_by_id = {c.id: c for c in cases if c.id is not None}

    _evaluate_deadlines(
        session=session,
        now_utc=now_utc,
        now_sh=now_sh,
        today_sh=today_sh,
        cases_by_id=cases_by_id,
        users_by_id=users_by_id,
        summary=summary,
        settings=cfg,
        http_client=http_client,
    )
    _evaluate_schedules(
        session=session,
        now_utc=now_utc,
        cases_by_id=cases_by_id,
        users_by_id=users_by_id,
        summary=summary,
        settings=cfg,
        http_client=http_client,
    )
    _evaluate_manual_triage_alerts(
        session=session,
        now_utc=now_utc,
        users_by_id=users_by_id,
        summary=summary,
        settings=cfg,
        http_client=http_client,
    )
    _evaluate_daily_digests(
        session=session,
        now_utc=now_utc,
        now_sh=now_sh,
        today_sh=today_sh,
        cases_by_id=cases_by_id,
        users_by_id=users_by_id,
        summary=summary,
        settings=cfg,
        http_client=http_client,
    )

    session.commit()
    return summary
