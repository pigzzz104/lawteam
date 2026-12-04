from __future__ import annotations

import json
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.config import Settings
from app.database import engine
from app.models.entities import (
    CaseMemberRole,
    InboxTriageItem,
    NotifyTargetType,
    ReminderDelivery,
    RiskLevel,
    TriageStatus,
    User,
)
from app.services.reminder_scheduler import evaluate_due_reminders, push_manual_fetch_alert
from app.services.wecom_notifier import clear_wecom_token_cache, dispatch_notification_to_users
from tests.test_phase1 import _cleanup_case, _login

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _cleanup_deliveries_for_sources(source_type: str, source_ids: list[int]) -> None:
    if not source_ids:
        return
    with Session(engine) as session:
        rows = session.exec(
            select(ReminderDelivery).where(
                ReminderDelivery.source_type == source_type,
                ReminderDelivery.source_id.in_(source_ids),  # type: ignore[union-attr]
            )
        ).all()
        for r in rows:
            session.delete(r)
        session.commit()


def _cleanup_triage(triage_ids: list[int]) -> None:
    if not triage_ids:
        return
    _cleanup_deliveries_for_sources("triage_alert", triage_ids)
    with Session(engine) as session:
        rows = session.exec(
            select(InboxTriageItem).where(InboxTriageItem.id.in_(triage_ids))  # type: ignore[union-attr]
        ).all()
        for r in rows:
            session.delete(r)
        session.commit()


