from __future__ import annotations

from datetime import datetime, timezone
import secrets

from fastapi.testclient import TestClient
import pytest
from sqlmodel import Session, select

from app.config import get_settings
from app.core.security import create_triage_action_token
from app.database import engine
from app.models.entities import (
    AuditLog,
    Case,
    CaseEvent,
    CaseMember,
    Deadline,
    InboxTriageItem,
    ReminderDelivery,
    ScheduleItem,
    SmsInbound,
    User,
)
from app.services.sms_parser import parse_sms_regex, suggest_stage_for_event


def _login(client: TestClient, username: str) -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"username": username, "password": "LawTeam@2026"})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _cleanup(
    *,
    case_ids: list[int] | None = None,
    triage_ids: list[int] | None = None,
    sms_ids: list[int] | None = None,
    schedule_ids: list[int] | None = None,
) -> None:
    with Session(engine) as session:
        if triage_ids:
            for tid in triage_ids:
                for d in session.exec(
                    select(ReminderDelivery).where(
                        ReminderDelivery.source_type == "triage_alert",
                        ReminderDelivery.source_id == tid,
                    )
                ).all():
                    session.delete(d)
                item = session.get(InboxTriageItem, tid)
                if item is not None:
                    session.delete(item)
        if sms_ids:
            for sid in sms_ids:
                sms = session.get(SmsInbound, sid)
                if sms is not None:
                    session.delete(sms)
        if schedule_ids:
            for scid in schedule_ids:
                sc = session.get(ScheduleItem, scid)
                if sc is not None:
                    session.delete(sc)
        if case_ids:
            for cid in case_ids:
                for dl in session.exec(select(Deadline).where(Deadline.case_id == cid)).all():
                    session.delete(dl)
                for ev in session.exec(select(CaseEvent).where(CaseEvent.case_id == cid)).all():
                    session.delete(ev)
                for sc in session.exec(select(ScheduleItem).where(ScheduleItem.case_id == cid)).all():
                    session.delete(sc)
                for m in session.exec(select(CaseMember).where(CaseMember.case_id == cid)).all():
                    session.delete(m)
                for log in session.exec(select(AuditLog).where(AuditLog.case_id == cid)).all():
                    session.delete(log)
                c = session.get(Case, cid)
                if c is not None:
                    session.delete(c)
        session.commit()


def test_prod_jwt_secret_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.is_default_jwt_secret() is True
    finally:
        get_settings.cache_clear()


