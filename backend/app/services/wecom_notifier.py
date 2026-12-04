from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from app.config import Settings, get_settings
from app.core.constants import ALLOWED_NOTIFY_CHANNELS, clean_optional_str
from app.core.url_safety import UnsafeUrlError, validate_webhook_url
from app.models.entities import User
from app.services.notify_formatter import NotificationContext, render_notification_for_user

logger = logging.getLogger(__name__)

# In-memory WeCom access_token cache: (corp_id, agent_id) -> (token, expires_at_monotonic)
_WECOM_TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}

SUPPORTED_NOTIFY_CHANNELS = ("wecom", "wxpusher", "pushplus", "webhook")


@dataclass
class ChannelAttempt:
    channel: str
    recipient_user_ids: list[int]
    target_summary: str
    ok: bool
    dry_run: bool = False
    error: Optional[str] = None
    response_payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class DispatchResult:
    ok: bool
    dry_run: bool
    attempts: list[ChannelAttempt] = field(default_factory=list)
    succeeded_user_ids: list[int] = field(default_factory=list)
    failed_user_ids: list[int] = field(default_factory=list)
    skipped_unconfigured_user_ids: list[int] = field(default_factory=list)
    error_msg: Optional[str] = None
    summary: str = ""


def clear_wecom_token_cache() -> None:
    _WECOM_TOKEN_CACHE.clear()


def get_user_notify_targets(user: User) -> dict[str, str]:
    """Return per-channel push targets map, backfilling legacy wecom_userid / notify_target."""
    raw = user.notify_targets if isinstance(user.notify_targets, dict) else {}
    targets: dict[str, str] = {}
    for ch in ALLOWED_NOTIFY_CHANNELS:
        val = clean_optional_str(raw.get(ch))
        if val:
            targets[ch] = val
    wecom_val = clean_optional_str(user.wecom_userid)
    if wecom_val and "wecom" not in targets:
        targets["wecom"] = wecom_val
    cur_ch = (user.notify_channel or "wecom").strip().lower()
    legacy_val = clean_optional_str(user.notify_target)
    if (
        cur_ch in ALLOWED_NOTIFY_CHANNELS
        and cur_ch != "wecom"
        and legacy_val
        and cur_ch not in targets
    ):
        targets[cur_ch] = legacy_val
    return targets


def apply_user_notify_updates(user: User, updates: dict[str, Any]) -> None:
    """Update user.notify_channel, per-channel notify_targets, and synced legacy fields."""
    targets = get_user_notify_targets(user)

    if "notify_channel" in updates and updates["notify_channel"] is not None:
        ch = str(updates["notify_channel"]).strip().lower()
        if ch not in ALLOWED_NOTIFY_CHANNELS:
            raise ValueError(f"notify_channel must be one of {ALLOWED_NOTIFY_CHANNELS}")
        user.notify_channel = ch

    eff_channel = (user.notify_channel or "wecom").strip().lower()
    if eff_channel not in ALLOWED_NOTIFY_CHANNELS:
        eff_channel = "wecom"

    explicit_channels: set[str] = set()
    if "notify_targets" in updates and updates["notify_targets"] is not None:
        raw_map = updates["notify_targets"]
        if not isinstance(raw_map, dict):
            raise ValueError("notify_targets must be an object mapping channel to target")
        for raw_k, raw_v in raw_map.items():
            k = str(raw_k).strip().lower()
            if k not in ALLOWED_NOTIFY_CHANNELS:
                raise ValueError(f"notify_targets key must be one of {ALLOWED_NOTIFY_CHANNELS}")
            explicit_channels.add(k)
            cleaned = clean_optional_str(raw_v)
            if cleaned:
                targets[k] = cleaned
            else:
                targets.pop(k, None)

    if "wecom_userid" in updates and "wecom" not in explicit_channels:
        cleaned_wecom = clean_optional_str(updates["wecom_userid"])
        if cleaned_wecom:
            targets["wecom"] = cleaned_wecom
        else:
            targets.pop("wecom", None)

    if "notify_target" in updates and eff_channel not in explicit_channels:
        cleaned_target = clean_optional_str(updates["notify_target"])
        if eff_channel != "wecom":
            if cleaned_target:
                targets[eff_channel] = cleaned_target
            else:
                targets.pop(eff_channel, None)

    webhook_url = targets.get("webhook")
    if webhook_url:
        validate_webhook_url(webhook_url)

    user.notify_targets = dict(targets)
    user.wecom_userid = targets.get("wecom")
    user.notify_target = None if eff_channel == "wecom" else targets.get(eff_channel)