def _create_team_case(client: TestClient, headers: dict[str, str], members: list[dict]) -> int:
    resp = client.post(
        "/api/cases",
        headers=headers,
        json={
            "case_title": "Phase4 提醒引擎测试案",
            "case_number": "(2026)沪01民初9999号",
            "case_category": "civil",
            "procedure_subtype": "一审",
            "client_name": "测试委托人",
            "visibility": "team",
            "members": members,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["case"]["id"]


def test_multi_channel_wechat_and_wecom_dispatch(client: TestClient):
    """Verify dry-run and live HTTP dispatch for WeCom + personal WeChat gateways."""
    lawyer_headers = _login(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    orig_channel = me["notify_channel"]
    orig_targets = dict(me.get("notify_targets") or {})
    orig_wecom = me["wecom_userid"]

    try:
        # 1) Removed channel 'serverchan' must be rejected
        bad_patch = client.patch(
            "/api/auth/me",
            headers=lawyer_headers,
            json={"notify_channel": "serverchan", "notify_target": "SCT123456DEMOKEY"},
        )
        assert bad_patch.status_code == 400, bad_patch.text

        # 2) Configure PushPlus then WxPusher separately and verify tokens do not overwrite each other
        patch = client.patch(
            "/api/auth/me",
            headers=lawyer_headers,
            json={"notify_channel": "pushplus", "notify_target": "PP123456DEMOKEY"},
        )
        assert patch.status_code == 200, patch.text
        assert patch.json()["notify_channel"] == "pushplus"
        assert patch.json()["notify_targets"].get("pushplus") == "PP123456DEMOKEY"

        patch_wxp = client.patch(
            "/api/auth/me",
            headers=lawyer_headers,
            json={
                "notify_channel": "wxpusher",
                "notify_targets": {"wxpusher": "SPT_SEPARATE_999"},
            },
        )
        assert patch_wxp.status_code == 200, patch_wxp.text
        assert patch_wxp.json()["notify_channel"] == "wxpusher"
        assert patch_wxp.json()["notify_target"] == "SPT_SEPARATE_999"
        assert patch_wxp.json()["notify_targets"].get("pushplus") == "PP123456DEMOKEY"
        assert patch_wxp.json()["notify_targets"].get("wxpusher") == "SPT_SEPARATE_999"

        # Switching back to pushplus restores pushplus token without needing resend
        patch_back = client.patch(
            "/api/auth/me",
            headers=lawyer_headers,
            json={"notify_channel": "pushplus"},
        )
        assert patch_back.status_code == 200, patch_back.text
        assert patch_back.json()["notify_target"] == "PP123456DEMOKEY"

        test_resp = client.post("/api/reminders/test-push", headers=lawyer_headers)
        assert test_resp.status_code == 200, test_resp.text
        body = test_resp.json()
        assert body["ok"] is True
        assert body["dry_run"] is True
        assert body["channel"] == "pushplus"
        assert body["attempts"][0]["target_summary"].startswith("PP12")

        # 3) Live HTTP dispatch across all 4 channels via MockTransport
        captured_calls: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8")) if request.content else {}
            captured_calls.append((str(request.url), payload))
            url = str(request.url)
            if "gettoken" in url:
                return httpx.Response(200, json={"errcode": 0, "errmsg": "ok", "access_token": "tok_live_123", "expires_in": 7200})
            if "message/send" in url:
                return httpx.Response(200, json={"errcode": 0, "errmsg": "ok", "msgid": "msg_1"})
            if "wxpusher.zjiecode.com" in url:
                return httpx.Response(200, json={"code": 1000, "success": True, "msg": "处理成功"})
            if "pushplus.plus" in url:
                return httpx.Response(200, json={"code": 200, "msg": "请求成功"})
            if "hooks.example.com" in url:
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(404)

        clear_wecom_token_cache()
        live_settings = Settings(
            wecom_corp_id="ww123",
            wecom_agent_id="100001",
            wecom_secret="sec_abc",
            wecom_dry_run=False,
        )
        mock_users = [
            User(id=1, username="u_wecom", full_name="企微律师", hashed_password="x", wecom_userid="zhang_wc", notify_channel="wecom"),
            User(id=3, username="u_wxp", full_name="WxPusher律师", hashed_password="x", notify_channel="wxpusher", notify_target="SPT_abc123"),
            User(id=4, username="u_pp", full_name="PushPlus律师", hashed_password="x", notify_channel="pushplus", notify_target="pp_tok_888"),
            User(id=5, username="u_wh", full_name="Webhook律师", hashed_password="x", notify_channel="webhook", notify_target="https://hooks.example.com/notify"),
        ]
        with httpx.Client(transport=httpx.MockTransport(handler)) as hc:
            res = dispatch_notification_to_users(
                users=mock_users,
                title="开庭提醒",
                markdown_body="明天上午9点开庭",
                settings=live_settings,
                http_client=hc,
            )
            assert res.ok is True
            assert res.dry_run is False
            assert len(res.attempts) == 4

            # Call a second time to verify WeCom access_token caching avoids second gettoken call
            captured_calls.clear()
            res2 = dispatch_notification_to_users(
                users=[mock_users[0]],
                title="二次缓存验证",
                markdown_body="验证 token cache",
                settings=live_settings,
                http_client=hc,
            )
            assert res2.ok is True
            assert not any("gettoken" in url for url, _ in captured_calls)
            assert any("message/send" in url for url, _ in captured_calls)

            # Verify PushPlus attaches link url and rejects non-200 or non-JSON responses
            pp_user = mock_users[2]
            pp_captured: list[dict] = []

            def pp_ok_handler(request: httpx.Request) -> httpx.Response:
                pp_captured.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"code": 200, "msg": "请求成功", "data": "seq_001"})

            with httpx.Client(transport=httpx.MockTransport(pp_ok_handler)) as pp_hc:
                pp_res = dispatch_notification_to_users(
                    users=[pp_user],
                    title="送达提醒",
                    markdown_body="请及时查看开庭传票",
                    textcard_url="https://lawteam.example.com/cases/1",
                    settings=live_settings,
                    http_client=pp_hc,
                )
                assert pp_res.ok is True
                assert pp_captured[0]["template"] == "markdown"
                assert "[查看详情](https://lawteam.example.com/cases/1)" in pp_captured[0]["content"]

            def pp_err_handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, json={"code": 903, "msg": "无效的用户令牌"})

            with httpx.Client(transport=httpx.MockTransport(pp_err_handler)) as pp_hc:
                pp_fail = dispatch_notification_to_users(
                    users=[pp_user],
                    title="失败校验",
                    markdown_body="正文",
                    settings=live_settings,
                    http_client=pp_hc,
                )
                assert pp_fail.ok is False
                assert pp_fail.error_msg and "903" in pp_fail.error_msg

            def pp_html_handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, text="<html>Bad Gateway</html>", headers={"content-type": "text/html"})

            with httpx.Client(transport=httpx.MockTransport(pp_html_handler)) as pp_hc:
                pp_html_fail = dispatch_notification_to_users(
                    users=[pp_user],
                    title="非JSON校验",
                    markdown_body="正文",
                    settings=live_settings,
                    http_client=pp_hc,
                )
                assert pp_html_fail.ok is False
                assert pp_html_fail.error_msg and "code=None" in pp_html_fail.error_msg

            # Verify WxPusher SPT simple-push, rejection of non-SPT format, and error response handling
            wxp_calls: list[tuple[str, dict]] = []

            def wxp_spt_handler(request: httpx.Request) -> httpx.Response:
                wxp_calls.append((str(request.url), json.loads(request.content.decode("utf-8"))))
                return httpx.Response(200, json={"code": 1000, "msg": "处理成功", "data": "ok", "success": True})

            with httpx.Client(transport=httpx.MockTransport(wxp_spt_handler)) as wxp_hc:
                spt_res = dispatch_notification_to_users(
                    users=[mock_users[1]],
                    title="极简推送测试",
                    markdown_body="正文内容",
                    textcard_url="https://lawteam.example.com/cases/2",
                    settings=live_settings,
                    http_client=wxp_hc,
                )
                assert spt_res.ok is True
                assert wxp_calls[0][0].endswith("/api/send/message/simple-push")
                assert wxp_calls[0][1]["spt"] == "SPT_abc123"
                assert wxp_calls[0][1]["contentType"] == 3
                assert wxp_calls[0][1]["url"] == "https://lawteam.example.com/cases/2"

            # Legacy standard UID / AT:UID format must be rejected with SPT guidance
            legacy_wxp_user = User(
                id=32,
                username="u_wxp_legacy",
                full_name="旧格式律师",
                hashed_password="x",
                notify_channel="wxpusher",
                notify_target="UID_abc123",
            )
            legacy_res = dispatch_notification_to_users(
                users=[legacy_wxp_user],
                title="非SPT校验",
                markdown_body="正文",
                settings=live_settings,
            )
            assert legacy_res.ok is False
            assert legacy_res.error_msg and "SPT_" in legacy_res.error_msg

            # Outer code=1000 with per-item failure must still be caught
            def wxp_item_err_handler(request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={
                        "code": 1000,
                        "msg": "处理成功",
                        "success": True,
                        "data": [{"code": 1002, "status": "spt无效或已失效"}],
                    },
                )

            with httpx.Client(transport=httpx.MockTransport(wxp_item_err_handler)) as wxp_hc:
                item_err_res = dispatch_notification_to_users(
                    users=[mock_users[1]],
                    title="无效SPT校验",
                    markdown_body="正文",
                    settings=live_settings,
                    http_client=wxp_hc,
                )
                assert item_err_res.ok is False
                assert item_err_res.error_msg and "1002" in item_err_res.error_msg
    finally:
        client.patch(
            "/api/auth/me",
            headers=lawyer_headers,
            json={
                "notify_channel": orig_channel,
                "wecom_userid": orig_wecom,
                "notify_targets": {
                    "wecom": orig_targets.get("wecom"),
                    "wxpusher": orig_targets.get("wxpusher"),
                    "pushplus": orig_targets.get("pushplus"),
                    "webhook": orig_targets.get("webhook"),
                },
            },
        )


