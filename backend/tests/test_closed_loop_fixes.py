"""Regression tests for closed-loop fixes:
1. Criminal custody_status transitions & deadline recalculation (triage + manual event + reopen).
2. Cross-procedure related cases API with strict PRIVATE isolation.
3. Small-claims final judgment (一审终审) preventing false 15-day appeal deadline.
4. Mediation agreement & enforcement termination auto-advancing closing stages.
5. Labor arbitration 一裁终局 differentiating employee 15d suit vs employer 30d set-aside.
"""

from __future__ import annotations

from datetime import date
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.database import engine
from app.models.entities import (
    Case,
    CaseCategory,
    CaseEvent,
    CaseVisibility,
    Deadline,
    InboxTriageItem,
    TriageStatus,
    User,
)
from app.services.court_fetcher import _extract_court_fields_from_text
from app.services.sms_parser import parse_sms_regex
from app.services.triage_archiver import apply_triage_to_case, reopen_triage_item
from app.services.triage_pipeline import merge_court_pdf_metadata


def _login(client: TestClient, username: str) -> dict[str, str]:
    resp = client.post(
        "/api/auth/login",
        json={"username": username, "password": "LawTeam@2026"},
    )
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_small_claims_final_judgment_avoids_false_appeal_deadline(client: TestClient) -> None:
    headers = _login(client, "partner_admin")
    # 1. SMS + PDF parsing: small-claims final judgment must map to judgment_effective
    sms = "【上海市徐汇区人民法院】请查收（2026）沪0104民初99101号民事判决书。"
    parsed_sms = parse_sms_regex(sms)
    assert parsed_sms["event_type_guess"] == "judgment_served"

    pdf_text = (
        "上海市徐汇区人民法院\n民事判决书\n（2026）沪0104民初99101号\n"
        "本院立案后，依法适用小额诉讼程序，公开开庭进行了审理。\n"
        "判决如下：被告支付原告货款5000元。\n"
        "本判决为终审判决。\n审判员 张三\n二〇二六年十二月十日"
    )
    pdf_doc = _extract_court_fields_from_text(pdf_text, filename="民事判决书.pdf", has_text=True)
    assert pdf_doc["doc_event_type"] == "judgment_effective"
    assert pdf_doc["document_type"] == "民事判决书（小额终审）"

    merged = merge_court_pdf_metadata(parsed_sms, [pdf_doc])
    assert merged["event_type_guess"] == "judgment_effective"

    # Control: normal appealable first-instance judgment stays judgment_served
    normal_pdf_text = (
        "上海市徐汇区人民法院\n民事判决书\n（2026）沪0104民初99102号\n"
        "如不服本判决，可以在判决书送达之日起十五日内，向本院递交上诉状。\n"
    )
    normal_doc = _extract_court_fields_from_text(normal_pdf_text, filename="民事判决书.pdf", has_text=True)
    assert normal_doc["doc_event_type"] == "judgment_served"

    # 2. Recording judgment_effective on a civil first-instance case generates 6M retrial, NOT 15d appeal
    create_resp = client.post(
        "/api/cases",
        headers=headers,
        json={
            "case_title": f"小额终审测试-{uuid4().hex[:6]}",
            "case_number": f"（2026）沪0104民初{uuid4().int % 90000 + 10000}号",
            "case_category": "civil",
            "procedure_subtype": "一审",
            "client_name": "小额原告",
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    case_id = create_resp.json()["case"]["id"]

    ev_resp = client.post(
        f"/api/cases/{case_id}/events",
        headers=headers,
        json={"event_type": "judgment_effective", "event_date": "2026-12-10"},
    )
    assert ev_resp.status_code == 201, ev_resp.text
    rule_codes = {d["rule_code"] for d in ev_resp.json()["derived_deadlines"]}
    assert "CIVIL_APPEAL_JUDGMENT_15D" not in rule_codes
    assert "CIVIL_RETRIAL_6M" in rule_codes

    detail = client.get(f"/api/cases/{case_id}", headers=headers).json()
    assert detail["case"]["current_stage"] == "结案归档"


def test_mediation_and_enforcement_termination_advance_closing_stages(client: TestClient) -> None:
    headers = _login(client, "partner_admin")

    # 1. Civil mediation agreement -> mediation_served -> 结案归档, no appeal deadline
    med_pdf = _extract_court_fields_from_text(
        "上海市徐汇区人民法院\n民事调解书\n（2026）沪0104民初88101号\n本调解协议经各方当事人签收后即具有法律效力。",
        filename="民事调解书.pdf",
        has_text=True,
    )
    assert med_pdf["doc_event_type"] == "mediation_served"

    civil_case = client.post(
        "/api/cases",
        headers=headers,
        json={
            "case_title": f"调解测试-{uuid4().hex[:6]}",
            "case_category": "civil",
            "procedure_subtype": "一审",
            "client_name": "调解原告",
        },
    ).json()["case"]
    med_ev = client.post(
        f"/api/cases/{civil_case['id']}/events",
        headers=headers,
        json={"event_type": "mediation_served", "event_date": "2026-12-10"},
    )
    assert med_ev.status_code == 201
    assert med_ev.json()["derived_deadlines"] == []
    assert client.get(f"/api/cases/{civil_case['id']}", headers=headers).json()["case"]["current_stage"] == "结案归档"

    # 2. Enforcement termination ruling (终结本次执行 / 终结执行) -> enforcement_terminated -> 终本/执行完毕
    term_sms = parse_sms_regex(
        "【上海市徐汇区人民法院】您代理的（2026）沪0104执88102号案件已作出执行裁定书，裁定终结本次执行程序。"
    )
    assert term_sms["event_type_guess"] == "enforcement_terminated"
    assert term_sms["suggested_stage"] == "终本/执行完毕"

    term_pdf = _extract_court_fields_from_text(
        "上海市徐汇区人民法院\n执行裁定书\n（2026）沪0104执88102号\n裁定如下：终结本次执行程序。",
        filename="执行裁定书.pdf",
        has_text=True,
    )
    assert term_pdf["doc_event_type"] == "enforcement_terminated"
    assert term_pdf["document_type"] == "执行裁定书（终本）"

    enf_case = client.post(
        "/api/cases",
        headers=headers,
        json={
            "case_title": f"执行终本测试-{uuid4().hex[:6]}",
            "case_category": "enforcement",
            "procedure_subtype": "执行",
            "client_name": "执行申请人",
        },
    ).json()["case"]
    term_ev = client.post(
        f"/api/cases/{enf_case['id']}/events",
        headers=headers,
        json={"event_type": "enforcement_terminated", "event_date": "2026-12-10"},
    )
    assert term_ev.status_code == 201
    assert term_ev.json()["derived_deadlines"] == []
    assert client.get(f"/api/cases/{enf_case['id']}", headers=headers).json()["case"]["current_stage"] == "终本/执行完毕"


def test_criminal_custody_transition_recalculates_deadlines_and_reopen_restores(client: TestClient) -> None:
    headers = _login(client, "partner_admin")
    case_resp = client.post(
        "/api/cases",
        headers=headers,
        json={
            "case_title": f"取保切换测试-{uuid4().hex[:6]}",
            "case_category": "criminal",
            "procedure_subtype": "审查起诉",
            "client_name": "赵嫌疑人",
            "custody_status": "在押",
            "crime_type": "一般犯罪",
        },
    )
    assert case_resp.status_code == 201, case_resp.text
    case_id = case_resp.json()["case"]["id"]

    # Step 1: Log prosecution_review_started while 在押 -> CUSTODY rule (no_roll_custody)
    p_ev = client.post(
        f"/api/cases/{case_id}/events",
        headers=headers,
        json={"event_type": "prosecution_review_started", "event_date": "2026-12-10"},
    )
    assert p_ev.status_code == 201
    codes_before = {d["rule_code"] for d in p_ev.json()["derived_deadlines"]}
    assert "CRIM_PROSECUTION_REVIEW_CUSTODY_1M" in codes_before
    assert "CRIM_PROSECUTION_REVIEW_NONCUSTODY_1M" not in codes_before

    # Step 2: Apply triage bail_granted -> must transition 在押 -> 取保候审 and recalculate prosecution_review
    with Session(engine) as session:
        owner = session.exec(select(User).where(User.username == "partner_admin")).first()
        case = session.get(Case, case_id)
        assert owner is not None and owner.id is not None and case is not None
        triage = InboxTriageItem(
            owner_user_id=owner.id,
            item_type="judicial_stage_and_doc",
            status=TriageStatus.PENDING,
            matched_case_id=case.id,
            extracted_payload={"event_type_guess": "bail_granted", "event_date": "2026-12-15"},
        )
        session.add(triage)
        session.flush()
        apply_triage_to_case(
            session,
            item=triage,
            actor_user=owner,
            target_case=case,
            event_type="bail_granted",
            event_date=date(2026, 12, 15),
            auto_archived=True,
        )
        session.commit()
        triage_id = triage.id

    after_bail = client.get(f"/api/cases/{case_id}", headers=headers).json()
    assert after_bail["case"]["custody_status"] == "取保候审"
    codes_after_bail = {d["rule_code"] for d in after_bail["deadlines"]}
    assert "CRIM_BAIL_12M" in codes_after_bail
    assert "CRIM_PROSECUTION_REVIEW_NONCUSTODY_1M" in codes_after_bail
    assert "CRIM_PROSECUTION_REVIEW_CUSTODY_1M" not in codes_after_bail

    # Step 3: Reopen the bail triage item -> must restore 在押 and revert prosecution_review deadline
    with Session(engine) as session:
        owner = session.exec(select(User).where(User.username == "partner_admin")).first()
        triage_row = session.get(InboxTriageItem, triage_id)
        assert owner is not None and triage_row is not None
        reopen_triage_item(session, item=triage_row, actor_user=owner)
        session.commit()

    after_reopen = client.get(f"/api/cases/{case_id}", headers=headers).json()
    assert after_reopen["case"]["custody_status"] == "在押"
    codes_after_reopen = {d["rule_code"] for d in after_reopen["deadlines"]}
    assert "CRIM_PROSECUTION_REVIEW_CUSTODY_1M" in codes_after_reopen
    assert "CRIM_PROSECUTION_REVIEW_NONCUSTODY_1M" not in codes_after_reopen

    # Step 4: Manual event residential_surveillance_granted also transitions custody_status
    rs_ev = client.post(
        f"/api/cases/{case_id}/events",
        headers=headers,
        json={"event_type": "residential_surveillance_granted", "event_date": "2026-12-18"},
    )
    assert rs_ev.status_code == 201
    after_rs = client.get(f"/api/cases/{case_id}", headers=headers).json()
    assert after_rs["case"]["custody_status"] == "监视居住"
    codes_after_rs = {d["rule_code"] for d in after_rs["deadlines"]}
    assert "CRIM_RESIDENTIAL_SURVEILLANCE_6M" in codes_after_rs
    assert "CRIM_PROSECUTION_REVIEW_NONCUSTODY_1M" in codes_after_rs
    assert "CRIM_PROSECUTION_REVIEW_CUSTODY_1M" not in codes_after_rs


def test_labor_arbitration_final_award_differentiates_employee_and_employer(client: TestClient) -> None:
    headers = _login(client, "partner_admin")

    # 1. Parsing: 一裁终局 vs 非终局
    final_sms = parse_sms_regex(
        "【上海市徐汇区劳动人事争议仲裁委员会】请查收（2026）沪徐劳人仲字第888号仲裁裁决书，本裁决为终局裁决。"
    )
    assert final_sms["case_category_guess"] == "labor_arbitration"
    assert final_sms["event_type_guess"] == "labor_final_award_served"

    non_final_sms = parse_sms_regex(
        "【上海市徐汇区劳动人事争议仲裁委员会】请查收（2026）沪徐劳人仲字第889号仲裁裁决书，本裁决为非终局裁决。"
    )
    assert non_final_sms["event_type_guess"] == "arbitration_award_served"

    final_pdf = _extract_court_fields_from_text(
        "上海市徐汇区劳动人事争议仲裁委员会\n仲裁裁决书\n（2026）沪徐劳人仲字第888号\n"
        "本裁决为终局裁决。用人单位有证据证明裁决存在法定情形的，可自收到裁决书之日起三十日内向中级人民法院申请撤销。",
        filename="仲裁裁决书.pdf",
        has_text=True,
    )
    assert final_pdf["doc_event_type"] == "labor_final_award_served"

    # 2. Employee side -> only 15d suit
    emp_case = client.post(
        "/api/cases",
        headers=headers,
        json={
            "case_title": f"劳仲终局-劳动者-{uuid4().hex[:6]}",
            "case_category": "labor_arbitration",
            "client_name": "王员工",
            "case_side": "劳动者",
        },
    ).json()["case"]
    emp_ev = client.post(
        f"/api/cases/{emp_case['id']}/events",
        headers=headers,
        json={"event_type": "labor_final_award_served", "event_date": "2026-12-10"},
    )
    assert emp_ev.status_code == 201
    assert {d["rule_code"] for d in emp_ev.json()["derived_deadlines"]} == {
        "LABOR_FINAL_AWARD_EMPLOYEE_SUIT_15D"
    }

    # 3. Employer side -> only 30d set-aside
    co_case = client.post(
        "/api/cases",
        headers=headers,
        json={
            "case_title": f"劳仲终局-用人单位-{uuid4().hex[:6]}",
            "case_category": "labor_arbitration",
            "client_name": "星辰科技有限公司",
            "case_side": "用人单位",
        },
    ).json()["case"]
    co_ev = client.post(
        f"/api/cases/{co_case['id']}/events",
        headers=headers,
        json={"event_type": "labor_final_award_served", "event_date": "2026-12-10"},
    )
    assert co_ev.status_code == 201
    assert {d["rule_code"] for d in co_ev.json()["derived_deadlines"]} == {
        "LABOR_FINAL_AWARD_EMPLOYER_SET_ASIDE_30D"
    }

    # 4. Unspecified side -> conservative dual deadlines, then narrowed on PATCH case_side
    unk_case = client.post(
        "/api/cases",
        headers=headers,
        json={
            "case_title": f"劳仲终局-未指定-{uuid4().hex[:6]}",
            "case_category": "labor_arbitration",
            "client_name": "未知立场方",
        },
    ).json()["case"]
    unk_ev = client.post(
        f"/api/cases/{unk_case['id']}/events",
        headers=headers,
        json={"event_type": "labor_final_award_served", "event_date": "2026-12-10"},
    )
    assert unk_ev.status_code == 201
    assert {d["rule_code"] for d in unk_ev.json()["derived_deadlines"]} == {
        "LABOR_FINAL_AWARD_EMPLOYEE_SUIT_15D",
        "LABOR_FINAL_AWARD_EMPLOYER_SET_ASIDE_30D",
    }

    patched = client.patch(
        f"/api/cases/{unk_case['id']}",
        headers=headers,
        json={"case_side": "用人单位"},
    )
    assert patched.status_code == 200
    assert {d["rule_code"] for d in patched.json()["deadlines"]} == {
        "LABOR_FINAL_AWARD_EMPLOYER_SET_ASIDE_30D"
    }


def test_related_cases_cross_procedure_and_private_isolation(client: TestClient) -> None:
    admin_headers = _login(client, "partner_admin")
    lawyer_headers = _login(client, "lead_lawyer")

    tag = uuid4().hex[:6]
    shared_client = f"跨程序客户{tag}有限公司"
    shared_opp = f"对手公司{tag}"
    other_opp = f"无关第三方{tag}"

    c1 = client.post(
        "/api/cases",
        headers=admin_headers,
        json={
            "case_title": f"{shared_client} 一审",
            "case_number": f"（2026）沪0104民初{uuid4().int % 90000 + 10000}号",
            "case_category": "civil",
            "procedure_subtype": "一审",
            "client_name": shared_client,
            "opponent_name": shared_opp,
        },
    ).json()["case"]
    c_pres = client.post(
        "/api/cases",
        headers=admin_headers,
        json={
            "case_title": f"{shared_client} 执保",
            "case_number": f"（2026）沪0104执保{uuid4().int % 9000 + 1000}号",
            "case_category": "enforcement",
            "procedure_subtype": "财产保全",
            "client_name": shared_client,
            "opponent_name": shared_opp,
        },
    ).json()["case"]
    c_enf = client.post(
        "/api/cases",
        headers=admin_headers,
        json={
            "case_title": f"{shared_client} 执行",
            "case_number": f"（2026）沪0104执{uuid4().int % 9000 + 1000}号",
            "case_category": "enforcement",
            "procedure_subtype": "执行",
            "client_name": shared_client,
            "opponent_name": shared_opp,
        },
    ).json()["case"]
    # Different opponent for the same retainer client -> must NOT pollute related_cases
    c_other_opp = client.post(
        "/api/cases",
        headers=admin_headers,
        json={
            "case_title": f"{shared_client} 另一纠纷",
            "case_category": "civil",
            "procedure_subtype": "一审",
            "client_name": shared_client,
            "opponent_name": other_opp,
        },
    ).json()["case"]
    # Private case owned by lead_lawyer with same client & opponent -> ADMIN MUST NOT SEE IT
    c_private = client.post(
        "/api/cases",
        headers=lawyer_headers,
        json={
            "case_title": f"{shared_client} 私密二审",
            "case_category": "civil",
            "procedure_subtype": "二审",
            "visibility": "private",
            "client_name": shared_client,
            "opponent_name": shared_opp,
        },
    ).json()["case"]

    detail_admin = client.get(f"/api/cases/{c1['id']}", headers=admin_headers).json()
    rel_ids = [r["id"] for r in detail_admin["related_cases"]]
    assert c_pres["id"] in rel_ids
    assert c_enf["id"] in rel_ids
    assert c_other_opp["id"] not in rel_ids
    assert c_private["id"] not in rel_ids  # Iron Rule #2: PRIVATE isolation even from ADMIN
    # Procedure order: 财产保全 before 执行
    assert rel_ids.index(c_pres["id"]) < rel_ids.index(c_enf["id"])

    # Owner lawyer viewing their own private case CAN see accessible team cases
    detail_lawyer = client.get(f"/api/cases/{c_private['id']}", headers=lawyer_headers).json()
    assert isinstance(detail_lawyer["related_cases"], list)

    # Confirm CaseEvent / Deadline / Case models cleanly persisted without stray records
    with Session(engine) as session:
        assert session.get(Case, c_private["id"]) is not None
        assert session.exec(select(CaseEvent).where(CaseEvent.case_id == c1["id"])).all() == []
        assert session.exec(select(Deadline).where(Deadline.case_id == c1["id"])).all() == []
        assert CaseCategory.CIVIL.value == "civil"
        assert CaseVisibility.PRIVATE.value == "private"
