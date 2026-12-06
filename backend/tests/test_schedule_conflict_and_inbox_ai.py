"""Phase 2 integration tests: deterministic ±2h calendar conflicts, inbox ai_enrichment, and adopt-ai."""

from __future__ import annotations

import io
import secrets
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import Session, select

from app.core.security import hash_password
from app.database import engine
from app.models.entities import (
    AuditLog,
    Case,
    CaseCategory,
    CaseMember,
    CaseMemberRole,
    CaseVisibility,
    Deadline,
    HolidayRollMode,
    InboxTriageItem,
    ScheduleItem,
    SystemRole,
    TriageStatus,
    User,
)
from app.services import file_bridge


def _make_pdf_bytes() -> bytes:
    img = Image.new("RGB", (240, 160), color="white")
    buf = io.BytesIO()
    img.save(buf, format="PDF")
    return buf.getvalue()


def _create_user(session: Session, *, role: SystemRole, prefix: str) -> tuple[int, str, str]:
    suffix = secrets.token_hex(4)
    username = f"p2_{prefix}_{suffix}"
    password = "TestPassword@2026"
    u = User(
        username=username,
        full_name=f"阶段2_{prefix}_{suffix}",
        hashed_password=hash_password(password),
        system_role=role,
        is_active=True,
    )
    session.add(u)
    session.commit()
    session.refresh(u)
    assert u.id is not None
    return u.id, username, password