def test_notify_target_modes_and_idempotency(client: TestClient):
    """Test SELF, CUSTOM_USERS, CASE_TEAM notification targeting and idempotency."""
    lawyer_headers = _login(client, "lead_lawyer")
    users = {u["username"]: u["id"] for u in client.get("/api/users", headers=lawyer_headers).json()}
    lead_id = users["lead_lawyer"]
    assist_id = users["legal_assistant"]
    admin_id = users["partner_admin"]

    with Session(engine) as session:
        orig_user_channels: dict[int, tuple[str, str | None]] = {}
        for uid in (lead_id, assist_id, admin_id):
            u = session.get(User, uid)
            assert u is not None
            orig_user_channels[uid] = (u.notify_channel, u.notify_target)
            u.notify_channel = "wecom"
            if not u.wecom_userid:
                u.wecom_userid = u.username
            session.add(u)
        session.commit()

    case_id = _create_team_case(
        client,
        lawyer_headers,
        [
            {"user_id": lead_id, "role_in_case": CaseMemberRole.LEAD.value},
            {"user_id": assist_id, "role_in_case": CaseMemberRole.CO_COUNSEL.value},
        ],
    )
    due = date(2026, 12, 20)
    dl_ids: list[int] = []
    try:
        # 1) CASE_TEAM deadline with offsets [3, 1]
        r_team = client.post(
            "/api/deadlines",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "title": "上诉期届满",
                "due_date": due.isoformat(),
                "risk_level": RiskLevel.CRITICAL.value,
                "notify_target_type": NotifyTargetType.CASE_TEAM.value,
                "reminder_offsets_days": [3, 1],
            },
        )
        assert r_team.status_code == 201, r_team.text
        dl_team_id = r_team.json()["id"]
        dl_ids.append(dl_team_id)

        # 2) SELF deadline (offset 3)
        r_self = client.post(
            "/api/deadlines",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "title": "个人自设草稿校对",
                "due_date": due.isoformat(),
                "risk_level": RiskLevel.LOW.value,
                "notify_target_type": NotifyTargetType.SELF.value,
                "reminder_offsets_days": [3],
            },
        )
        assert r_self.status_code == 201, r_self.text
        dl_self_id = r_self.json()["id"]
        dl_ids.append(dl_self_id)

        # 3) CUSTOM_USERS deadline (offset 3 -> only legal_assistant)
        r_custom = client.post(
            "/api/deadlines",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "title": "助理寄送材料",
                "due_date": due.isoformat(),
                "risk_level": RiskLevel.HIGH.value,
                "notify_target_type": NotifyTargetType.CUSTOM_USERS.value,
                "custom_notify_user_ids": [assist_id],
                "reminder_offsets_days": [3],
            },
        )
        assert r_custom.status_code == 201, r_custom.text
        dl_custom_id = r_custom.json()["id"]
        dl_ids.append(dl_custom_id)

        # Sweep at T-3 09:05 Shanghai: CASE_TEAM delivers to case team only
        t_minus_3 = datetime(2026, 12, 17, 9, 5, tzinfo=SHANGHAI_TZ)
        with Session(engine) as session:
            s1 = evaluate_due_reminders(session, now=t_minus_3)
            assert s1.sent_count == 3

            # Verify idempotency: running again at same timestamp does not double-send
            s1_repeat = evaluate_due_reminders(session, now=t_minus_3)
            assert s1_repeat.sent_count == 0
            assert s1_repeat.already_processed_count >= 3

            deliv_team_3 = session.exec(
                select(ReminderDelivery).where(
                    ReminderDelivery.idempotency_key == f"deadline:{dl_team_id}:offset:3:{due.isoformat()}"
                )
            ).first()
            assert deliv_team_3 is not None
            assert set(deliv_team_3.recipient_user_ids) == {lead_id, assist_id}
            assert admin_id not in deliv_team_3.recipient_user_ids

            deliv_self_3 = session.exec(
                select(ReminderDelivery).where(
                    ReminderDelivery.idempotency_key == f"deadline:{dl_self_id}:offset:3:{due.isoformat()}"
                )
            ).first()
            assert deliv_self_3 is not None
            assert deliv_self_3.recipient_user_ids == [lead_id]

            deliv_custom_3 = session.exec(
                select(ReminderDelivery).where(
                    ReminderDelivery.idempotency_key == f"deadline:{dl_custom_id}:offset:3:{due.isoformat()}"
                )
            ).first()
            assert deliv_custom_3 is not None
            assert deliv_custom_3.recipient_user_ids == [assist_id]

        # Sweep at T-1 09:05 Shanghai: CASE_TEAM still notifies case team without supervisor escalation
        t_minus_1 = datetime(2026, 12, 19, 9, 5, tzinfo=SHANGHAI_TZ)
        with Session(engine) as session:
            s2 = evaluate_due_reminders(session, now=t_minus_1)
            assert s2.sent_count == 1
            deliv_team_1 = session.exec(
                select(ReminderDelivery).where(
                    ReminderDelivery.idempotency_key == f"deadline:{dl_team_id}:offset:1:{due.isoformat()}"
                )
            ).first()
            assert deliv_team_1 is not None
            assert set(deliv_team_1.recipient_user_ids) == {lead_id, assist_id}
    finally:
        _cleanup_deliveries_for_sources("deadline", dl_ids)
        _cleanup_case(case_id)
        with Session(engine) as session:
            for uid, (ch, tgt) in orig_user_channels.items():
                u = session.get(User, uid)
                if u is not None:
                    u.notify_channel = ch
                    u.notify_target = tgt
                    session.add(u)
            session.commit()