def _resolve_user_target(user: User) -> tuple[str, Optional[str]]:
    channel = (user.notify_channel or "wecom").strip().lower()
    targets = get_user_notify_targets(user)
    if channel == "wecom":
        target = targets.get("wecom") or clean_optional_str(user.notify_target)
        return "wecom", target
    target = targets.get(channel)
    return channel, target


_WECOM_TOKEN_EXPIRED_ERRCODES = frozenset({40001, 40014, 42001})


def _get_wecom_access_token(
    settings: Settings,
    http_client: Optional[httpx.Client] = None,
    *,
    force_refresh: bool = False,
) -> str:
    corp_id = settings.wecom_corp_id.strip()
    secret = settings.wecom_secret.strip()
    agent_id = settings.wecom_agent_id.strip()
    if not corp_id or not secret or not agent_id:
        raise RuntimeError(
            "WeCom credentials incomplete: set WECOM_CORP_ID, WECOM_AGENT_ID, WECOM_SECRET"
        )

    cache_key = (corp_id, agent_id)
    now_mono = time.monotonic()
    if force_refresh:
        _WECOM_TOKEN_CACHE.pop(cache_key, None)
    else:
        cached = _WECOM_TOKEN_CACHE.get(cache_key)
        if cached and cached[1] > now_mono + 60:
            return cached[0]

    url = "https://qyapi.weixin.qq.com/cgi-bin/gettoken"
    params = {"corpid": corp_id, "corpsecret": secret}
    if http_client is not None:
        resp = http_client.get(url, params=params, timeout=10.0)
    else:
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(url, params=params)
    resp.raise_for_status()
    data = resp.json()
    if data.get("errcode", 0) != 0 or not data.get("access_token"):
        raise RuntimeError(f"WeCom gettoken failed: errcode={data.get('errcode')} errmsg={data.get('errmsg')}")

    token = str(data["access_token"])
    expires_in = int(data.get("expires_in") or 7200)
    _WECOM_TOKEN_CACHE[cache_key] = (token, now_mono + max(expires_in, 120))
    return token


