from __future__ import annotations

import secrets
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.config import get_settings
from app.core.seed import bootstrap_database
from app.database import engine
from app.main import app
from app.models.entities import (
    AuditLog,
    Case,
    CaseEvent,
    CaseMember,
    Deadline,
    DeadlineRule,
    Document,
    ScheduleItem,
    User,
)
from app.services import file_bridge


@pytest.fixture
def isolated_cases_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect CASES_ROOT to a temporary directory for filesystem tests."""
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CASES_ROOT", str(cases_dir))
    get_settings.cache_clear()
    yield cases_dir
    get_settings.cache_clear()


@pytest.fixture
def client(isolated_cases_root: Path) -> TestClient:
    with TestClient(app) as tc:
        yield tc


def _login(client: TestClient, username: str, password: str = "LawTeam@2026") -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def _cleanup_case(case_id: int) -> None:
    with Session(engine) as session:
        for model in (AuditLog, Deadline, ScheduleItem, Document, CaseEvent, CaseMember):
            rows = session.exec(select(model).where(model.case_id == case_id)).all()
            for r in rows:
                session.delete(r)
        case = session.get(Case, case_id)
        if case is not None:
            session.delete(case)
        session.commit()


def test_seed_idempotency_and_demo_users(client: TestClient):
    resp = client.get("/api/rules/stage-templates", headers=_login(client, "lead_lawyer"))
    assert resp.status_code == 200
    assert "criminal" in resp.json()["categories"]

    with Session(engine) as session:
        bootstrap_database(session)
        users = session.exec(select(User)).all()
        usernames = {u.username for u in users}
        assert {"partner_admin", "lead_lawyer", "legal_assistant"}.issubset(usernames)
        rules = session.exec(select(DeadlineRule)).all()
        assert len(rules) >= 34


def test_auth_me_and_profile_update(client: TestClient):
    headers = _login(client, "lead_lawyer")
    me_resp = client.get("/api/auth/me", headers=headers)
    assert me_resp.status_code == 200
    me = me_resp.json()
    assert me["username"] == "lead_lawyer"
    assert me["system_role"] == "lawyer"
    old_sms_token = me["sms_webhook_token"]

    patch_resp = client.patch(
        "/api/auth/me",
        headers=headers,
        json={"phone_last4": "7788", "rotate_sms_token": True},
    )
    assert patch_resp.status_code == 200
    updated = patch_resp.json()
    assert updated["phone_last4"] == "7788"
    assert updated["sms_webhook_token"] != old_sms_token


def test_rules_rbac_and_custom_crud(client: TestClient):
    lawyer_headers = _login(client, "lead_lawyer")
    admin_headers = _login(client, "partner_admin")

    # Lawyer cannot create custom rules
    forbidden = client.post(
        "/api/rules",
        headers=lawyer_headers,
        json={
            "rule_code": f"TEST_FORBIDDEN_{secrets.token_hex(3)}",
            "name": "测试禁用创建",
            "case_category": "civil",
            "trigger_event_type": "judgment_served",
            "duration_value": 10,
            "legal_basis": "test",
        },
    )
    assert forbidden.status_code == 403

    # Admin creates and edits a custom rule, then deletes it
    custom_code = f"CUSTOM_TEST_{secrets.token_hex(3).upper()}"
    created = client.post(
        "/api/rules",
        headers=admin_headers,
        json={
            "rule_code": custom_code,
            "name": "自定义保全续封提示",
            "case_category": "enforcement",
            "trigger_event_type": "seizure_executed",
            "duration_value": 12,
            "duration_unit": "months",
            "holiday_roll_mode": "calendar_exact",
            "legal_basis": "民诉法解释第485条",
            "risk_level": "critical",
            "default_offsets_days": [30, 15, 7, 1],
        },
    )
    assert created.status_code == 201, created.text
    rule_id = created.json()["id"]

    toggled = client.patch(
        f"/api/rules/{rule_id}",
        headers=admin_headers,
        json={"is_enabled": False},
    )
    assert toggled.status_code == 200
    assert toggled.json()["is_enabled"] is False

    # Cannot delete built-in rules
    builtin_rules = client.get("/api/rules", headers=admin_headers).json()
    builtin_id = next(r["id"] for r in builtin_rules if r["is_system_builtin"])
    del_builtin = client.delete(f"/api/rules/{builtin_id}", headers=admin_headers)
    assert del_builtin.status_code == 400

    # Can delete custom rules
    del_custom = client.delete(f"/api/rules/{rule_id}", headers=admin_headers)
    assert del_custom.status_code == 204


def test_case_visibility_rbac_and_file_bridge(client: TestClient, isolated_cases_root: Path):
    lawyer_headers = _login(client, "lead_lawyer")
    admin_headers = _login(client, "partner_admin")
    assistant_headers = _login(client, "legal_assistant")

    # 1. Lead lawyer creates a PRIVATE criminal case
    priv_resp = client.post(
        "/api/cases",
        headers=lawyer_headers,
        json={
            "case_title": "张三涉嫌非法经营案(私密)",
            "case_number": "(2026)粤0304刑初101号",
            "case_category": "criminal",
            "visibility": "private",
            "client_name": "张三",
            "custody_status": "在押",
            "custody_place": "深圳市福田区看守所",
            "crime_type": "一般犯罪",
            "trial_mode": "普通程序",
            "handling_agency": "福田区人民检察院",
        },
    )
    assert priv_resp.status_code == 201, priv_resp.text
    priv_id = priv_resp.json()["case"]["id"]
    priv_folder = priv_resp.json()["case"]["folder_rel_path"]

    try:
        # Verify 5 subfolders exist on disk
        case_dir = isolated_cases_root / priv_folder
        assert case_dir.is_dir()
        for sub in file_bridge.STANDARD_CASE_SUBFOLDERS:
            assert (case_dir / sub).is_dir()

        # Admin & assistant CANNOT see or open PRIVATE case
        assert client.get(f"/api/cases/{priv_id}", headers=admin_headers).status_code == 403
        assert client.get(f"/api/cases/{priv_id}", headers=assistant_headers).status_code == 403
        admin_case_ids = {c["id"] for c in client.get("/api/cases", headers=admin_headers).json()}
        assert priv_id not in admin_case_ids
    finally:
        _cleanup_case(priv_id)

    # 2. Lead lawyer creates a TEAM civil case
    team_resp = client.post(
        "/api/cases",
        headers=lawyer_headers,
        json={
            "case_title": "某科技公司买卖合同纠纷",
            "case_number": "(2026)粤0304民初888号",
            "case_category": "civil",
            "visibility": "team",
            "client_name": "某科技公司",
            "is_foreign_related": True,
        },
    )
    assert team_resp.status_code == 201, team_resp.text
    team_id = team_resp.json()["case"]["id"]

    try:
        # Admin can view TEAM case; unassigned assistant gets 403
        assert client.get(f"/api/cases/{team_id}", headers=admin_headers).status_code == 200
        assert client.get(f"/api/cases/{team_id}", headers=assistant_headers).status_code == 403

        # Assign legal_assistant to the TEAM case
        users = client.get("/api/users", headers=lawyer_headers).json()
        by_name = {u["username"]: u["id"] for u in users}
        assign = client.put(
            f"/api/cases/{team_id}/members",
            headers=lawyer_headers,
            json=[
                {"user_id": by_name["lead_lawyer"], "role_in_case": "lead"},
                {"user_id": by_name["legal_assistant"], "role_in_case": "co"},
            ],
        )
        assert assign.status_code == 200
        # Retired supervisor role must be rejected
        bad_assign = client.put(
            f"/api/cases/{team_id}/members",
            headers=lawyer_headers,
            json=[
                {"user_id": by_name["partner_admin"], "role_in_case": "supervisor"},
            ],
        )
        assert bad_assign.status_code == 422
        assert client.get(f"/api/cases/{team_id}", headers=assistant_headers).status_code == 200

        # Upload & collision-safe download inside subfolder
        up1 = client.post(
            f"/api/cases/{team_id}/files/upload",
            headers=assistant_headers,
            data={"subfolder": "01_司法与程序文书", "doc_subtype": "应诉通知书"},
            files={"file": ("notice.pdf", b"%PDF-1.4 sample-1", "application/pdf")},
        )
        assert up1.status_code == 201, up1.text
        up2 = client.post(
            f"/api/cases/{team_id}/files/upload",
            headers=assistant_headers,
            data={"subfolder": "01_司法与程序文书"},
            files={"file": ("notice.pdf", b"%PDF-1.4 sample-2", "application/pdf")},
        )
        assert up2.status_code == 201
        assert up2.json()["file_name"] == "notice (2).pdf"

        dl = client.get(
            f"/api/cases/{team_id}/files/download",
            headers=lawyer_headers,
            params={"rel_path": up1.json()["rel_file_path"]},
        )
        assert dl.status_code == 200
        assert dl.content == b"%PDF-1.4 sample-1"

        # Path traversal attempt must fail
        trav = client.get(
            f"/api/cases/{team_id}/files/download",
            headers=lawyer_headers,
            params={"rel_path": "../../etc/passwd"},
        )
        assert trav.status_code == 403

        # Stage progression & CaseEvent recording
        stage_upd = client.patch(
            f"/api/cases/{team_id}",
            headers=lawyer_headers,
            json={"current_stage": "举证答辩"},
        )
        assert stage_upd.status_code == 200
        assert stage_upd.json()["case"]["current_stage"] == "举证答辩"

        ev = client.post(
            f"/api/cases/{team_id}/events",
            headers=lawyer_headers,
            json={
                "event_type": "pleading_served",
                "event_date": "2026-11-17",
                "service_method": "electronic",
                "notes": "法院电子送达起诉状副本",
            },
        )
        assert ev.status_code == 201, ev.text
        assert ev.json()["event"]["event_type"] == "pleading_served"
    finally:
        _cleanup_case(team_id)


def test_file_bridge_security_guards(isolated_cases_root: Path):
    with pytest.raises(file_bridge.PathSecurityError):
        file_bridge.resolve_safe_path("../outside")
    with pytest.raises(file_bridge.PathSecurityError):
        file_bridge.resolve_safe_path("/tmp/abs")


def test_delete_case_single_and_rbac_cascade(client: TestClient, isolated_cases_root: Path):
    admin_headers = _login(client, "partner_admin")
    lawyer_headers = _login(client, "lead_lawyer")
    assistant_headers = _login(client, "legal_assistant")

    users = client.get("/api/users", headers=lawyer_headers).json()
    by_name = {u["username"]: u["id"] for u in users}

    # 1. Create a TEAM case with co-counsel, event/deadline, schedule, and uploaded file
    team_resp = client.post(
        "/api/cases",
        headers=lawyer_headers,
        json={
            "case_title": "待删除协同案件",
            "case_number": "(2026)沪01民初9001号",
            "case_category": "civil",
            "visibility": "team",
            "client_name": "测试甲公司",
            "members": [
                {"user_id": by_name["lead_lawyer"], "role_in_case": "lead"},
                {"user_id": by_name["legal_assistant"], "role_in_case": "co"},
            ],
        },
    )
    assert team_resp.status_code == 201, team_resp.text
    team_case = team_resp.json()["case"]
    team_id = team_case["id"]
    team_folder = isolated_cases_root / team_case["folder_rel_path"]
    assert team_folder.is_dir()

    # Create a PRIVATE case owned by lead_lawyer
    priv_resp = client.post(
        "/api/cases",
        headers=lawyer_headers,
        json={
            "case_title": "待删除私密案件",
            "case_category": "civil",
            "visibility": "private",
            "client_name": "私密当事人",
        },
    )
    assert priv_resp.status_code == 201, priv_resp.text
    priv_id = priv_resp.json()["case"]["id"]

    try:
        # Attach event (creates deadline), schedule, and file
        ev_resp = client.post(
            f"/api/cases/{team_id}/events",
            headers=lawyer_headers,
            json={
                "event_type": "pleading_served",
                "event_date": "2026-11-17",
                "service_method": "electronic",
            },
        )
        assert ev_resp.status_code == 201, ev_resp.text

        sched_resp = client.post(
            "/api/schedules",
            headers=lawyer_headers,
            json={
                "case_id": team_id,
                "category": "hearing",
                "title": "庭询谈话",
                "start_time": "2026-12-20T09:30:00+08:00",
                "end_time": "2026-12-20T11:00:00+08:00",
            },
        )
        assert sched_resp.status_code == 201, sched_resp.text

        up_resp = client.post(
            f"/api/cases/{team_id}/files/upload",
            headers=lawyer_headers,
            data={"subfolder": "01_司法与程序文书"},
            files={"file": ("sum.pdf", b"%PDF-1.4 delete-test", "application/pdf")},
        )
        assert up_resp.status_code == 201, up_resp.text

        # Seed deadline, schedule, and triage_alert ReminderDelivery rows linked to this case
        from datetime import datetime, timezone
        from app.models.entities import InboxTriageItem, ReminderDelivery, TriageStatus

        dl_id = ev_resp.json()["derived_deadlines"][0]["id"]
        sched_id = sched_resp.json()["id"]
        triage_id: int | None = None
        delivery_ids: list[int] = []
        with Session(engine) as s:
            tr = InboxTriageItem(
                owner_user_id=by_name["lead_lawyer"],
                matched_case_id=team_id,
                item_type="judicial_stage_and_doc",
                status=TriageStatus.CONFIRMED,
                extracted_payload={"doc_title_hint": "待删案件传票"},
            )
            s.add(tr)
            s.flush()
            assert tr.id is not None
            triage_id = tr.id
            now_utc = datetime.now(timezone.utc)
            for stype, sid in (
                ("deadline", dl_id),
                ("schedule", sched_id),
                ("triage_alert", triage_id),
            ):
                rd = ReminderDelivery(
                    idempotency_key=f"del_case_test:{team_id}:{stype}:{sid}",
                    source_type=stype,
                    source_id=sid,
                    recipient_user_ids=[by_name["lead_lawyer"]],
                    sent_user_ids=[by_name["lead_lawyer"]],
                    scheduled_at=now_utc,
                    sent_at=now_utc,
                    status="sent",
                )
                s.add(rd)
                s.flush()
                assert rd.id is not None
                delivery_ids.append(rd.id)
            s.commit()

        # Check can_manage flags in list
        asst_list = client.get("/api/cases", headers=assistant_headers).json()
        asst_item = next(c for c in asst_list if c["id"] == team_id)
        assert asst_item["can_manage"] is False

        lead_list = client.get("/api/cases", headers=lawyer_headers).json()
        lead_item = next(c for c in lead_list if c["id"] == team_id)
        assert lead_item["can_manage"] is True

        # Co-counsel cannot delete TEAM case
        assert client.delete(f"/api/cases/{team_id}", headers=assistant_headers).status_code == 403
        # Even ADMIN cannot delete another lawyer's PRIVATE case
        assert client.delete(f"/api/cases/{priv_id}", headers=admin_headers).status_code == 403

        # Lead lawyer deletes TEAM case -> succeeds and removes folder + child rows + ALL delivery rows
        del_resp = client.delete(f"/api/cases/{team_id}", headers=lawyer_headers)
        assert del_resp.status_code == 200, del_resp.text
        assert del_resp.json()["deleted_id"] == team_id
        assert client.get(f"/api/cases/{team_id}", headers=lawyer_headers).status_code == 404
        assert not team_folder.exists()
        with Session(engine) as s:
            remaining = s.exec(
                select(ReminderDelivery).where(ReminderDelivery.id.in_(delivery_ids))  # type: ignore[union-attr]
            ).all()
            assert remaining == []
            if triage_id is not None:
                tr_row = s.get(InboxTriageItem, triage_id)
                if tr_row is not None:
                    s.delete(tr_row)
                    s.commit()
    finally:
        _cleanup_case(team_id)
        _cleanup_case(priv_id)


def test_batch_delete_cases_atomic_rbac(client: TestClient, isolated_cases_root: Path):
    admin_headers = _login(client, "partner_admin")
    lawyer_headers = _login(client, "lead_lawyer")

    c1 = client.post(
        "/api/cases",
        headers=admin_headers,
        json={
            "case_title": "批量删测试一",
            "case_category": "civil",
            "visibility": "team",
            "client_name": "客户A",
        },
    ).json()["case"]
    c2 = client.post(
        "/api/cases",
        headers=admin_headers,
        json={
            "case_title": "批量删测试二",
            "case_category": "civil",
            "visibility": "team",
            "client_name": "客户B",
        },
    ).json()["case"]
    priv = client.post(
        "/api/cases",
        headers=lawyer_headers,
        json={
            "case_title": "律师私密案不可被管理员批删",
            "case_category": "civil",
            "visibility": "private",
            "client_name": "私密客户C",
        },
    ).json()["case"]

    try:
        # Admin tries to batch-delete [c1, priv]: must fail atomically with 403, leaving c1 intact!
        denied = client.post(
            "/api/cases/batch-delete",
            headers=admin_headers,
            json={"case_ids": [c1["id"], priv["id"]]},
        )
        assert denied.status_code == 403
        assert client.get(f"/api/cases/{c1['id']}", headers=admin_headers).status_code == 200

        # Admin batch-deletes [c1, c2, c1] (with duplicate ID) -> succeeds cleanly
        ok = client.post(
            "/api/cases/batch-delete",
            headers=admin_headers,
            json={"case_ids": [c1["id"], c2["id"], c1["id"]]},
        )
        assert ok.status_code == 200, ok.text
        data = ok.json()
        assert data["deleted_count"] == 2
        assert set(data["deleted_ids"]) == {c1["id"], c2["id"]}
        assert client.get(f"/api/cases/{c1['id']}", headers=admin_headers).status_code == 404
        assert client.get(f"/api/cases/{c2['id']}", headers=admin_headers).status_code == 404
        assert not (isolated_cases_root / c1["folder_rel_path"]).exists()
        assert not (isolated_cases_root / c2["folder_rel_path"]).exists()
    finally:
        _cleanup_case(c1["id"])
        _cleanup_case(c2["id"])
        _cleanup_case(priv["id"])