def test_personal_custom_alerts_completed_skip_and_schedule_reminders(client: TestClient):
    """Test personal_custom_alerts, skipped_completed ledger, ScheduleItem offsets, and RBAC deliveries."""
    lawyer_headers = _login(client, "lead_lawyer")
    assist_headers = _login(client, "legal_assistant")
    admin_headers = _login(client, "partner_admin")
    users = {u["username"]: u["id"] for u in client.get("/api/users", headers=lawyer_headers).json()}
    lead_id = users["lead_lawyer"]
    assist_id = users["legal_assistant"]

    case_id = _create_team_case(
        client,
        lawyer_headers,
        [
            {"user_id": lead_id, "role_in_case": CaseMemberRole.LEAD.value},
            {"user_id": assist_id, "role_in_case": CaseMemberRole.CO_COUNSEL.value},
        ],
    )
    due = date(2026, 12, 25)
    dl_ids: list[int] = []
    sched_ids: list[int] = []
    try:
        # Active deadline + personal custom alert by legal_assistant
        r_active = client.post(
            "/api/deadlines",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "title": "举证期限届满",
                "due_date": due.isoformat(),
                "risk_level": RiskLevel.CRITICAL.value,
                "reminder_offsets_days": [],
            },
        )
        assert r_active.status_code == 201
        dl_active_id = r_active.json()["id"]
        dl_ids.append(dl_active_id)

        fire_at = datetime(2026, 12, 21, 20, 0, tzinfo=SHANGHAI_TZ)
        p_resp = client.post(
            f"/api/reminders/deadlines/{dl_active_id}/personal-alerts",
            headers=assist_headers,
            json={"fire_at": fire_at.isoformat()},
        )
        assert p_resp.status_code == 200, p_resp.text
        assert len(p_resp.json()["personal_custom_alerts"]) == 1

        # Completed deadline at offset 0 -> must record skipped_completed instead of sending
        r_done = client.post(
            "/api/deadlines",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "title": "已缴纳诉讼费",
                "due_date": date(2026, 12, 21).isoformat(),
                "risk_level": RiskLevel.HIGH.value,
                "reminder_offsets_days": [0],
            },
        )
        assert r_done.status_code == 201
        dl_done_id = r_done.json()["id"]
        dl_ids.append(dl_done_id)
        client.patch(f"/api/deadlines/{dl_done_id}", headers=lawyer_headers, json={"is_completed": True})

        # ScheduleItem starting at 2026-12-21 21:30 Shanghai with 120-min reminder (fires at 19:30)
        sched_start = datetime(2026, 12, 21, 21, 30, tzinfo=SHANGHAI_TZ)
        sched_end = datetime(2026, 12, 21, 22, 30, tzinfo=SHANGHAI_TZ)
        r_sched = client.post(
            "/api/schedules",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "category": "hearing",
                "title": "夜间庭前辅导",
                "start_time": sched_start.isoformat(),
                "end_time": sched_end.isoformat(),
                "location": "会议室A",
                "notify_target_type": NotifyTargetType.CASE_TEAM.value,
                "reminder_offsets_minutes": [120],
            },
        )
        assert r_sched.status_code == 201, r_sched.text
        sched_id = r_sched.json()["id"]
        sched_ids.append(sched_id)

        sweep_now = datetime(2026, 12, 21, 20, 5, tzinfo=SHANGHAI_TZ)
        with Session(engine) as session:
            summary = evaluate_due_reminders(session, now=sweep_now)
            assert summary.sent_count == 2  # personal alert + schedule 120m
            assert summary.skipped_completed_count == 1  # completed deadline

            dl_personal = session.exec(
                select(ReminderDelivery).where(
                    ReminderDelivery.source_type == "deadline",
                    ReminderDelivery.source_id == dl_active_id,
                )
            ).first()
            assert dl_personal is not None
            assert dl_personal.status == "sent"
            assert dl_personal.recipient_user_ids == [assist_id]

            dl_skipped = session.exec(
                select(ReminderDelivery).where(
                    ReminderDelivery.source_type == "deadline",
                    ReminderDelivery.source_id == dl_done_id,
                )
            ).first()
            assert dl_skipped is not None
            assert dl_skipped.status == "skipped_completed"
            assert dl_skipped.sent_at is None

        # Verify RBAC on GET /api/reminders/deliveries & POST /api/reminders/run-once
        admin_delivs = client.get("/api/reminders/deliveries", headers=admin_headers)
        assert admin_delivs.status_code == 200
        assert len(admin_delivs.json()) >= 3

        assist_delivs = client.get("/api/reminders/deliveries", headers=assist_headers)
        assert assist_delivs.status_code == 200
        assert any(d["source_id"] == dl_active_id for d in assist_delivs.json())

        run_once_forbidden = client.post("/api/reminders/run-once", headers=lawyer_headers)
        assert run_once_forbidden.status_code == 403

        run_once = client.post("/api/reminders/run-once", headers=admin_headers)
        assert run_once.status_code == 200
        assert "sent_count" in run_once.json()
    finally:
        _cleanup_deliveries_for_sources("deadline", dl_ids)
        _cleanup_deliveries_for_sources("schedule", sched_ids)
        _cleanup_case(case_id)