def _send_wecom_batch(
    *,
    user_ids: list[int],
    wecom_userids: list[str],
    title: str,
    markdown_body: str,
    textcard_url: Optional[str],
    card_buttons: Optional[list[dict[str, str]]],
    settings: Settings,
    http_client: Optional[httpx.Client],
) -> ChannelAttempt:
    touser = "|".join(wecom_userids)
    full_markdown = f"### {title}\n{markdown_body}" if title else markdown_body
    if settings.wecom_dry_run:
        return ChannelAttempt(
            channel="wecom",
            recipient_user_ids=user_ids,
            target_summary=touser,
            ok=True,
            dry_run=True,
            response_payload={
                "dry_run": True,
                "touser": touser,
                "msgtype": "template_card" if card_buttons else ("textcard" if textcard_url else "markdown"),
                "title": title,
                "card_buttons": card_buttons or [],
            },
        )

    try:
        token = _get_wecom_access_token(settings, http_client=http_client)
        agent_id: int | str = (
            int(settings.wecom_agent_id) if settings.wecom_agent_id.isdigit() else settings.wecom_agent_id
        )
        if card_buttons:
            payload: dict[str, Any] = {
                "touser": touser,
                "agentid": agent_id,
                "msgtype": "template_card",
                "template_card": {
                    "card_type": "button_interaction",
                    "main_title": {"title": title[:64]},
                    "sub_title_text": markdown_body[:160],
                    "task_id": f"lawteam_{int(time.time() * 1000)}_{user_ids[0] if user_ids else 0}",
                    "button_list": [
                        {
                            "text": str(btn.get("text") or "确认")[:16],
                            "style": int(btn.get("style") or 1),
                            "key": str(btn.get("key") or ""),
                        }
                        for btn in card_buttons[:6]
                        if btn.get("key")
                    ],
                    **(
                        {"card_action": {"type": 1, "url": textcard_url}}
                        if textcard_url
                        else {}
                    ),
                },
            }
        elif textcard_url:
            payload = {
                "touser": touser,
                "agentid": agent_id,
                "msgtype": "textcard",
                "textcard": {
                    "title": title[:128],
                    "description": markdown_body[:512],
                    "url": textcard_url,
                    "btntxt": "查看详情",
                },
            }
        else:
            payload = {
                "touser": touser,
                "agentid": agent_id,
                "msgtype": "markdown",
                "markdown": {"content": full_markdown},
                "enable_duplicate_check": 1,
                "duplicate_check_interval": 300,
            }

        url = "https://qyapi.weixin.qq.com/cgi-bin/message/send"

        def _post_send(access_token: str) -> dict[str, Any]:
            if http_client is not None:
                r = http_client.post(
                    url, params={"access_token": access_token}, json=payload, timeout=10.0
                )
            else:
                with httpx.Client(timeout=10.0) as client:
                    r = client.post(url, params={"access_token": access_token}, json=payload)
            r.raise_for_status()
            return r.json()

        data = _post_send(token)
        if data.get("errcode") in _WECOM_TOKEN_EXPIRED_ERRCODES:
            cache_key = (settings.wecom_corp_id.strip(), settings.wecom_agent_id.strip())
            _WECOM_TOKEN_CACHE.pop(cache_key, None)
            logger.warning(
                "WeCom access_token rejected (errcode=%s); evicting cache and retrying once",
                data.get("errcode"),
            )
            token = _get_wecom_access_token(settings, http_client=http_client, force_refresh=True)
            data = _post_send(token)

        if data.get("errcode", 0) != 0:
            raise RuntimeError(f"WeCom message/send errcode={data.get('errcode')} errmsg={data.get('errmsg')}")
        return ChannelAttempt(
            channel="wecom",
            recipient_user_ids=user_ids,
            target_summary=touser,
            ok=True,
            dry_run=False,
            response_payload=data,
        )
    except Exception as exc:
        return ChannelAttempt(
            channel="wecom",
            recipient_user_ids=user_ids,
            target_summary=touser,
            ok=False,
            dry_run=False,
            error=str(exc),
        )


_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,160}$")

_PUSHPLUS_ERROR_HINTS: dict[int, str] = {
    401: "请求未授权，请检查 PushPlus 开放接口配置",
    403: "请求 IP 未在 PushPlus 白名单内",
    888: "PushPlus 积分不足，请检查账户额度",
    900: "PushPlus 账号请求超限或受限，请稍后再试",
    903: "无效的 PushPlus Token，请核对个人令牌",
    905: "PushPlus 账号尚未实名认证，请先在官网完成实名认证",
}