def _login_headers(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _create_case(
    session: Session,
    *,
    owner_id: int,
    title: str,
    visibility: CaseVisibility = CaseVisibility.TEAM,
    case_number: Optional[str] = None,
) -> int:
    existing_paths = {p for p in session.exec(select(Case.folder_rel_path)).all() if p}
    folder_rel = file_bridge.build_case_folder_rel_path(
        case_number=case_number,
        client_name=f"{title}_客户",
        case_title=title,
        existing_paths=existing_paths,
    )
    file_bridge.ensure_case_directories(folder_rel)
    c = Case(
        case_title=title,
        case_number=case_number,
        case_category=CaseCategory.CIVIL,
        procedure_subtype="一审",
        current_stage="起诉立案",
        visibility=visibility,
        owner_id=owner_id,
        client_name=f"{title}_客户",
        folder_rel_path=folder_rel,
    )
    session.add(c)
    session.flush()
    assert c.id is not None
    session.add(CaseMember(case_id=c.id, user_id=owner_id, role_in_case=CaseMemberRole.LEAD))
    session.commit()
    return c.id


# ---------------------------------------------------------------------------
# 1. Calendar API ±2h Deterministic Conflicts & Strict PRIVATE Isolation
# ---------------------------------------------------------------------------
def test_calendar_api_deterministic_conflicts_and_private_isolation(
    client: TestClient, isolated_cases_root: Path
) -> None:
    with Session(engine) as s:
        admin_id, admin_un, admin_pw = _create_user(s, role=SystemRole.ADMIN, prefix="cal_adm")
        law_id, law_un, law_pw = _create_user(s, role=SystemRole.LAWYER, prefix="cal_law")
        team_case_id = _create_case(s, owner_id=law_id, title="团队撞期测试案", visibility=CaseVisibility.TEAM)
        priv_case_id = _create_case(s, owner_id=law_id, title="私密撞期隔离案", visibility=CaseVisibility.PRIVATE)

    admin_hdr = _auth_headers(client, admin_un, admin_pw)
    law_hdr = _auth_headers(client, law_un, law_pw)

    # Lawyer creates a PRIVATE case schedule and a personal schedule at 2026-10-12 09:00-10:00
    r_priv = client.post(
        "/api/schedules",
        json={
            "case_id": priv_case_id,
            "category": "hearing",
            "title": "私密案听证会",
            "start_time": "2026-10-12T09:00:00+08:00",
            "end_time": "2026-10-12T10:00:00+08:00",
        },
        headers=law_hdr,
    )
    assert r_priv.status_code == 201, r_priv.text
    priv_sched_id = r_priv.json()["id"]

    r_pers = client.post(
        "/api/schedules",
        json={
            "case_id": None,
            "category": "meeting",
            "title": "律师私人密谈",
            "start_time": "2026-10-12T09:30:00+08:00",
            "end_time": "2026-10-12T10:30:00+08:00",
        },
        headers=law_hdr,
    )
    assert r_pers.status_code == 201, r_pers.text
    pers_sched_id = r_pers.json()["id"]
    # Lawyer sees overlap with their own private case schedule
    assert any(c["schedule_id"] == priv_sched_id and c["overlap_type"] == "overlap" for c in r_pers.json()["conflicts"])

    # Admin creates a TEAM case schedule at 11:00-12:00 (within ±2h of lawyer's private/personal schedules)
    r_adm1 = client.post(
        "/api/schedules",
        json={
            "case_id": team_case_id,
            "category": "hearing",
            "title": "团队案上午开庭",
            "start_time": "2026-10-12T11:00:00+08:00",
            "end_time": "2026-10-12T12:00:00+08:00",
        },
        headers=admin_hdr,
    )
    assert r_adm1.status_code == 201, r_adm1.text
    adm1_id = r_adm1.json()["id"]
    # ADMIN must NEVER see lawyer's PRIVATE case schedule or personal schedule in conflicts!
    adm1_conflict_ids = {c["schedule_id"] for c in r_adm1.json()["conflicts"]}
    assert priv_sched_id not in adm1_conflict_ids
    assert pers_sched_id not in adm1_conflict_ids

    # Admin creates second TEAM schedule 60 mins later (13:00-14:00) -> deterministic nearby conflict!
    r_adm2 = client.post(
        "/api/schedules",
        json={
            "case_id": team_case_id,
            "category": "meeting",
            "title": "团队案下午调解",
            "start_time": "2026-10-12T13:00:00+08:00",
            "end_time": "2026-10-12T14:00:00+08:00",
        },
        headers=admin_hdr,
    )
    assert r_adm2.status_code == 201, r_adm2.text
    adm2_id = r_adm2.json()["id"]
    adm2_conflicts = r_adm2.json()["conflicts"]
    assert any(
        c["schedule_id"] == adm1_id
        and c["overlap_type"] == "nearby"
        and c["gap_minutes"] == 60
        for c in adm2_conflicts
    )
    assert all(c["schedule_id"] not in (priv_sched_id, pers_sched_id) for c in adm2_conflicts)

    # GET /api/calendar/events exposes per-item deterministic conflicts (with PRIVATE isolation)
    cal_resp = client.get(
        "/api/calendar/events",
        params={"scope": "team", "start": "2026-10-12", "end": "2026-10-12"},
        headers=admin_hdr,
    )
    assert cal_resp.status_code == 200, cal_resp.text
    cal_items = cal_resp.json()["items"]
    adm2_cal_item = next(it for it in cal_items if it["id"] == f"schedule-{adm2_id}")
    assert any(c["schedule_id"] == adm1_id and c["gap_minutes"] == 60 for c in adm2_cal_item["conflicts"])
    assert all(c["schedule_id"] not in (priv_sched_id, pers_sched_id) for c in adm2_cal_item["conflicts"])

    # GET /api/schedules exposes conflicts too
    list_resp = client.get("/api/schedules", params={"case_id": team_case_id}, headers=admin_hdr)
    assert list_resp.status_code == 200
    adm2_list_item = next(it for it in list_resp.json() if it["id"] == adm2_id)
    assert any(c["schedule_id"] == adm1_id for c in adm2_list_item["conflicts"])

    # PATCH /api/schedules moving adm2 to 16:00-17:00 (gap = 4h > 2h) clears the conflict
    patch_resp = client.patch(
        f"/api/schedules/{adm2_id}",
        json={
            "start_time": "2026-10-12T16:00:00+08:00",
            "end_time": "2026-10-12T17:00:00+08:00",
        },
        headers=admin_hdr,
    )
    assert patch_resp.status_code == 200
    assert all(c["schedule_id"] != adm1_id for c in patch_resp.json()["conflicts"])


def _auth_headers(client: TestClient, username: str, password: str) -> dict[str, str]:
    return _login_headers(client, username, password)


# ---------------------------------------------------------------------------
# 2. Inbox ai_enrichment Serialization, PRIVATE Filtering & All 4 adopt-ai Actions
# ---------------------------------------------------------------------------
def test_inbox_ai_enrichment_and_adopt_ai_all_four_actions(
    client: TestClient, isolated_cases_root: Path
) -> None:
    with Session(engine) as s:
        admin_id, admin_un, admin_pw = _create_user(s, role=SystemRole.ADMIN, prefix="ib_adm")
        law_id, law_un, law_pw = _create_user(s, role=SystemRole.LAWYER, prefix="ib_law")
        other_id, other_un, other_pw = _create_user(s, role=SystemRole.LAWYER, prefix="ib_oth")

        team_case_id = _create_case(
            s,
            owner_id=law_id,
            title="智能采纳合同案",
            visibility=CaseVisibility.TEAM,
            case_number="(2026)粤01民初777号",
        )
        other_priv_case_id = _create_case(
            s,
            owner_id=other_id,
            title="他人绝密候选案",
            visibility=CaseVisibility.PRIVATE,
            case_number="(2026)粤01刑初666号",
        )

        # Schedule on team_case for apply_reschedule
        sched = ScheduleItem(
            case_id=team_case_id,
            owner_id=law_id,
            category="hearing",
            title="原定一审开庭",
            start_time=datetime(2026, 11, 5, 1, 30, tzinfo=timezone.utc),
            end_time=datetime(2026, 11, 5, 3, 0, tzinfo=timezone.utc),
            location="第二法庭",
        )
        s.add(sched)
        # Personal schedule owned by other lawyer (must be blocked for reschedule even by ADMIN)
        other_pers_sched = ScheduleItem(
            case_id=None,
            owner_id=other_id,
            category="meeting",
            title="他人私人日程",
            start_time=datetime(2026, 11, 6, 1, 0, tzinfo=timezone.utc),
            end_time=datetime(2026, 11, 6, 2, 0, tzinfo=timezone.utc),
        )
        s.add(other_pers_sched)

        # Existing manual override deadline on team_case (must NEVER be overwritten!)
        locked_dl = Deadline(
            case_id=team_case_id,
            rule_code="CUSTOM",
            title="人工锁定提交质证意见",
            base_date=date(2026, 4, 21),
            raw_due_date=date(2026, 5, 10),
            due_date=date(2026, 5, 10),
            holiday_roll_mode=HolidayRollMode.CALENDAR_EXACT,
            is_manual_override=True,
            override_by=law_id,
            override_reason="律师手工锁定期限",
        )
        s.add(locked_dl)
        s.flush()
        assert sched.id is not None and other_pers_sched.id is not None and locked_dl.id is not None
        sched_id = sched.id
        other_pers_sched_id = other_pers_sched.id
        locked_dl_id = locked_dl.id

        _, staged_rel = file_bridge.save_staged_triage_file(
            f"p2_{secrets.token_hex(4)}", "改期通知书.pdf", _make_pdf_bytes()
        )

        # Triage item with rich ai_enrichment covering all 4 adoptable suggestion types
        ai_payload = {
            "status": "completed",
            "model_id": "claude-sonnet-4-5",
            "enriched_at": "2026-04-21T10:00:00+08:00",
            "summary": "识别为开庭改期及补充材料通知书",
            "suggested_fields": {
                "case_number": "(2026)粤01民初777号",
                "doc_title_hint": "开庭改期及举证通知书",
                "hearing_time": "2026-11-12T14:30:00+08:00",
                "hearing_location": "第八法庭",
                "court_name": "广州市天河区人民法院",
                "judge_name": "陈法官",
            },
            "multi_doc_hints": [
                {
                    "doc_title": "开庭传票",
                    "doc_type": "传票",
                    "suggested_folder": "01_司法与程序文书",
                    "summary": "改期后的新开庭传票",
                }
            ],
            "candidate_cases": [
                {
                    "case_id": team_case_id,
                    "case_title": "智能采纳合同案",
                    "case_number": "(2026)粤01民初777号",
                    "confidence": 0.95,
                    "reason": "案号与当事人高度一致",
                },
                {
                    "case_id": other_priv_case_id,
                    "case_title": "他人绝密候选案",
                    "case_number": "(2026)粤01刑初666号",
                    "confidence": 0.4,
                    "reason": "模拟历史残留的私密案 ID",
                },
            ],
            "reschedule_hint": {
                "schedule_id": sched_id,
                "case_id": team_case_id,
                "title": "原定一审开庭",
                "old_start_time": "2026-11-05T09:30:00+08:00",
                "new_start_time": "2026-11-12T14:30:00+08:00",
                "new_end_time": "2026-11-12T16:00:00+08:00",
                "new_location": "第八法庭",
                "reason": "法院通知延期开庭",
                "evidence_quote": "原定11月5日开庭改期至2026年11月12日14时30分第八法庭。",
            },
            "custom_deadline_hints": [
                {
                    "title": "法院限期补交证据原件",
                    "base_date": "2026-04-21",
                    "duration_days": 10,
                    "holiday_roll_mode": "roll_workday",
                    "raw_due_date": "2026-05-01",
                    "due_date": "2026-05-06",
                    "roll_reason": "原到期日 2026-05-01（劳动节），依法顺延至首个工作日",
                    "risk_level": "high",
                    "evidence_quote": "请于收到通知起十日内提交原件。",
                },
                {
                    "title": "人工锁定提交质证意见",
                    "base_date": "2026-04-21",
                    "duration_days": 5,
                    "holiday_roll_mode": "roll_workday",
                    "raw_due_date": "2026-04-26",
                    "due_date": "2026-04-27",
                    "risk_level": "high",
                    "evidence_quote": "冲突同名人工锁定期限测试",
                },
            ],
            "adopted_actions": [],
        }

        triage = InboxTriageItem(
            owner_user_id=law_id,
            matched_case_id=None,
            item_type="judicial_stage_and_doc",
            status=TriageStatus.PENDING,
            extracted_payload={
                "existing_note": "保留原有正则字段",
                "ai_enrichment": ai_payload,
            },
            downloaded_files=[staged_rel],
        )
        s.add(triage)
        s.commit()
        s.refresh(triage)
        assert triage.id is not None
        triage_id = triage.id

    law_hdr = _auth_headers(client, law_un, law_pw)
    admin_hdr = _auth_headers(client, admin_un, admin_pw)

    # 1. GET /api/inbox/{id} exposes typed ai_enrichment and filters out other user's PRIVATE candidate case
    get_resp = client.get(f"/api/inbox/{triage_id}", headers=admin_hdr)
    assert get_resp.status_code == 200, get_resp.text
    ai_view = get_resp.json()["ai_enrichment"]
    assert ai_view is not None
    assert ai_view["summary"] == "识别为开庭改期及补充材料通知书"
    cand_ids = [c["case_id"] for c in ai_view["candidate_cases"]]
    assert team_case_id in cand_ids
    assert other_priv_case_id not in cand_ids

    # 2. Action 1: apply_fields merges without wiping existing fields; duplicate blocked (409)
    r_fields = client.post(
        f"/api/inbox/{triage_id}/adopt-ai",
        json={"action": "apply_fields"},
        headers=law_hdr,
    )
    assert r_fields.status_code == 200, r_fields.text
    f_body = r_fields.json()
    assert f_body["adopted_key"] == "apply_fields"
    assert f_body["triage_item"]["extracted_payload"]["existing_note"] == "保留原有正则字段"
    assert f_body["triage_item"]["extracted_payload"]["hearing_location"] == "第八法庭"
    assert f_body["triage_item"]["extracted_payload"]["agency"] == "广州市天河区人民法院"
    assert "apply_fields" in f_body["triage_item"]["ai_enrichment"]["adopted_actions"]
    assert client.post(
        f"/api/inbox/{triage_id}/adopt-ai",
        json={"action": "apply_fields"},
        headers=law_hdr,
    ).status_code == 409

    # 3. Action 2: select_candidate_case blocks PRIVATE case of another user (403)
    assert (
        client.post(
            f"/api/inbox/{triage_id}/adopt-ai",
            json={"action": "select_candidate_case", "case_id": other_priv_case_id},
            headers=law_hdr,
        ).status_code
        == 403
    )
    # Bind team_case_id (confirm_archive=False)
    r_bind = client.post(
        f"/api/inbox/{triage_id}/adopt-ai",
        json={"action": "select_candidate_case", "case_id": team_case_id, "confirm_archive": False},
        headers=law_hdr,
    )
    assert r_bind.status_code == 200, r_bind.text
    assert r_bind.json()["case_id"] == team_case_id
    assert r_bind.json()["archived"] is False
    assert r_bind.json()["triage_item"]["matched_case_id"] == team_case_id

    # 4. Action 3: apply_reschedule blocks other user's personal schedule even for ADMIN (403)
    assert (
        client.post(
            f"/api/inbox/{triage_id}/adopt-ai",
            json={"action": "apply_reschedule", "schedule_id": other_pers_sched_id},
            headers=admin_hdr,
        ).status_code
        == 403
    )
    # Valid reschedule updates schedule time & location and records AuditLog
    r_resched = client.post(
        f"/api/inbox/{triage_id}/adopt-ai",
        json={"action": "apply_reschedule"},
        headers=law_hdr,
    )
    assert r_resched.status_code == 200, r_resched.text
    assert r_resched.json()["updated_schedule_id"] == sched_id
    with Session(engine) as s:
        upd_sched = s.get(ScheduleItem, sched_id)
        assert upd_sched is not None and upd_sched.location == "第八法庭"
        audit_s = s.exec(
            select(AuditLog).where(
                AuditLog.entity_type == "schedule_item",
                AuditLog.entity_id == sched_id,
            )
        ).first()
        assert audit_s is not None
    # Duplicate reschedule blocked (409)
    assert client.post(
        f"/api/inbox/{triage_id}/adopt-ai",
        json={"action": "apply_reschedule"},
        headers=law_hdr,
    ).status_code == 409

    # 5. Action 4: create_custom_deadline computes deterministic Labor Day roll & persists rule_code='CUSTOM'
    r_dl = client.post(
        f"/api/inbox/{triage_id}/adopt-ai",
        json={"action": "create_custom_deadline", "hint_index": 0},
        headers=law_hdr,
    )
    assert r_dl.status_code == 200, r_dl.text
    new_dl_id = r_dl.json()["created_deadline_id"]
    assert new_dl_id is not None
    with Session(engine) as s:
        created_dl = s.get(Deadline, new_dl_id)
        assert created_dl is not None
        assert created_dl.rule_code == "CUSTOM"
        assert created_dl.raw_due_date == date(2026, 5, 1)
        assert created_dl.due_date > date(2026, 5, 1)
        assert created_dl.roll_reason and "顺延" in created_dl.roll_reason

    # Attempt to create custom deadline colliding with existing is_manual_override=True deadline -> 409 & untouched!
    r_dl_conflict = client.post(
        f"/api/inbox/{triage_id}/adopt-ai",
        json={"action": "create_custom_deadline", "hint_index": 1},
        headers=law_hdr,
    )
    assert r_dl_conflict.status_code == 409
    with Session(engine) as s:
        still_locked = s.get(Deadline, locked_dl_id)
        assert still_locked is not None
        assert still_locked.due_date == date(2026, 5, 10)
        assert still_locked.is_manual_override is True

    # 6. Action 2 with confirm_archive=True archives triage item and moves file atomically
    r_arch = client.post(
        f"/api/inbox/{triage_id}/adopt-ai",
        json={"action": "select_candidate_case", "case_id": team_case_id, "confirm_archive": True},
        headers=law_hdr,
    )
    assert r_arch.status_code == 200, r_arch.text
    assert r_arch.json()["archived"] is True
    assert r_arch.json()["triage_item"]["status"] == TriageStatus.CONFIRMED.value
    assert len(r_arch.json()["triage_item"]["downloaded_files"]) == 1
    archived_path = r_arch.json()["triage_item"]["downloaded_files"][0]
    assert file_bridge.resolve_safe_path(archived_path, must_exist=True).is_file()