def test_manual_fetch_required_alert_push(client: TestClient):
    """Test immediate push_manual_fetch_alert and idempotency for MANUAL_FETCH_REQUIRED triage items."""
    lawyer_headers = _login(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    triage_ids: list[int] = []
    try:
        with Session(engine) as session:
            item = InboxTriageItem(
                owner_user_id=me["id"],
                item_type="judicial_stage_and_doc",
                status=TriageStatus.MANUAL_FETCH_REQUIRED,
                extracted_payload={
                    "agency": "上海市浦东新区人民法院",
                    "case_number": "(2026)沪0115民初555号",
                    "court_links": ["https://zxfw.court.gov.cn/demo"],
                },
                error_or_manual_reason="需输入手机号后4位验证码",
            )
            session.add(item)
            session.commit()
            session.refresh(item)
            assert item.id is not None
            triage_ids.append(item.id)

            res1 = push_manual_fetch_alert(session, item)
            assert res1.sent_count == 1

            # Second sweep must be idempotent
            res2 = evaluate_due_reminders(session, now=datetime.now(timezone.utc))
            assert f"triage_manual:{item.id}" not in res2.delivery_keys

            ledger = session.exec(
                select(ReminderDelivery).where(ReminderDelivery.idempotency_key == f"triage_manual:{item.id}")
            ).first()
            assert ledger is not None
            assert ledger.status == "sent"
            assert ledger.recipient_user_ids == [me["id"]]
    finally:
        _cleanup_triage(triage_ids)


def test_custom_deadline_notify_time_and_early_personal_schedule_offset(client: TestClient):
    """Verify user-configured deadline_notify_time (HH:MM) and personal schedule offsets firing earlier than item offsets."""
    lawyer_headers = _login(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    lead_id = me["id"]
    orig_time = me.get("deadline_notify_time", "09:00")
    orig_sched_offsets = list(me.get("default_schedule_offsets_minutes") or [])

    case_id = _create_team_case(
        client,
        lawyer_headers,
        [{"user_id": lead_id, "role_in_case": CaseMemberRole.LEAD.value}],
    )
    dl_ids: list[int] = []
    sched_ids: list[int] = []
    try:
        # Invalid HH:MM must be rejected
        bad = client.patch("/api/auth/me", headers=lawyer_headers, json={"deadline_notify_time": "25:99"})
        assert bad.status_code == 400

        # Set custom deadline notify time 14:30 and personal schedule offset 1440m (1 day)
        ok = client.patch(
            "/api/auth/me",
            headers=lawyer_headers,
            json={
                "deadline_notify_time": "14:30",
                "default_schedule_offsets_minutes": [1440, 45],
            },
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["deadline_notify_time"] == "14:30"
        assert ok.json()["default_schedule_offsets_minutes"] == [1440, 45]

        # Deadline due 2026-12-25 with offset [0] -> should NOT fire at 09:05, MUST fire at 14:35
        r_dl = client.post(
            "/api/deadlines",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "title": "自定义触发时间测试期限",
                "due_date": "2026-12-25",
                "risk_level": RiskLevel.HIGH.value,
                "notify_target_type": NotifyTargetType.SELF.value,
                "reminder_offsets_days": [0],
            },
        )
        assert r_dl.status_code == 201, r_dl.text
        dl_id = r_dl.json()["id"]
        dl_ids.append(dl_id)

        # Schedule on 2026-12-26 10:00 with item offset [120] only -> personal extra 1440m MUST fire at 2026-12-25 10:05
        r_sched = client.post(
            "/api/schedules",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "category": "hearing",
                "title": "提前一天个人偏好测试",
                "start_time": "2026-12-26T10:00:00+08:00",
                "end_time": "2026-12-26T11:00:00+08:00",
                "notify_target_type": NotifyTargetType.SELF.value,
                "reminder_offsets_minutes": [120],
            },
        )
        assert r_sched.status_code == 201, r_sched.text
        sched_id = r_sched.json()["id"]
        sched_ids.append(sched_id)

        # Calendar events endpoint must include reminder offsets for both deadlines and schedules
        cal = client.get(
            "/api/calendar/events",
            headers=lawyer_headers,
            params={"scope": "my", "start": "2026-12-24", "end": "2026-12-27"},
        )
        assert cal.status_code == 200
        cal_items = cal.json()["items"]
        cal_dl = next(i for i in cal_items if i["id"] == f"deadline-{dl_id}")
        cal_sc = next(i for i in cal_items if i["id"] == f"schedule-{sched_id}")
        assert cal_dl["reminder_offsets_days"] == [0]
        assert cal_sc["reminder_offsets_minutes"] == [120]

        with Session(engine) as session:
            # At 09:05: custom 14:30 deadline must NOT fire yet
            s_morning = evaluate_due_reminders(
                session, now=datetime(2026, 12, 25, 9, 5, tzinfo=SHANGHAI_TZ)
            )
            assert not any(k.startswith(f"deadline:{dl_id}:") for k in s_morning.delivery_keys)

            # At 10:05: item's own 120m hasn't passed and personal default [1440] must NOT stack unexpectedly
            s_ten = evaluate_due_reminders(
                session, now=datetime(2026, 12, 25, 10, 5, tzinfo=SHANGHAI_TZ)
            )
            assert not any(k.startswith(f"schedule_pref:{sched_id}:") for k in s_ten.delivery_keys)
            assert not any(k.startswith(f"schedule:{sched_id}:") for k in s_ten.delivery_keys)

            # At 14:35: custom 14:30 deadline MUST fire now
            s_afternoon = evaluate_due_reminders(
                session, now=datetime(2026, 12, 25, 14, 35, tzinfo=SHANGHAI_TZ)
            )
            assert any(k.startswith(f"deadline:{dl_id}:offset:0:2026-12-25:1430") for k in s_afternoon.delivery_keys)

            # At 2026-12-26 08:05: schedule's own 120m offset fires cleanly
            s_sched = evaluate_due_reminders(
                session, now=datetime(2026, 12, 26, 8, 5, tzinfo=SHANGHAI_TZ)
            )
            assert any(k.startswith(f"schedule:{sched_id}:min:120:") for k in s_sched.delivery_keys)
    finally:
        _cleanup_deliveries_for_sources("deadline", dl_ids)
        _cleanup_deliveries_for_sources("schedule", sched_ids)
        _cleanup_case(case_id)
        client.patch(
            "/api/auth/me",
            headers=lawyer_headers,
            json={
                "deadline_notify_time": orig_time,
                "default_schedule_offsets_minutes": orig_sched_offsets,
            },
        )


def test_unified_reminder_rules_with_day_clock_and_schedule_exact_alerts(client: TestClient):
    """Verify unified day+at_time rules on both deadlines and schedules, plus per-user schedule exact alerts."""
    lawyer_headers = _login(client, "lead_lawyer")
    assist_headers = _login(client, "legal_assistant")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    assist = client.get("/api/auth/me", headers=assist_headers).json()
    lead_id = me["id"]
    assist_id = assist["id"]
    orig_rules = list(me.get("default_reminder_rules") or [])
    orig_time = me.get("deadline_notify_time", "09:00")

    case_id = _create_team_case(
        client,
        lawyer_headers,
        [
            {"user_id": lead_id, "role_in_case": CaseMemberRole.LEAD.value},
            {"user_id": assist_id, "role_in_case": CaseMemberRole.CO_COUNSEL.value},
        ],
    )
    dl_ids: list[int] = []
    sched_ids: list[int] = []
    try:
        # 1) Save unified default_reminder_rules mixing day+clock and sub-day minute rule
        pref_resp = client.patch(
            "/api/auth/me",
            headers=lawyer_headers,
            json={
                "default_reminder_rules": [
                    {"unit": "day", "value": 1, "at_time": "08:30"},
                    {"unit": "minute", "value": 45},
                ]
            },
        )
        assert pref_resp.status_code == 200, pref_resp.text
        assert len(pref_resp.json()["default_reminder_rules"]) == 2

        # 2) Schedule on 2026-12-28 14:30 with day+clock rule (1 day before at 09:00) + exact alert (12-27 18:00)
        r_sched = client.post(
            "/api/schedules",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "category": "hearing",
                "title": "统一规则开庭测试",
                "start_time": "2026-12-28T14:30:00+08:00",
                "end_time": "2026-12-28T16:00:00+08:00",
                "notify_target_type": NotifyTargetType.CASE_TEAM.value,
                "reminder_rules": [
                    {"unit": "day", "value": 1, "at_time": "09:00"},
                    {"unit": "minute", "value": 30},
                ],
                "personal_custom_alerts": [
                    {"user_id": lead_id, "fire_at": "2026-12-27T18:00:00+08:00"}
                ],
            },
        )
        assert r_sched.status_code == 201, r_sched.text
        sched_id = r_sched.json()["id"]
        sched_ids.append(sched_id)

        # Assistant adds own exact alert via endpoint; lawyer updating own alerts must NOT overwrite assistant's alert
        p_assist = client.post(
            f"/api/reminders/schedules/{sched_id}/personal-alerts",
            headers=assist_headers,
            json={"fire_at": "2026-12-27T19:00:00+08:00"},
        )
        assert p_assist.status_code == 200, p_assist.text
        assert len(p_assist.json()["personal_custom_alerts"]) == 2

        p_lawyer_edit = client.patch(
            f"/api/schedules/{sched_id}",
            headers=lawyer_headers,
            json={
                "personal_custom_alerts": [
                    {"user_id": lead_id, "fire_at": "2026-12-27T18:15:00+08:00"}
                ]
            },
        )
        assert p_lawyer_edit.status_code == 200, p_lawyer_edit.text
        saved_alerts = p_lawyer_edit.json()["personal_custom_alerts"]
        assert any(a["user_id"] == assist_id for a in saved_alerts)
        assert any(a["user_id"] == lead_id and "18:15" in a["fire_at"] for a in saved_alerts)

        # 3) Deadline with two different explicit clocks (1 day before at 18:00, due day at 08:30)
        r_dl = client.post(
            "/api/deadlines",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "title": "双钟点期限测试",
                "due_date": "2026-12-29",
                "risk_level": RiskLevel.CRITICAL.value,
                "notify_target_type": NotifyTargetType.SELF.value,
                "reminder_rules": [
                    {"unit": "day", "value": 1, "at_time": "18:00"},
                    {"unit": "day", "value": 0, "at_time": "08:30"},
                ],
            },
        )
        assert r_dl.status_code == 201, r_dl.text
        dl_id = r_dl.json()["id"]
        dl_ids.append(dl_id)

        with Session(engine) as session:
            # At 2026-12-27 09:05: schedule's "1 day before at 09:00" fires (even though start is 14:30!),
            # and user's personal default "08:30" does NOT double-fire on top of the explicit rule.
            s1 = evaluate_due_reminders(
                session, now=datetime(2026, 12, 27, 9, 5, tzinfo=SHANGHAI_TZ)
            )
            assert any(k.startswith(f"schedule:{sched_id}:day:1:0900:") for k in s1.delivery_keys)
            assert not any(k.startswith(f"schedule_pref:{sched_id}:") for k in s1.delivery_keys)

            # At 2026-12-27 18:20: lawyer's schedule exact alert (18:15) fires
            s2 = evaluate_due_reminders(
                session, now=datetime(2026, 12, 27, 18, 20, tzinfo=SHANGHAI_TZ)
            )
            assert any(k.startswith(f"schedule_personal:{sched_id}:u{lead_id}:") for k in s2.delivery_keys)

            # At 2026-12-28 18:05: deadline's "1 day before at 18:00" fires
            s3 = evaluate_due_reminders(
                session, now=datetime(2026, 12, 28, 18, 5, tzinfo=SHANGHAI_TZ)
            )
            assert any(k.startswith(f"deadline:{dl_id}:offset:1:2026-12-29:1800") for k in s3.delivery_keys)

            # At 2026-12-29 08:35: deadline's "due day at 08:30" fires
            s4 = evaluate_due_reminders(
                session, now=datetime(2026, 12, 29, 8, 35, tzinfo=SHANGHAI_TZ)
            )
            assert any(k.startswith(f"deadline:{dl_id}:offset:0:2026-12-29:0830") for k in s4.delivery_keys)
    finally:
        _cleanup_deliveries_for_sources("deadline", dl_ids)
        _cleanup_deliveries_for_sources("schedule", sched_ids)
        _cleanup_case(case_id)
        client.patch(
            "/api/auth/me",
            headers=lawyer_headers,
            json={
                "default_reminder_rules": orig_rules,
                "deadline_notify_time": orig_time,
            },
        )


