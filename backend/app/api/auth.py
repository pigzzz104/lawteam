from __future__ import annotations

import re
import secrets
from datetime import datetime
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel
from sqlmodel import Session, select

from app.config import ALLOWED_COURT_AUTO_FETCH_MODES, get_settings
from app.core.constants import clean_optional_str
from app.core.security import (
    create_access_token,
    get_current_user,
    verify_password,
)
from app.core.url_safety import UnsafeUrlError
from app.database import get_session
from app.models.entities import SystemRole, User
from app.services.notify_formatter import (
    NotifyPreferences,
    normalize_notify_preferences,
    parse_user_notify_preferences,
)
from app.services.reminder_rules import (
    ReminderRuleItem,
    normalize_reminder_rules,
    rules_from_legacy_user_prefs,
    split_rules_to_legacy_offsets,
)
from app.services.sms_parser import build_sms_forward_filter_regex
from app.services.wecom_notifier import apply_user_notify_updates, get_user_notify_targets

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str
    password: str


class UserSelfRead(BaseModel):
    id: int
    username: str
    full_name: str
    system_role: SystemRole
    wecom_userid: Optional[str]
    notify_channel: str
    notify_target: Optional[str]
    notify_targets: dict[str, str]
    phone_os: str
    phone_last4: Optional[str]
    id_card_last4: Optional[str]
    court_auto_fetch_mode: str
    calendar_color: str
    sms_webhook_token: str
    has_sms_webhook_secret: bool
    sms_filter_regex: str
    sms_webhook_base_url: Optional[str] = None
    ics_feed_token: str
    default_deadline_offsets_days: list[int]
    deadline_notify_time: str = "09:00"
    default_schedule_offsets_minutes: list[int]
    default_reminder_rules: list[ReminderRuleItem] = []
    notify_preferences: NotifyPreferences = NotifyPreferences()
    is_active: bool
    created_at: datetime


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserSelfRead


class UserSelfUpdate(BaseModel):
    full_name: Optional[str] = None
    wecom_userid: Optional[str] = None
    notify_channel: Optional[str] = None
    notify_target: Optional[str] = None
    notify_targets: Optional[dict[str, Optional[str]]] = None
    phone_os: Optional[str] = None
    phone_last4: Optional[str] = None
    id_card_last4: Optional[str] = None
    court_auto_fetch_mode: Optional[str] = None
    calendar_color: Optional[str] = None
    sms_webhook_secret: Optional[str] = None
    default_deadline_offsets_days: Optional[list[int]] = None
    deadline_notify_time: Optional[str] = None
    default_schedule_offsets_minutes: Optional[list[int]] = None
    default_reminder_rules: Optional[list[ReminderRuleItem]] = None
    notify_preferences: Optional[NotifyPreferences] = None
    rotate_sms_token: bool = False
    rotate_ics_token: bool = False


def _resolve_non_loopback_webhook_base_url() -> Optional[str]:
    settings = get_settings()
    for raw in (settings.frontend_base_url, settings.public_api_url):
        cleaned = (raw or "").strip().rstrip("/")
        if not cleaned:
            continue
        host = (urlparse(cleaned).hostname or "").lower()
        if host and host not in ("127.0.0.1", "localhost", "::1"):
            return cleaned
    return None


def serialize_user_self(user: User) -> UserSelfRead:
    assert user.id is not None
    eff_fetch_mode = user.court_auto_fetch_mode or get_settings().court_auto_fetch_mode
    targets = get_user_notify_targets(user)
    eff_channel = (user.notify_channel or "wecom").strip().lower()
    return UserSelfRead(
        id=user.id,
        username=user.username,
        full_name=user.full_name,
        system_role=user.system_role,
        wecom_userid=targets.get("wecom"),
        notify_channel=user.notify_channel,
        notify_target=None if eff_channel == "wecom" else targets.get(eff_channel),
        notify_targets=targets,
        phone_os=user.phone_os,
        phone_last4=user.phone_last4,
        id_card_last4=user.id_card_last4,
        court_auto_fetch_mode=eff_fetch_mode,
        calendar_color=user.calendar_color,
        sms_webhook_token=user.sms_webhook_token,
        has_sms_webhook_secret=bool(user.sms_webhook_secret),
        sms_filter_regex=build_sms_forward_filter_regex(),
        sms_webhook_base_url=_resolve_non_loopback_webhook_base_url(),
        ics_feed_token=user.ics_feed_token,
        default_deadline_offsets_days=list(user.default_deadline_offsets_days or []),
        deadline_notify_time=user.deadline_notify_time or "09:00",
        default_schedule_offsets_minutes=list(user.default_schedule_offsets_minutes or []),
        default_reminder_rules=[
            ReminderRuleItem(**r)
            for r in (
                user.default_reminder_rules
                if user.default_reminder_rules
                else rules_from_legacy_user_prefs(
                    list(user.default_deadline_offsets_days or []),
                    user.deadline_notify_time or "09:00",
                    list(user.default_schedule_offsets_minutes or []),
                )
            )
        ],
        notify_preferences=parse_user_notify_preferences(user),
        is_active=user.is_active,
        created_at=user.created_at,
    )


def _authenticate_user(session: Session, username: str, password: str) -> User:
    user = session.exec(select(User).where(User.username == username)).first()
    if user is None or not verify_password(password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is disabled",
        )
    return user


@router.post("/token", response_model=TokenResponse)
def login_oauth_form(
    form_data: OAuth2PasswordRequestForm = Depends(),
    session: Session = Depends(get_session),
) -> TokenResponse:
    """OAuth2 password form login endpoint."""
    user = _authenticate_user(session, form_data.username, form_data.password)
    assert user.id is not None
    token = create_access_token(user.id, user.username, user.system_role)
    return TokenResponse(access_token=token, user=serialize_user_self(user))