def test_wecom_callback_requires_token_and_rejects_plaintext(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WECOM_CALLBACK_TOKEN", "")
    monkeypatch.setenv("WECOM_ENCODING_AES_KEY", "")
    get_settings.cache_clear()
    try:
        resp_no_tok = client.post(
            "/api/webhooks/wecom/callback",
            content="<xml><FromUserName>zhang_partner</FromUserName><EventKey>triage:ignore:1</EventKey></xml>",
        )
        assert resp_no_tok.status_code == 503

        monkeypatch.setenv("WECOM_CALLBACK_TOKEN", "test-cb-token")
        monkeypatch.setenv("WECOM_ENCODING_AES_KEY", "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG")
        get_settings.cache_clear()
        from app.services.wecom_callback import compute_wecom_signature

        sig = compute_wecom_signature("test-cb-token", "1700000000", "nonce1", "")
        resp_plain = client.post(
            "/api/webhooks/wecom/callback",
            params={"msg_signature": sig, "timestamp": "1700000000", "nonce": "nonce1"},
            content="<xml><FromUserName>zhang_partner</FromUserName><EventKey>triage:ignore:1</EventKey></xml>",
        )
        assert resp_plain.status_code == 400
    finally:
        get_settings.cache_clear()


def test_private_case_isolation_and_rbac_hardening(client: TestClient) -> None:
    admin_headers = _login(client, "partner_admin")
    lawyer_headers = _login(client, "lead_lawyer")
    assist_headers = _login(client, "legal_assistant")

    case_ids: list[int] = []
    triage_ids: list[int] = []
    sms_ids: list[int] = []
    schedule_ids: list[int] = []

    try:
        # 1. Cannot add other members to PRIVATE case
        priv_bad = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": "私密案禁成员",
                "case_category": "civil",
                "visibility": "private",
                "client_name": "私密客户",
                "members": [{"user_id": 1, "role_in_case": "co"}],
            },
        )
        assert priv_bad.status_code == 400

        priv_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": "律师私密案件M1",
                "case_number": "（2026）沪01民初9911号",
                "case_category": "civil",
                "visibility": "private",
                "client_name": "保密委托人甲",
            },
        )
        assert priv_resp.status_code == 201
        priv_case_id = priv_resp.json()["case"]["id"]
        case_ids.append(priv_case_id)

        # 2. SMS matching lead_lawyer's PRIVATE case must NOT be visible to ADMIN in inbox
        lawyer_me = client.get("/api/auth/me", headers=lawyer_headers).json()
        with Session(engine) as session:
            u = session.get(User, lawyer_me["id"])
            assert u is not None
            webhook_tok = u.sms_webhook_token
        wh = client.post(
            f"/api/webhooks/sms/{webhook_tok}",
            json={
                "content": "【上海法院】请查收（2026）沪01民初9911号案件材料",
                "dedup_key": f"m1-priv-{secrets.token_hex(6)}",
            },
        )
        assert wh.status_code == 202
        triage_id = wh.json()["triage_id"]
        triage_ids.append(triage_id)
        sms_ids.append(wh.json()["sms_id"])

        admin_inbox = client.get("/api/inbox", headers=admin_headers)
        assert admin_inbox.status_code == 200
        assert all(item["id"] != triage_id for item in admin_inbox.json())

        admin_get_triage = client.get(
            f"/api/inbox/{triage_id}/files/download?rel_path=missing",
            headers=admin_headers,
        )
        assert admin_get_triage.status_code in (403, 404)

        # 3. Co-counsel cannot change TEAM case visibility or reopen triage
        team_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": "团队权限测试案",
                "case_category": "civil",
                "visibility": "team",
                "client_name": "团队客户",
                "members": [{"user_id": 3, "role_in_case": "co"}],
            },
        )
        assert team_resp.status_code == 201
        team_case_id = team_resp.json()["case"]["id"]
        case_ids.append(team_case_id)

        co_flip = client.patch(
            f"/api/cases/{team_case_id}",
            headers=assist_headers,
            json={"visibility": "private"},
        )
        assert co_flip.status_code == 403

        # 4. ADMIN cannot edit or delete lawyer's personal schedule (case_id=None)
        sched_resp = client.post(
            "/api/schedules",
            headers=lawyer_headers,
            json={
                "title": "律师私人行程",
                "category": "task",
                "start_time": "2026-11-25T10:00:00+08:00",
                "end_time": "2026-11-25T11:00:00+08:00",
            },
        )
        assert sched_resp.status_code == 201
        sched_id = sched_resp.json()["id"]
        schedule_ids.append(sched_id)

        assert (
            client.patch(
                f"/api/schedules/{sched_id}",
                headers=admin_headers,
                json={"title": "越权修改"},
            ).status_code
            == 403
        )
        assert (
            client.delete(
                f"/api/schedules/{sched_id}",
                headers=admin_headers,
            ).status_code
            == 403
        )

        # 5. Non-admin cannot see colleague notify_target; admin cannot demote self
        users_as_lawyer = client.get("/api/users", headers=lawyer_headers).json()
        admin_row = next(u for u in users_as_lawyer if u["username"] == "partner_admin")
        assert admin_row["notify_target"] is None

        admin_me = client.get("/api/auth/me", headers=admin_headers).json()
        demote_self = client.patch(
            f"/api/users/{admin_me['id']}",
            headers=admin_headers,
            json={"system_role": "lawyer"},
        )
        assert demote_self.status_code == 400

        # 6. Reopen invalidates prior quick-action links
        confirm_resp = client.post(
            f"/api/inbox/{triage_id}/confirm",
            headers=lawyer_headers,
            json={"case_id": priv_case_id},
        )
        assert confirm_resp.status_code == 200
        old_tok = create_triage_action_token(
            user_id=lawyer_me["id"], triage_id=triage_id, action="ignore", action_epoch=0
        )
        assert client.post(f"/api/inbox/{triage_id}/reopen", headers=lawyer_headers).status_code == 200
        replay = client.post(f"/api/webhooks/triage-action?token={old_tok}&format=json")
        assert replay.status_code == 409
    finally:
        _cleanup(
            case_ids=case_ids,
            triage_ids=triage_ids,
            sms_ids=sms_ids,
            schedule_ids=schedule_ids,
        )