def test_notify_preferences_overdue_stale_guards_daily_digest_and_custom_format(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify event toggles, overdue alerts, stale-alarm guards, daily digest, Chinese schedule labels, and custom message formats."""
    from app.services import notify_formatter, reminder_scheduler

    lawyer_headers = _login(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    lead_id = me["id"]
    orig_prefs = me.get("notify_preferences") or {}

    case_id = _create_team_case(
        client,
        lawyer_headers,
        [{"user_id": lead_id, "role_in_case": CaseMemberRole.LEAD.value}],
    )
    dl_ids: list[int] = []
    sched_ids: list[int] = []
    try:
        # 1) Configure custom message format + enable daily digest at 08:30 + disable schedule_reminder
        pref_resp = client.patch(
            "/api/auth/me",
            headers=lawyer_headers,
            json={
                "notify_preferences": {
                    "events": {
                        "deadline_reminder": True,
                        "deadline_overdue": True,
                        "schedule_reminder": False,
                        "personal_alert": True,
                        "triage_manual_fetch": True,
                        "triage_pending_confirm": True,
                        "triage_auto_archived": True,
                    },
                    "daily_digest_enabled": True,
                    "daily_digest_time": "08:30",
                    "message_format": {
                        "style": "custom",
                        "title_prefix": "锦天律所",
                        "include_case_info": True,
                        "include_detail_link": False,
                        "custom_title_template": "【类型】|【标题】",
                        "custom_body_template": "案件=【案件】\n时间=【时间】\n说明=【说明】",
                    },
                }
            },
        )
        assert pref_resp.status_code == 200, pref_resp.text
        saved_prefs = pref_resp.json()["notify_preferences"]
        assert saved_prefs["daily_digest_enabled"] is True
        assert saved_prefs["events"]["schedule_reminder"] is False
        assert saved_prefs["message_format"]["title_prefix"] == "锦天律所"

        # Verify custom format rendering directly
        with Session(engine) as session:
            lead_user = session.get(User, lead_id)
            assert lead_user is not None
            sample_ctx = notify_formatter.build_sample_notification_context("http://example.com/cal")
            r_title, r_body, r_url = notify_formatter.render_notification_for_user(lead_user, sample_ctx)
            assert r_title == "锦天律所 测试通知|一审判决上诉期届满"
            assert "案件=张某诉某科技公司买卖合同纠纷案" in r_body
            assert r_url is None  # include_detail_link=False

        # 2) Create CRITICAL deadline due 2027-01-10 (with muted reminder_rules=[], plus stale & fresh personal alerts)
        r_dl = client.post(
            "/api/deadlines",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "title": "关键举证期限",
                "due_date": "2027-01-10",
                "risk_level": RiskLevel.CRITICAL.value,
                "notify_target_type": NotifyTargetType.SELF.value,
                "reminder_rules": [],
                "personal_custom_alerts": [
                    {"user_id": lead_id, "fire_at": "2027-01-08T08:00:00+08:00"}
                ],
            },
        )
        assert r_dl.status_code == 201, r_dl.text
        dl_id = r_dl.json()["id"]
        dl_ids.append(dl_id)

        # 3) Create schedule on 2027-01-11 10:00 (category="hearing")
        r_sched = client.post(
            "/api/schedules",
            headers=lawyer_headers,
            json={
                "case_id": case_id,
                "category": "hearing",
                "title": "二审开庭审理",
                "start_time": "2027-01-11T10:00:00+08:00",
                "end_time": "2027-01-11T11:30:00+08:00",
                "notify_target_type": NotifyTargetType.SELF.value,
                "reminder_rules": [{"unit": "minute", "value": 30}],
            },
        )
        assert r_sched.status_code == 201, r_sched.text
        sched_id = r_sched.json()["id"]
        sched_ids.append(sched_id)

        captured_bodies: list[str] = []
        orig_dispatch = reminder_scheduler.dispatch_notification_to_users

        def _spy_dispatch(**kwargs):  # type: ignore[no-untyped-def]
            ctx = kwargs.get("notification_ctx")
            if ctx is not None:
                captured_bodies.append(ctx.detail_text + "\n" + "\n".join(ctx.extra_lines))
            else:
                captured_bodies.append(str(kwargs.get("markdown_body", "")))
            return orig_dispatch(**kwargs)

        monkeypatch.setattr(reminder_scheduler, "dispatch_notification_to_users", _spy_dispatch)

        with Session(engine) as session:
            # Stale personal alert (>2h past 08:00 -> at 11:00) must NOT fire
            s_stale = evaluate_due_reminders(
                session, now=datetime(2027, 1, 8, 11, 0, tzinfo=SHANGHAI_TZ)
            )
            assert not any(k.startswith(f"deadline_personal:{dl_id}:") for k in s_stale.delivery_keys)

            # On due day 2027-01-10 09:05: muted deadline (reminder_rules=[]) must NOT fire deadline reminder
            s_due = evaluate_due_reminders(
                session, now=datetime(2027, 1, 10, 9, 5, tzinfo=SHANGHAI_TZ)
            )
            assert not any(k.startswith(f"deadline:{dl_id}:offset:") for k in s_due.delivery_keys)

            # Next day 2027-01-11 08:35: daily digest fires (contains overdue deadline & today's hearing in Chinese!)
            s_digest = evaluate_due_reminders(
                session, now=datetime(2027, 1, 11, 8, 35, tzinfo=SHANGHAI_TZ)
            )
            assert f"daily_digest:u{lead_id}:2027-01-11" in s_digest.delivery_keys
            assert any("开庭/听证" in b and "关键举证期限" in b for b in captured_bodies)

            # Next day 2027-01-11 09:05: CRITICAL overdue alert fires!
            s_overdue = evaluate_due_reminders(
                session, now=datetime(2027, 1, 11, 9, 5, tzinfo=SHANGHAI_TZ)
            )
            assert f"deadline_overdue:{dl_id}:u{lead_id}:2027-01-10" in s_overdue.delivery_keys

            # At 2027-01-11 09:35 (30m before schedule): user disabled schedule_reminder -> must NOT fire
            s_sched_off = evaluate_due_reminders(
                session, now=datetime(2027, 1, 11, 9, 35, tzinfo=SHANGHAI_TZ)
            )
            assert not any(k.startswith(f"schedule:{sched_id}:") for k in s_sched_off.delivery_keys)

            # Re-enable schedule_reminder and sweep AFTER schedule started >15 min ago (10:25) -> stale guard skips!
            lead_user = session.get(User, lead_id)
            assert lead_user is not None
            updated_p = dict(lead_user.notify_preferences or {})
            updated_events = dict(updated_p.get("events") or {})
            updated_events["schedule_reminder"] = True
            updated_p["events"] = updated_events
            lead_user.notify_preferences = updated_p
            session.add(lead_user)
            session.commit()

            s_sched_stale = evaluate_due_reminders(
                session, now=datetime(2027, 1, 11, 10, 25, tzinfo=SHANGHAI_TZ)
            )
            assert not any(k.startswith(f"schedule:{sched_id}:") for k in s_sched_stale.delivery_keys)
    finally:
        _cleanup_deliveries_for_sources("deadline", dl_ids)
        _cleanup_deliveries_for_sources("schedule", sched_ids)
        _cleanup_deliveries_for_sources("daily_digest", [lead_id])
        _cleanup_case(case_id)
        client.patch(
            "/api/auth/me",
            headers=lawyer_headers,
            json={"notify_preferences": orig_prefs},
        )