def _send_personal_channel(
    *,
    user: User,
    channel: str,
    target: str,
    title: str,
    markdown_body: str,
    url: Optional[str],
    settings: Settings,
    http_client: Optional[httpx.Client],
) -> ChannelAttempt:
    assert user.id is not None
    masked = target[:4] + "***" + target[-4:] if len(target) > 10 else target
    if channel == "webhook":
        try:
            target = validate_webhook_url(target, settings=settings)
        except UnsafeUrlError as exc:
            return ChannelAttempt(
                channel=channel,
                recipient_user_ids=[user.id],
                target_summary=masked,
                ok=False,
                dry_run=bool(settings.wecom_dry_run),
                error=str(exc),
            )
    if settings.wecom_dry_run:
        return ChannelAttempt(
            channel=channel,
            recipient_user_ids=[user.id],
            target_summary=masked,
            ok=True,
            dry_run=True,
            response_payload={
                "dry_run": True,
                "channel": channel,
                "recipient": user.username,
                "title": title,
            },
        )

    def _post_json(endpoint: str, body: dict[str, Any]) -> dict[str, Any]:
        if http_client is not None:
            r = http_client.post(endpoint, json=body, timeout=10.0)
        else:
            with httpx.Client(timeout=10.0) as client:
                r = client.post(endpoint, json=body)
        r.raise_for_status()
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else {"raw": r.text}

    try:
        if channel == "wxpusher":
            if not target.startswith("SPT_") or not _SAFE_TOKEN_RE.match(target):
                raise RuntimeError(
                    "WxPusher 仅支持极简推送令牌（以 SPT_ 开头），请点击提醒通道旁的问号图标扫码获取"
                )
            wx_content = (
                f"{title}\n\n{markdown_body}".strip() if title else markdown_body.strip()
            )
            wx_content = (wx_content or "LawTeam-OS 提醒")[:40000]
            while len(wx_content.encode("utf-8")) > 60000:
                wx_content = wx_content[: int(len(wx_content) * 0.85)]
            wx_summary = (title or "LawTeam-OS 提醒")[:100]
            wx_url_field: dict[str, Any] = {"url": url[:1000]} if url else {}

            data = _post_json(
                "https://wxpusher.zjiecode.com/api/send/message/simple-push",
                {
                    "content": wx_content,
                    "summary": wx_summary,
                    "contentType": 3,
                    "spt": target,
                    **wx_url_field,
                },
            )

            if not isinstance(data, dict) or data.get("code") != 1000 or data.get("success") is not True:
                wx_code = data.get("code") if isinstance(data, dict) else None
                wx_msg = data.get("msg") if isinstance(data, dict) else None
                raise RuntimeError(f"WxPusher 推送失败 (code={wx_code}): {wx_msg or data}")

            items = data.get("data")
            if isinstance(items, list):
                failed_items = [
                    it
                    for it in items
                    if isinstance(it, dict) and it.get("code") not in (None, 1000)
                ]
                if failed_items:
                    reasons = "; ".join(
                        f"code={it.get('code')} {it.get('status') or ''}".strip()
                        for it in failed_items
                    )
                    raise RuntimeError(f"WxPusher 接收目标失败: {reasons}")
        elif channel == "pushplus":
            if not _SAFE_TOKEN_RE.match(target):
                raise RuntimeError("PushPlus Token 格式不正确")
            pp_content = markdown_body.strip() or title.strip() or "LawTeam-OS 提醒"
            if url and url not in pp_content:
                pp_content = f"{pp_content}\n\n[查看详情]({url})"
            data = _post_json(
                "https://www.pushplus.plus/send",
                {
                    "token": target,
                    "title": (title or "LawTeam-OS 提醒")[:100],
                    "content": pp_content[:20000],
                    "template": "markdown",
                },
            )
            code = data.get("code") if isinstance(data, dict) else None
            if code != 200:
                hint = _PUSHPLUS_ERROR_HINTS.get(code) if isinstance(code, int) else None
                raw_msg = data.get("msg") if isinstance(data, dict) else None
                detail = (
                    " / ".join(p for p in (hint, str(raw_msg) if raw_msg else None) if p)
                    or str(data)
                )
                raise RuntimeError(f"PushPlus 推送失败 (code={code}): {detail}")
        elif channel == "webhook":
            try:
                safe_target = validate_webhook_url(target, settings=settings)
            except UnsafeUrlError as exc:
                raise RuntimeError(str(exc)) from exc
            data = _post_json(
                safe_target,
                {
                    "title": title,
                    "content": markdown_body,
                    "markdown": f"### {title}\n{markdown_body}",
                    "recipient_username": user.username,
                    "recipient_name": user.full_name,
                    "url": url,
                },
            )
        else:
            raise RuntimeError(f"Unsupported notify_channel: {channel}")

        return ChannelAttempt(
            channel=channel,
            recipient_user_ids=[user.id],
            target_summary=masked,
            ok=True,
            dry_run=False,
            response_payload=data if isinstance(data, dict) else {"raw": str(data)},
        )
    except Exception as exc:
        return ChannelAttempt(
            channel=channel,
            recipient_user_ids=[user.id],
            target_summary=masked,
            ok=False,
            dry_run=False,
            error=str(exc),
        )