def test_sms_parsing_foreign_ruling_and_rule_cleanup(client: TestClient) -> None:
    lawyer_headers = _login(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    case_ids: list[int] = []
    sms_ids: list[int] = []
    triage_ids: list[int] = []
    orig_secret: str | None = None

    try:
        # 1. Plain-text SMS containing multi-param URL must NOT trigger 422 form parser
        with Session(engine) as session:
            u = session.get(User, me["id"])
            assert u is not None
            webhook_tok = u.sms_webhook_token
            orig_secret = u.sms_webhook_secret
            u.sms_webhook_secret = "my-secret"
            session.add(u)
            session.commit()

        # Non-ASCII signature in JSON sign field returns 401 cleanly (never 500 TypeError)
        bad_sig = client.post(
            f"/api/webhooks/sms/{webhook_tok}",
            json={"content": "测试", "sign": "非ASCII签名"},
        )
        assert bad_sig.status_code == 401

        with Session(engine) as session:
            u = session.get(User, me["id"])
            assert u is not None
            u.sms_webhook_secret = None
            session.add(u)
            session.commit()

        plain_url_sms = client.post(
            f"/api/webhooks/sms/{webhook_tok}",
            content="【上海法院】请查阅 https://zxfw.court.gov.cn/zxfw/#/wssd?qdbh=1&sdbh=2&sdsin=3",
            headers={"Content-Type": "text/plain"},
        )
        assert plain_url_sms.status_code == 202
        triage_ids.append(plain_url_sms.json()["triage_id"])
        sms_ids.append(plain_url_sms.json()["sms_id"])

        # 2. Future hearing date in SMS body must NOT become event_date
        parsed_hearing = parse_sms_regex(
            "【上海一中院】案号（2026）沪01民终6604号，定于2026年12月20日上午9时开庭。",
            received_at=datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc),
        )
        assert parsed_hearing["event_date"] == "2026-11-18"

        # 3. Foreign civil ruling 30d + pruning obsolete deadlines when is_foreign_related toggles
        c_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": "涉外裁定联动案",
                "case_category": "civil",
                "procedure_subtype": "一审",
                "client_name": "海外公司",
                "is_foreign_related": True,
            },
        )
        assert c_resp.status_code == 201
        cid = c_resp.json()["case"]["id"]
        case_ids.append(cid)

        ev_resp = client.post(
            f"/api/cases/{cid}/events",
            headers=lawyer_headers,
            json={"event_type": "ruling_served", "event_date": "2026-08-03"},
        )
        assert ev_resp.status_code == 201
        dls = ev_resp.json()["derived_deadlines"]
        assert [d["rule_code"] for d in dls] == ["CIVIL_APPEAL_FOREIGN_RULING_30D"]

        # Toggle to domestic -> prunes 30d foreign rule and creates 10d domestic rule
        patch_resp = client.patch(
            f"/api/cases/{cid}",
            headers=lawyer_headers,
            json={"is_foreign_related": False},
        )
        assert patch_resp.status_code == 200
        after_codes = [d["rule_code"] for d in patch_resp.json()["deadlines"]]
        assert after_codes == ["CIVIL_APPEAL_RULING_10D"]

        # 4. Monotonic stage advancement respects procedure_subtype
        assert (
            suggest_stage_for_event(
                "civil",
                "hearing_scheduled",
                procedure_subtype="二审",
                current_stage="裁判生效",
            )
            is None
        )
        assert (
            suggest_stage_for_event(
                "civil",
                "hearing_scheduled",
                procedure_subtype="二审",
                current_stage="已立案",
            )
            == "开庭审理"
        )

        # 5. Criminal case without explicit crime_type defaults to 一般犯罪 and matches detention rules
        crim_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": "刑案默认类型测试",
                "case_category": "criminal",
                "client_name": "李某",
                "custody_status": "在押",
            },
        )
        assert crim_resp.status_code == 201
        crim_id = crim_resp.json()["case"]["id"]
        case_ids.append(crim_id)
        assert crim_resp.json()["case"]["crime_type"] == "一般犯罪"

        det_ev = client.post(
            f"/api/cases/{crim_id}/events",
            headers=lawyer_headers,
            json={"event_type": "detention_notified", "event_date": "2026-09-24"},
        )
        assert det_ev.status_code == 201
        det_codes = {d["rule_code"] for d in det_ev.json()["derived_deadlines"]}
        assert "CRIM_DETENTION_SUBMIT_ARREST_3D" in det_codes
        assert "CRIM_DETENTION_SUBMIT_ARREST_7D" in det_codes
    finally:
        with Session(engine) as session:
            u = session.get(User, me["id"])
            if u is not None:
                u.sms_webhook_secret = orig_secret
                session.add(u)
                session.commit()
        _cleanup(case_ids=case_ids, triage_ids=triage_ids, sms_ids=sms_ids)


