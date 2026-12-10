"""Regression tests derived from real-world court SMS & delivery document audits."""

from __future__ import annotations

from datetime import datetime, timezone

from app.services import file_bridge
from app.services.court_fetcher import _extract_court_fields_from_text
from app.services.sms_parser import extract_case_number_from_text, parse_sms_regex
from app.services.triage_pipeline import merge_court_pdf_metadata


def test_zxfw_sms_filters_bare_portal_homepage_link() -> None:
    sms = (
        "【上海市徐汇区人民法院】张晨你好，请查收（2026）沪0104民初25139号案件中你的送达文书。"
        "点击链接查阅：https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index"
        "?qdbh=11111111111111111111111111111111&sdbh=22222222222222222222222222222222"
        "&sdsin=33333333333333333333333333333333 。"
        "您也可以登录https://zxfw.court.gov.cn/ 或搜索“人民法院在线服务全国版”小程序查看详情。"
    )
    parsed = parse_sms_regex(sms, received_at=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    assert len(parsed["court_links"]) == 1
    assert "qdbh=" in parsed["court_links"][0]["url"]
    assert parsed["client_hint"] is None
    assert parsed["sms_recipient_name"] == "张晨"


def test_async_micro_court_hearing_sms_parses_event_and_skips_guide_link() -> None:
    sms = (
        "【上海市松江区人民法院】张晨：关于（2026）沪0117民初15026号案件，"
        "将定于2026年12月14日12时00分至2026年12月14日16时00分以异步微法庭方式进行庭审，预计启动宣判。"
        "作为本案诉讼代理人，请您在规定时间内进入庭审。"
        "点击链接查看操作指引：https://shwft.12368.sh.cn/wft-web/zhiyin/messageStatic/index_v7.html"
    )
    parsed = parse_sms_regex(sms, received_at=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    assert parsed["case_number"] == "（2026）沪0117民初15026号"
    assert parsed["event_type_guess"] == "hearing_scheduled"
    assert parsed["hearing_time"] == "2026-12-14T12:00:00+08:00"
    assert parsed["hearing_location"] == "异步微法庭"
    assert parsed["suggested_stage"] == "待开庭/审理"
    assert parsed["court_links"] == []


def test_corporate_addressee_prevents_opponent_counsel_misattribution() -> None:
    sms = (
        "【上海市普陀区人民法院】甲科技有限公司你好，请查收（2026）沪0107执4727号案件中你的送达文书。"
        "点击链接查阅：https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index"
        "?qdbh=aaaa&sdbh=bbbb&sdsin=cccc"
    )
    parsed = parse_sms_regex(sms, received_at=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    assert parsed["client_hint"] == "甲科技有限公司"
    assert parsed["case_category_guess"] == "enforcement"

    # Even if opponent party has listed counsel in PDF, corporate addressee client_hint must win
    pdf_doc = {
        "document_type": "执行裁定书",
        "doc_event_type": "document_served",
        "case_no": "（2026）沪0107执4727号",
        "party_agents": [
            {"name": "乙某", "agents": ["对方律师"]},
            {"name": "甲科技有限公司", "agents": []},
        ],
    }
    merged = merge_court_pdf_metadata(parsed, [pdf_doc], lawyer_names={"张晨"})
    assert merged["client_hint"] == "甲科技有限公司"
    assert merged.get("client_name_guess") is None


def test_non_lawyer_personal_recipient_preferred_over_unanchored_pdf_fallback() -> None:
    sms = (
        "【上海市徐汇区人民法院】李明你好，请查收（2026）沪0104民初10001号案件中你的送达文书。"
        "点击链接查阅：https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index"
        "?qdbh=aaaa&sdbh=bbbb&sdsin=cccc"
    )
    parsed = parse_sms_regex(sms, received_at=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    assert parsed["sms_recipient_name"] == "李明"

    pdf_doc = {
        "document_type": "民事裁定书",
        "doc_event_type": "document_served",
        "case_no": "（2026）沪0104民初10001号",
        "party_agents": [
            {"name": "对方当事甲", "agents": ["对方律师"]},
            {"name": "李明", "agents": []},
        ],
    }
    merged = merge_court_pdf_metadata(parsed, [pdf_doc], lawyer_names={"张晨"})
    assert merged["client_name_guess"] == "李明"


def test_sms_recipient_matching_pdf_agent_resolves_client_without_user_name_match() -> None:
    sms = (
        "【上海市宝山区人民法院】张晨你好，请查收（2026）沪0113民初25775号案件中你的送达文书。"
        "点击链接查阅：https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index"
        "?qdbh=aaaa&sdbh=bbbb&sdsin=cccc"
    )
    parsed = parse_sms_regex(sms, received_at=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    pdf_doc = {
        "document_type": "民事判决书",
        "doc_event_type": "judgment_served",
        "case_no": "（2026）沪0113民初25775号",
        "party_agents": [
            {"name": "宁波某传媒有限公司", "agents": ["王某", "史某"]},
            {"name": "上海某文化传媒有限公司", "agents": ["张晨"]},
        ],
    }
    # Even if system user full_name is "张合伙人" (not "张晨"), matching SMS addressee against PDF agents locks client
    merged = merge_court_pdf_metadata(parsed, [pdf_doc], lawyer_names={"张合伙人"})
    assert merged["client_name_guess"] == "上海某文化传媒有限公司"

    # And when PDF has no party_agents (evidence bundle), personal addressee not in party list is NOT misattributed as client
    merged_ev = merge_court_pdf_metadata(
        parsed,
        [{"document_type": "被告证据清单", "doc_event_type": None, "party_agents": []}],
        lawyer_names={"张合伙人"},
    )
    assert merged_ev.get("client_name_guess") is None


def test_preservation_filing_and_judge_assignment_sms_extraction() -> None:
    sms_filing = (
        "【上海市徐汇区人民法院】你好，王某，你申请执行某文化科技有限公司财产保全一案，"
        "本院已于2026年11月26日立案执行，案号为（2026）沪0104执保5175号。"
    )
    p1 = parse_sms_regex(sms_filing, received_at=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    assert p1["case_number"] == "（2026）沪0104执保5175号"
    assert p1["case_category_guess"] == "enforcement"
    assert p1["event_date"] == "2026-11-26"
    assert p1["client_hint"] == "王某"

    sms_judge = (
        "【上海市徐汇区人民法院】你好，王某，你申请保全某文化科技有限公司财产保全一案，"
        "案号为（2026）沪0104执保5175号，承办法官已确定为刘霞，"
        "办公地址上海市徐汇区龙漕路128号、联系电话34168168。"
    )
    p2 = parse_sms_regex(sms_judge, received_at=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    assert p2["client_hint"] == "王某"
    assert p2["judge_name"] == "刘霞"
    assert p2["judge_phone"] == "34168168"


def test_case_number_rejects_admin_policy_doc_numbers() -> None:
    text = "根据《关于实施阶段性缓缴政策的通知》（粤人社规〔2022〕11号）规定办理。"
    assert extract_case_number_from_text(text) is None
    assert extract_case_number_from_text("沪劳人仲（2026）100号裁决书") == "沪劳人仲（2026）100号"


def test_evidence_attachment_and_non_criminal_notice_do_not_pollute_fields() -> None:
    # 1. Evidence PDF containing company phone, work location, transcript markers
    ev_text = (
        "原劳动合同已无法继续按照原岗位、原工作地点及原履行条件继续履行。\n"
        "企业联系电话: 13800138000 企业电子邮箱：hr@example.com\n"
        "申请人：[00:01:23] 我确认。\n"
        "被申请人：人事 好的。\n"
    )
    ev_info = _extract_court_fields_from_text(
        ev_text,
        "被告证据7-企业信用信息公示报告.pdf",
        has_text=True,
    )
    assert ev_info["hearing_location"] is None
    assert ev_info["judge_phone"] is None
    assert ev_info["party_agents"] == []

    # 2. Enforcement notice citing Criminal Law "单位犯前款罪的" must not set charge_name
    enf_text = (
        "桐乡市人民法院\n"
        "执行通知书\n"
        "（2026）浙0483执10509号\n"
        "根据《中华人民共和国刑法》第三百一十三条规定，单位犯前款罪的，对单位判处罚金。\n"
        "联系电话：0573-88905172\n"
    )
    enf_info = _extract_court_fields_from_text(
        enf_text,
        "2执行通知书、被执行人须知.pdf",
        has_text=True,
    )
    assert enf_info["doc_event_type"] == "enforcement_notice_served"
    assert enf_info["charge_name"] is None
    assert enf_info["judge_phone"] == "0573-88905172"


def test_format_court_doc_filename_deduplicates_leading_case_number() -> None:
    name = file_bridge.format_court_doc_filename(
        received_date="2026-12-10",
        case_number="（2026）沪0113民初25775号",
        doc_title="（2026）沪0113民初25775号民事判决书",
        ext=".pdf",
    )
    assert name == "2026-12-10_（2026）沪0113民初25775号_民事判决书.pdf"


def test_opponent_inference_and_proactive_enrichment_strips_lawyers_and_parties() -> None:
    from app.services.proactive_enricher import (
        _collect_excluded_agent_names,
        _sanitize_suggested_fields,
    )

    # 1. SMS opponent extraction for preservation notices
    sms_pres = (
        "【上海市徐汇区人民法院】你好，王某，你申请执行上海牧云记文化科技有限公司财产保全一案，"
        "本院已于2026年11月26日立案执行，案号为（2026）沪0104执保5175号。"
    )
    p_pres = parse_sms_regex(sms_pres, received_at=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    assert p_pres["client_hint"] == "王某"
    assert p_pres["opponent_name"] == "上海牧云记文化科技有限公司"

    # 2. PDF opponent inference from party_agents once client is resolved
    sms_judg = (
        "【上海市宝山区人民法院】张晨你好，请查收（2026）沪0113民初25775号案件中你的送达文书。"
        "点击链接查阅：https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index"
        "?qdbh=aaaa&sdbh=bbbb&sdsin=cccc"
    )
    p_judg = parse_sms_regex(sms_judg, received_at=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    pdf_doc = {
        "document_type": "民事判决书",
        "doc_event_type": "judgment_served",
        "case_no": "（2026）沪0113民初25775号",
        "party_agents": [
            {"name": "宁波意琅文化传媒有限公司", "agents": ["王碧群", "史虎生"]},
            {"name": "上海醒耀文化传媒有限公司", "agents": ["张晨"]},
        ],
    }
    merged = merge_court_pdf_metadata(p_judg, [pdf_doc], lawyer_names={"张合伙人"})
    assert merged["client_name_guess"] == "上海醒耀文化传媒有限公司"
    assert merged["opponent_name"] == "宁波意琅文化传媒有限公司"

    # 3. Proactive AI enrichment sanitizer strips lawyers, agent roles, and legacy parties list
    sms_async = (
        "【上海市松江区人民法院】张晨：关于（2026）沪0117民初15026号案件，"
        "将定于2026年12月14日12时00分至2026年12月14日16时00分以异步微法庭方式进行庭审。"
        "作为本案诉讼代理人，请您在规定时间内进入庭审。"
    )
    p_async = parse_sms_regex(sms_async, received_at=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
    assert p_async["sms_recipient_name"] == "张晨"
    assert p_async["sms_recipient_is_agent"] is True

    excluded = _collect_excluded_agent_names(p_async, [pdf_doc], ["张合伙人"], sms_async)
    assert {"张晨", "张合伙人", "王碧群", "史虎生"} <= excluded

    sanitized_async = _sanitize_suggested_fields(
        {
            "client_hint": "张晨（诉讼代理人）",
            "opponent_name": "史虎生律师",
            "parties": ["张晨", "宁波意琅文化传媒有限公司"],
            "court_name": "上海市松江区人民法院",
            "doc_title_hint": "开庭通知（异步微法庭）",
        },
        p_async,
        excluded_agents=excluded,
    )
    assert "client_hint" not in sanitized_async
    assert "opponent_name" not in sanitized_async
    assert "parties" not in sanitized_async
    assert "court_name" not in sanitized_async
    assert sanitized_async["doc_title_hint"] == "开庭通知（异步微法庭）"

    # Mixed LLM string "张晨；上海醒耀文化传媒有限公司" strips lawyer and keeps real client if missing
    sanitized_mixed = _sanitize_suggested_fields(
        {"client_hint": "张晨；上海醒耀文化传媒有限公司", "opponent_name": "王碧群、宁波意琅文化传媒有限公司"},
        {"agency": "上海市宝山区人民法院"},
        excluded_agents=excluded,
    )
    assert sanitized_mixed["client_hint"] == "上海醒耀文化传媒有限公司"
    assert sanitized_mixed["opponent_name"] == "宁波意琅文化传媒有限公司"


def test_preservation_and_general_progress_notices_auto_archive(client) -> None:
    """Verify 执保 filing/judge notices, civil filing, and bank preservation auto-archive cleanly."""
    import secrets
    from sqlmodel import Session, select

    from app.database import engine
    from app.models.entities import AutoTriagePolicy, Case, Deadline, InboxTriageItem, TriageStatus, User
    from app.services.sms_normalizer import normalize_sms_request
    from app.services.triage_pipeline import enrich_and_fetch_triage_item, ingest_sms_and_create_triage
    import asyncio

    suffix = str(secrets.randbelow(8999) + 1000)
    zhibao_no = f"（2026）沪0104执保{suffix}号"
    civil_no = f"（2026）沪0115民初{suffix}号"

    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == "partner_admin")).first()
        assert user is not None

        sms1 = (
            f"【上海市徐汇区人民法院】你好，王某，你申请执行某文化科技有限公司财产保全一案，"
            f"本院已于2026年11月26日立案执行，案号为{zhibao_no}，本院将在完成财产查控并确定案件承办法官后向你告知。"
        )
        sms2 = (
            f"【上海市徐汇区人民法院】你好，王某，你申请保全某文化科技有限公司财产保全一案，"
            f"案号为{zhibao_no}，承办法官已确定为刘霞，办公地址上海市徐汇区龙漕路128号、联系电话34168168。"
        )
        sms3 = (
            f"【上海市徐汇区人民法院】你好，王某，案号{zhibao_no}财产保全一案，"
            f"本院已于2026年12月01日依法冻结被申请人银行存款。"
        )
        sms4 = (
            f"【上海市浦东新区人民法院】某科技股份有限公司你好，你起诉某商贸有限公司买卖合同纠纷一案，"
            f"本院已于2026年12月05日正式立案受理，案号为{civil_no}，承办法官为陈明，联系电话021-38794518。"
        )

        triage_ids: list[int] = []
        for body in (sms1, sms2, sms3, sms4):
            import json as _json

            norm = normalize_sms_request(
                raw_body=_json.dumps({"sender": "12368", "content": body}).encode("utf-8"),
                content_type="application/json",
                query_params={},
                headers={},
                user=user,
            )
            _, tri, _ = ingest_sms_and_create_triage(session, user, norm)
            assert tri.id is not None
            triage_ids.append(tri.id)

    for tid in triage_ids:
        asyncio.run(enrich_and_fetch_triage_item(tid, run_fetch=False))

    with Session(engine) as session:
        # 1. All 4 progress/preservation SMS auto-archived into 2 cases
        for tid in triage_ids:
            t = session.get(InboxTriageItem, tid)
            assert t is not None and t.status == TriageStatus.CONFIRMED

        zb_case = session.exec(select(Case).where(Case.case_number == zhibao_no)).first()
        assert zb_case is not None
        assert zb_case.case_category.value == "enforcement"
        assert zb_case.procedure_subtype == "财产保全"
        assert zb_case.client_name == "王某"
        assert zb_case.opponent_name == "某文化科技有限公司"
        assert zb_case.judge_or_officer_name == "刘霞"
        assert zb_case.judge_or_officer_phone == "34168168"
        assert zb_case.current_stage == "已采取保全/续封盯防"

        # Bank preservation derived 1-year exact calendar renewal deadline (2027-12-01)
        zb_dls = list(session.exec(select(Deadline).where(Deadline.case_id == zb_case.id)).all())
        assert any(d.rule_code == "ENF_PRESERVATION_BANK_1Y" and d.due_date.isoformat() == "2027-12-01" for d in zb_dls)

        # 2. Civil filing + judge notice auto-created civil case and advanced to 已立案
        civ_case = session.exec(select(Case).where(Case.case_number == civil_no)).first()
        assert civ_case is not None
        assert civ_case.case_category.value == "civil"
        assert civ_case.client_name == "某科技股份有限公司"
        assert civ_case.judge_or_officer_name == "陈明"
        assert civ_case.judge_or_officer_phone == "021-38794518"
        assert civ_case.current_stage == "已立案"

        # 3. Verify progress_notice policy toggle is seeded
        pol = session.exec(
            select(AutoTriagePolicy).where(AutoTriagePolicy.policy_key == "progress_notice")
        ).first()
        assert pol is not None and pol.mode == "auto_archive"


def test_preservation_lift_cross_links_zhibao_conservatively_without_closing_renewals(client) -> None:
    """Main-case lift ruling advances related 财产保全 case to 续保/解保处理 and keeps renewals open with notice."""
    import asyncio
    import json as _json
    import secrets
    from sqlmodel import Session, select

    from app.database import engine
    from app.models.entities import Case, CaseEvent, Deadline, InboxTriageItem, TriageStatus, User
    from app.services.sms_normalizer import normalize_sms_request
    from app.services.triage_pipeline import enrich_and_fetch_triage_item, ingest_sms_and_create_triage

    # 1. Verify PDF classification for 民事裁定书（解保）
    lift_pdf = _extract_court_fields_from_text(
        "上海市徐汇区人民法院\n民事裁定书\n（2026）沪0104民初25139号\n裁定解除对被申请人银行存款的冻结。\n本裁定立即开始执行。",
        "民事裁定书（解保）.pdf",
        has_text=True,
    )
    assert lift_pdf["doc_event_type"] == "preservation_lifted"
    assert lift_pdf["document_type"] == "民事裁定书（解保）"

    suffix = str(secrets.randbelow(8999) + 1000)
    zhibao_no = f"（2026）沪0104执保{suffix}号"
    main_no = f"（2026）沪0104民初{suffix}号"
    opp_name = f"星河文化{suffix}科技有限公司"

    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == "partner_admin")).first()
        assert user is not None

        # Step A: Create 执保 case with an active 1-year bank preservation renewal deadline
        sms_freeze = (
            f"【上海市徐汇区人民法院】你好，林某，你申请执行{opp_name}财产保全一案，"
            f"案号{zhibao_no}，本院已于2026年12月01日依法冻结银行存款。"
        )
        norm_f = normalize_sms_request(
            raw_body=_json.dumps({"sender": "12368", "content": sms_freeze}).encode("utf-8"),
            content_type="application/json",
            query_params={},
            headers={},
            user=user,
        )
        _, tri_f, _ = ingest_sms_and_create_triage(session, user, norm_f)
        assert tri_f.id is not None
        tri_f_id = tri_f.id

    asyncio.run(enrich_and_fetch_triage_item(tri_f_id, run_fetch=False))

    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == "partner_admin")).first()
        assert user is not None
        zb = session.exec(select(Case).where(Case.case_number == zhibao_no)).first()
        assert zb is not None and zb.procedure_subtype == "财产保全"
        assert zb.current_stage == "已采取保全/续封盯防"

        # Step B: Main civil case receives a lift ruling SMS
        sms_lift = (
            f"【上海市徐汇区人民法院】你好，林某，你起诉{opp_name}合同纠纷一案，"
            f"案号为{main_no}，本院已作出解除财产保全裁定书。"
        )
        norm_l = normalize_sms_request(
            raw_body=_json.dumps({"sender": "12368", "content": sms_lift}).encode("utf-8"),
            content_type="application/json",
            query_params={},
            headers={},
            user=user,
        )
        _, tri_l, _ = ingest_sms_and_create_triage(session, user, norm_l)
        assert tri_l.id is not None
        tri_l_id = tri_l.id

    asyncio.run(enrich_and_fetch_triage_item(tri_l_id, run_fetch=False))

    with Session(engine) as session:
        tri_l_done = session.get(InboxTriageItem, tri_l_id)
        assert tri_l_done is not None and tri_l_done.status == TriageStatus.CONFIRMED
        ep = tri_l_done.extracted_payload or {}
        notice = ep.get("preservation_lift_notice")
        assert isinstance(notice, dict)
        assert notice["open_renewal_count"] == 1
        assert "手动办结" in notice["message"]

        zb = session.exec(select(Case).where(Case.case_number == zhibao_no)).first()
        assert zb is not None
        # Related 执保 case advanced to 续保/解保处理
        assert zb.current_stage == "续保/解保处理"
        # Cross-case preservation_lifted event recorded on 执保 case
        zb_events = list(session.exec(select(CaseEvent).where(CaseEvent.case_id == zb.id)).all())
        assert any(e.event_type == "preservation_lifted" for e in zb_events)
        # Renewal deadline is CONSERVATIVELY KEPT OPEN (not auto-closed)
        zb_dls = list(session.exec(select(Deadline).where(Deadline.case_id == zb.id)).all())
        assert len(zb_dls) == 1
        assert zb_dls[0].is_completed is False