def dispatch_notification_to_users(
    *,
    users: list[User],
    title: str,
    markdown_body: str,
    textcard_url: Optional[str] = None,
    card_buttons: Optional[list[dict[str, str]]] = None,
    notification_ctx: Optional[NotificationContext] = None,
    treat_unconfigured_as_error: bool = False,
    settings: Optional[Settings] = None,
    http_client: Optional[httpx.Client] = None,
) -> DispatchResult:
    """Dispatch a reminder to recipients via their configured WeCom or personal WeChat channel."""
    cfg = settings or get_settings()
    if not users:
        return DispatchResult(
            ok=False,
            dry_run=cfg.wecom_dry_run,
            error_msg="No active recipient users resolved",
            summary="无有效接收人",
        )

    wecom_groups: dict[tuple[str, str, Optional[str]], tuple[list[int], list[str]]] = {}
    attempts: list[ChannelAttempt] = []
    errors: list[str] = []
    skipped_unconfigured_uids: list[int] = []

    for user in users:
        if user.id is None:
            continue
        channel, target = _resolve_user_target(user)
        if not target:
            if treat_unconfigured_as_error:
                err = f"用户 {user.full_name}({user.username}) 未配置 {channel} 推送目标"
                attempts.append(
                    ChannelAttempt(
                        channel=channel,
                        recipient_user_ids=[user.id],
                        target_summary="",
                        ok=False,
                        dry_run=cfg.wecom_dry_run,
                        error=err,
                    )
                )
                errors.append(err)
            else:
                skipped_unconfigured_uids.append(user.id)
            continue

        if notification_ctx is not None:
            u_title, u_body, u_url = render_notification_for_user(user, notification_ctx)
        else:
            u_title, u_body, u_url = title, markdown_body, textcard_url

        if channel == "wecom":
            group_key = (u_title, u_body, u_url)
            uids_list, targets_list = wecom_groups.setdefault(group_key, ([], []))
            uids_list.append(user.id)
            targets_list.append(target)
        else:
            res = _send_personal_channel(
                user=user,
                channel=channel,
                target=target,
                title=u_title,
                markdown_body=u_body,
                url=u_url,
                settings=cfg,
                http_client=http_client,
            )
            attempts.append(res)
            if not res.ok and res.error:
                errors.append(res.error)

    for (g_title, g_body, g_url), (g_uids, g_targets) in wecom_groups.items():
        wecom_res = _send_wecom_batch(
            user_ids=g_uids,
            wecom_userids=g_targets,
            title=g_title,
            markdown_body=g_body,
            textcard_url=g_url,
            card_buttons=card_buttons,
            settings=cfg,
            http_client=http_client,
        )
        attempts.append(wecom_res)
        if not wecom_res.ok and wecom_res.error:
            errors.append(wecom_res.error)

    any_ok = any(a.ok for a in attempts)
    all_ok = bool(attempts) and all(a.ok for a in attempts)
    succeeded_uids = sorted({uid for a in attempts if a.ok for uid in a.recipient_user_ids})
    failed_uids = sorted(
        {uid for a in attempts if not a.ok for uid in a.recipient_user_ids} - set(succeeded_uids)
    )
    skipped_unconfigured_uids = sorted(set(skipped_unconfigured_uids))
    if not attempts and skipped_unconfigured_uids and not treat_unconfigured_as_error:
        return DispatchResult(
            ok=True,
            dry_run=cfg.wecom_dry_run,
            attempts=[],
            succeeded_user_ids=[],
            failed_user_ids=[],
            skipped_unconfigured_user_ids=skipped_unconfigured_uids,
            error_msg=None,
            summary=f"[SKIPPED:unconfigured] {title} -> {len(skipped_unconfigured_uids)}人未配置推送目标",
        )

    channels_used = ",".join(sorted({a.channel for a in attempts}))
    mode_tag = "DRY-RUN" if cfg.wecom_dry_run else "LIVE"
    summary = f"[{mode_tag}:{channels_used}] {title} -> {len(users)}人"
    if cfg.wecom_dry_run:
        logger.info("Notification dry-run: %s | errors=%s", summary, errors or "none")

    return DispatchResult(
        ok=all_ok if any_ok else False,
        dry_run=cfg.wecom_dry_run,
        attempts=attempts,
        succeeded_user_ids=succeeded_uids,
        failed_user_ids=failed_uids,
        skipped_unconfigured_user_ids=skipped_unconfigured_uids,
        error_msg="; ".join(errors) if errors else None,
        summary=summary,
    )