def test_statutory_rules_sync_subtype_exclusion_and_new_rules(client: TestClient) -> None:
    lawyer_headers = _login(client, "lead_lawyer")
    case_ids: list[int] = []

    try:
        # 1. Foreign civil case: pleading_served derives 30d defense + 30d jurisdiction;
        # switching procedure_subtype to 二审 prunes jurisdiction objection while keeping defense
        civ_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": "涉外管辖异议与二审防误触测试",
                "case_category": "civil",
                "procedure_subtype": "一审",
                "client_name": "海外原告",
                "is_foreign_related": True,
            },
        )
        assert civ_resp.status_code == 201
        civ_id = civ_resp.json()["case"]["id"]
        case_ids.append(civ_id)

        pl_ev = client.post(
            f"/api/cases/{civ_id}/events",
            headers=lawyer_headers,
            json={"event_type": "pleading_served", "event_date": "2026-08-03"},
        )
        assert pl_ev.status_code == 201
        pl_codes = {d["rule_code"] for d in pl_ev.json()["derived_deadlines"]}
        assert pl_codes == {"CIVIL_DEFENSE_FOREIGN_30D", "CIVIL_JURISDICTION_FOREIGN_30D"}

        # Pre-litigation preservation 30d
        pre_ev = client.post(
            f"/api/cases/{civ_id}/events",
            headers=lawyer_headers,
            json={"event_type": "pre_litigation_preservation_done", "event_date": "2026-08-03"},
        )
        assert pre_ev.status_code == 201
        pre_dls = pre_ev.json()["derived_deadlines"]
        assert [d["rule_code"] for d in pre_dls] == ["CIVIL_PRE_LITIGATION_PRESERVATION_30D"]
        assert pre_dls[0]["due_date"] == "2026-09-02"

        # First-instance judgment derives 30d foreign appeal
        jg_ev = client.post(
            f"/api/cases/{civ_id}/events",
            headers=lawyer_headers,
            json={"event_type": "judgment_served", "event_date": "2026-08-03"},
        )
        assert jg_ev.status_code == 201
        assert [d["rule_code"] for d in jg_ev.json()["derived_deadlines"]] == [
            "CIVIL_APPEAL_FOREIGN_30D"
        ]

        # Switching to 二审 prunes both jurisdiction objection and first-instance appeal
        to_second = client.patch(
            f"/api/cases/{civ_id}",
            headers=lawyer_headers,
            json={"procedure_subtype": "二审"},
        )
        assert to_second.status_code == 200
        after_codes = {d["rule_code"] for d in to_second.json()["deadlines"]}
        assert "CIVIL_DEFENSE_FOREIGN_30D" in after_codes
        assert "CIVIL_PRE_LITIGATION_PRESERVATION_30D" in after_codes
        assert "CIVIL_JURISDICTION_FOREIGN_30D" not in after_codes
        assert "CIVIL_APPEAL_FOREIGN_30D" not in after_codes

        # 2. Criminal: residential surveillance 6m + second-instance judgment no appeal
        crim_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": "监视居住与刑二审防误触",
                "case_category": "criminal",
                "procedure_subtype": "侦查",
                "client_name": "王某",
                "custody_status": "监视居住",
            },
        )
        assert crim_resp.status_code == 201
        crim_id = crim_resp.json()["case"]["id"]
        case_ids.append(crim_id)

        rs_ev = client.post(
            f"/api/cases/{crim_id}/events",
            headers=lawyer_headers,
            json={"event_type": "residential_surveillance_granted", "event_date": "2026-03-01"},
        )
        assert rs_ev.status_code == 201
        rs_dls = rs_ev.json()["derived_deadlines"]
        assert [d["rule_code"] for d in rs_dls] == ["CRIM_RESIDENTIAL_SURVEILLANCE_6M"]
        assert rs_dls[0]["due_date"] == "2026-09-01"

        # Even if subtype stayed 侦查, first-instance judgment still derives 10d appeal (no false negative)
        crim_jg = client.post(
            f"/api/cases/{crim_id}/events",
            headers=lawyer_headers,
            json={"event_type": "judgment_served", "event_date": "2026-08-03"},
        )
        assert crim_jg.status_code == 201
        assert [d["rule_code"] for d in crim_jg.json()["derived_deadlines"]] == [
            "CRIM_APPEAL_JUDGMENT_10D"
        ]

        # Switching to 刑事二审 prunes appeal deadline
        crim_2nd = client.patch(
            f"/api/cases/{crim_id}",
            headers=lawyer_headers,
            json={"procedure_subtype": "刑事二审"},
        )
        assert crim_2nd.status_code == 200
        assert "CRIM_APPEAL_JUDGMENT_10D" not in {
            d["rule_code"] for d in crim_2nd.json()["deadlines"]
        }

        # 3. Administrative: retrial 6m + execution 2y + 行政复议 blocks 15d defendant evidence
        adm_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": "行政再审与强执测试",
                "case_category": "administrative",
                "procedure_subtype": "行政复议",
                "client_name": "行政相对人",
            },
        )
        assert adm_resp.status_code == 201
        adm_id = adm_resp.json()["case"]["id"]
        case_ids.append(adm_id)

        adm_pl = client.post(
            f"/api/cases/{adm_id}/events",
            headers=lawyer_headers,
            json={"event_type": "pleading_served", "event_date": "2026-08-03"},
        )
        assert adm_pl.status_code == 201
        assert adm_pl.json()["derived_deadlines"] == []

        adm_eff = client.post(
            f"/api/cases/{adm_id}/events",
            headers=lawyer_headers,
            json={"event_type": "judgment_effective", "event_date": "2026-03-02"},
        )
        assert adm_eff.status_code == 201
        assert [d["rule_code"] for d in adm_eff.json()["derived_deadlines"]] == ["ADMIN_RETRIAL_6M"]

        adm_exp = client.post(
            f"/api/cases/{adm_id}/events",
            headers=lawyer_headers,
            json={"event_type": "performance_expired", "event_date": "2026-03-02"},
        )
        assert adm_exp.status_code == 201
        assert [d["rule_code"] for d in adm_exp.json()["derived_deadlines"]] == [
            "ADMIN_EXECUTION_2Y"
        ]

        # 4. Commercial arbitration: execution 2y
        arb_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": "商事仲裁强执期测试",
                "case_category": "commercial_arb",
                "client_name": "仲裁申请人",
            },
        )
        assert arb_resp.status_code == 201
        arb_id = arb_resp.json()["case"]["id"]
        case_ids.append(arb_id)

        arb_exp = client.post(
            f"/api/cases/{arb_id}/events",
            headers=lawyer_headers,
            json={"event_type": "performance_expired", "event_date": "2026-03-02"},
        )
        assert arb_exp.status_code == 201
        assert [d["rule_code"] for d in arb_exp.json()["derived_deadlines"]] == ["ARB_EXECUTION_2Y"]

        # 5. Enforcement notice supports authority_specified_days override
        enf_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": "执行通知指定天数测试",
                "case_category": "enforcement",
                "client_name": "申请执行人",
            },
        )
        assert enf_resp.status_code == 201
        enf_id = enf_resp.json()["case"]["id"]
        case_ids.append(enf_id)

        enf_ev = client.post(
            f"/api/cases/{enf_id}/events",
            headers=lawyer_headers,
            json={
                "event_type": "enforcement_notice_served",
                "event_date": "2026-08-03",
                "authority_specified_days": 5,
            },
        )
        assert enf_ev.status_code == 201
        enf_dls = enf_ev.json()["derived_deadlines"]
        assert [d["rule_code"] for d in enf_dls] == ["ENF_NOTICE_REPORT_PROPERTY_10D"]
        # 2026-08-03 + 5 days = 2026-08-08 (Saturday) -> rolls to 2026-08-10 (Monday)
        assert enf_dls[0]["raw_due_date"] == "2026-08-08"
        assert enf_dls[0]["due_date"] == "2026-08-10"
    finally:
        _cleanup(case_ids=case_ids)