@router.post("/login", response_model=TokenResponse)
def login_json(
    payload: LoginRequest,
    session: Session = Depends(get_session),
) -> TokenResponse:
    """JSON login endpoint for frontend clients."""
    user = _authenticate_user(session, payload.username, payload.password)
    assert user.id is not None
    token = create_access_token(user.id, user.username, user.system_role)
    return TokenResponse(access_token=token, user=serialize_user_self(user))


@router.get("/me", response_model=UserSelfRead)
def read_me(current_user: User = Depends(get_current_user)) -> UserSelfRead:
    """Return current authenticated user profile and webhook/ICS tokens."""
    return serialize_user_self(current_user)


@router.patch("/me", response_model=UserSelfRead)
def update_me(
    payload: UserSelfUpdate,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> UserSelfRead:
    """Allow user to update personal mobile/WeCom profile or rotate tokens."""
    updates = payload.model_dump(exclude_unset=True)

    if "full_name" in updates and updates["full_name"] is not None:
        current_user.full_name = clean_optional_str(updates["full_name"]) or current_user.full_name
    if any(k in updates for k in ("notify_channel", "notify_target", "notify_targets", "wecom_userid")):
        try:
            apply_user_notify_updates(current_user, updates)
        except (ValueError, UnsafeUrlError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if "default_reminder_rules" in updates and updates["default_reminder_rules"] is not None:
        try:
            normalized_rules = normalize_reminder_rules(
                updates["default_reminder_rules"],
                allow_sub_day=True,
                default_at_time=current_user.deadline_notify_time or "09:00",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        current_user.default_reminder_rules = normalized_rules
        dl_days, first_at_time, sched_mins = split_rules_to_legacy_offsets(normalized_rules)
        current_user.default_deadline_offsets_days = dl_days
        if first_at_time:
            current_user.deadline_notify_time = first_at_time
        elif "deadline_notify_time" in updates and updates["deadline_notify_time"] is not None:
            raw_time = str(updates["deadline_notify_time"]).strip()
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", raw_time):
                raise HTTPException(
                    status_code=400,
                    detail="deadline_notify_time must be in HH:MM 24-hour format",
                )
            current_user.deadline_notify_time = raw_time
        current_user.default_schedule_offsets_minutes = sched_mins
    else:
        legacy_changed = False
        if (
            "default_deadline_offsets_days" in updates
            and updates["default_deadline_offsets_days"] is not None
        ):
            current_user.default_deadline_offsets_days = sorted(
                {int(x) for x in updates["default_deadline_offsets_days"] if 0 <= int(x) <= 365},
                reverse=True,
            )
            legacy_changed = True
        if "deadline_notify_time" in updates and updates["deadline_notify_time"] is not None:
            raw_time = str(updates["deadline_notify_time"]).strip()
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", raw_time):
                raise HTTPException(
                    status_code=400,
                    detail="deadline_notify_time must be in HH:MM 24-hour format",
                )
            current_user.deadline_notify_time = raw_time
            legacy_changed = True
        if (
            "default_schedule_offsets_minutes" in updates
            and updates["default_schedule_offsets_minutes"] is not None
        ):
            current_user.default_schedule_offsets_minutes = sorted(
                {
                    int(x)
                    for x in updates["default_schedule_offsets_minutes"]
                    if 0 <= int(x) <= 43200
                },
                reverse=True,
            )
            legacy_changed = True
        if legacy_changed:
            current_user.default_reminder_rules = rules_from_legacy_user_prefs(
                list(current_user.default_deadline_offsets_days or []),
                current_user.deadline_notify_time or "09:00",
                list(current_user.default_schedule_offsets_minutes or []),
            )
    if "notify_preferences" in updates and updates["notify_preferences"] is not None:
        try:
            normalized_prefs = normalize_notify_preferences(updates["notify_preferences"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        current_user.notify_preferences = normalized_prefs.model_dump()
    if "phone_os" in updates and updates["phone_os"] is not None:
        if updates["phone_os"] not in ("ios", "android"):
            raise HTTPException(status_code=400, detail="phone_os must be 'ios' or 'android'")
        current_user.phone_os = updates["phone_os"]
    if "phone_last4" in updates:
        current_user.phone_last4 = clean_optional_str(updates["phone_last4"], max_len=4)
    if "id_card_last4" in updates:
        current_user.id_card_last4 = clean_optional_str(updates["id_card_last4"], max_len=4)
    if "court_auto_fetch_mode" in updates:
        raw_mode = updates["court_auto_fetch_mode"]
        mode = str(raw_mode).strip().lower() if raw_mode is not None else ""
        if not mode:
            current_user.court_auto_fetch_mode = None
        elif mode not in ALLOWED_COURT_AUTO_FETCH_MODES:
            raise HTTPException(
                status_code=400,
                detail=f"court_auto_fetch_mode must be one of {ALLOWED_COURT_AUTO_FETCH_MODES}",
            )
        else:
            current_user.court_auto_fetch_mode = mode
    if "calendar_color" in updates and updates["calendar_color"] is not None:
        current_user.calendar_color = (
            clean_optional_str(updates["calendar_color"]) or current_user.calendar_color
        )
    if "sms_webhook_secret" in updates:
        current_user.sms_webhook_secret = clean_optional_str(updates["sms_webhook_secret"])
    if payload.rotate_sms_token:
        current_user.sms_webhook_token = secrets.token_urlsafe(16)
    if payload.rotate_ics_token:
        current_user.ics_feed_token = secrets.token_urlsafe(24)

    session.add(current_user)
    session.commit()
    session.refresh(current_user)
    return serialize_user_self(current_user)
