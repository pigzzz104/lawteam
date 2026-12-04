"""Regression tests for document/SMS/invoice regex & parsing audit fixes (items 1-12)."""

from __future__ import annotations

import io
import secrets
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlmodel import Session, select

from app.config import get_settings
from app.core.url_safety import TRUSTED_SMS_PORTAL_SUFFIXES, host_matches_allowlist
from app.database import engine
from app.models.entities import (
    AuditLog,
    Case,
    CaseEvent,
    CaseMember,
    Deadline,
    Document,
    InboxTriageItem,
    ReminderDelivery,
    ScheduleItem,
    TriageStatus,
    User,
)
from app.services.court_fetcher import (
    _extract_court_fields_from_text,
    infer_client_name_from_parsed_docs,
)
from app.services.invoice_fetcher import _extract_invoice_fields_from_text, parse_invoice_xml_bytes
from app.services.ocr_service import render_pdf_pages_to_png_bytes
from app.services.sms_normalizer import _parse_received_at
from app.services.sms_parser import CaseMatchResult, classify_ruling_event_type, parse_sms_regex
from app.services.triage_pipeline import evaluate_and_apply_auto_triage, merge_court_pdf_metadata


def _make_multipage_pdf_bytes(num_pages: int) -> bytes:
    """Create a minimal multi-page PDF via Pillow (distinct page widths so page indices are verifiable)."""
    imgs = [
        Image.new("RGB", (200 + i * 20, 300), color=(255, 255, 255))
        for i in range(num_pages)
    ]
    buf = io.BytesIO()
    imgs[0].save(buf, format="PDF", save_all=True, append_images=imgs[1:])
    return buf.getvalue()


def test_pdf_spaced_title_and_header_priority_over_body_citation() -> None:
    # Item 1a: spaced title with generic filename
    spaced_judgment = _extract_court_fields_from_text(
        "上海市浦东新区人民法院\n民 事 判 决 书\n（2026）沪0115民初1234号\n"
        "原  告：某某（上海）有限公司，住所地上海市。\n"
        "委托诉讼代理人：张三、李四，系某律所律师。\n",
        "scan001.pdf",
        has_text=True,
    )
    assert spaced_judgment["document_type"] == "民事判决书"
    assert spaced_judgment["doc_event_type"] == "judgment_served"
    assert spaced_judgment["case_no"] == "（2026）沪0115民初1234号"
    assert spaced_judgment["party_agents"] == [
        {"name": "某某（上海）有限公司", "agents": ["张三", "李四"]}
    ]
    assert infer_client_name_from_parsed_docs([spaced_judgment], lawyer_names={"李四"}) == "某某（上海）有限公司"

    # Item 1b: enforcement notice citing a prior civil judgment in prose must NOT be misclassified as judgment_served
    enf_notice = _extract_court_fields_from_text(
        "上海市浦东新区人民法院\n执 行 通 知 书\n（2026）沪0115执888号\n"
        "申请执行人依据已生效的（2025）沪0115民初100号民事判决书申请强制执行。",
        "通知书.pdf",
        has_text=True,
    )
    assert enf_notice["document_type"] == "执行通知书"
    assert enf_notice["doc_event_type"] == "enforcement_notice_served"


def test_second_instance_final_ruling_is_not_appealable() -> None:
    # Item 2: final ruling referencing first-instance dismissal must stay document_served
    text = (
        "上海市第一中级人民法院\n民 事 裁 定 书\n（2026）沪 01 民终 888 号\n"
        "一审法院裁定驳回起诉，上诉人不服提起上诉。本裁定为终审裁定。"
    )
    assert classify_ruling_event_type(text) == "document_served"
    assert classify_ruling_event_type("刑事裁定书 （2026）沪 01 刑终 5 号") == "document_served"
    assert classify_ruling_event_type("刑事裁定书 （2026）沪 01 刑初 5 号") == "ruling_served"
    assert classify_ruling_event_type("行政裁定书 （2026）沪 01 行终 9 号") == "document_served"


def test_pdf_hearing_time_weekday_hyphen_location_days_and_phone() -> None:
    # Item 7: weekday in parens, hyphen date, and trailing table column truncation
    summons = _extract_court_fields_from_text(
        "开庭传票\n案号：（2026）沪01民初55号\n"
        "应到时间：2026年7月8日（星期三）上午9时30分\n"
        "应到处所：第一法庭  书记员：王五",
        "传票.pdf",
        has_text=True,
    )
    assert summons["hearing_time"] == "2026-07-08T09:30:00+08:00"
    assert summons["hearing_location"] == "第一法庭"
    assert summons["clerk_name"] == "王五"

    hyphen_summons = _extract_court_fields_from_text(
        "开庭传票\n案号：（2026）沪01民初56号\n开庭时间：2026-07-09 14:30",
        "传票.pdf",
        has_text=True,
    )
    assert hyphen_summons["hearing_time"] == "2026-07-09T14:30:00+08:00"

    # Item 8: newline-wrapped evidence days, missing "自", CN numbers (十四), paren area code + ext
    ev_doc = _extract_court_fields_from_text(
        "举证通知书\n（2026）沪01民初55号\n"
        "本案举证期限为收到本通知书\n次日起十四日内提交证据。\n"
        "联系电话：（021）62751200转8012",
        "举证通知书.pdf",
        has_text=True,
    )
    assert ev_doc["authority_specified_days"] == 14
    assert ev_doc["judge_phone"] == "021-62751200转8012"


def test_sms_case_numbers_urls_categories_dates_and_codes() -> None:
    # Item 9 & 11: police detention case number + detention timestamp with reason
    det = parse_sms_regex(
        "【浦东公安】沪公（浦）拘通字〔2026〕5号，张某已于2026年5月1日14时因涉嫌诈骗罪被刑事拘留。"
    )
    assert det["case_number"] == "沪公（浦）拘通字（2026）5号"
    assert det["case_category_guess"] == "criminal"
    assert det["event_type_guess"] == "detention_notified"
    assert det["event_date"] == "2026-05-01"

    # Item 9 & 11: full-width brackets + hyphen sub-number + 民事调解书
    med = parse_sms_regex("【上海法院】请查收【2026】沪0115民初1234-1号民事调解书。")
    assert med["case_number"] == "（2026）沪0115民初1234-1号"
    assert med["doc_title_hint"] == "民事调解书"
    assert med["event_type_guess"] == "document_served"

    # Item 4 & 11: glued Chinese text after URL & extraction code with 为/是
    glued = parse_sms_regex(
        "【上海一中院】请查收（2026）沪01民初100号文书，提取码为AB12，"
        "链接https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?qdbh=1&sdbh=2&sdsin=3请及时查收"
    )
    assert glued["extraction_code"] == "AB12"
    assert len(glued["court_links"]) == 1
    assert glued["court_links"][0]["url"].endswith("sdsin=3")
    assert glued["court_links"][0]["params"]["sdsin"] == "3"

    # Item 5: labor arbitration must not fall into commercial_arb
    labor = parse_sms_regex("【北京市朝阳区劳动仲裁委员会】请查收（2026）京朝劳仲字第100号仲裁裁决书。")
    assert labor["case_category_guess"] == "labor_arbitration"
    assert labor["suggested_stage"] == "裁决与15日起诉期"

    # Item 5: civil case mentioning 看守所 or 电子发票 must remain civil court_service
    civil_jail = parse_sms_regex("【上海浦东法院】关于（2026）沪0115民初100号案件，将于看守所远程开庭。")
    assert civil_jail["sms_category"] == "court_service"
    assert civil_jail["case_category_guess"] == "civil"

    civil_fee = parse_sms_regex("【上海浦东法院】（2026）沪0115民初100号诉讼费已缴纳，请登录系统下载电子发票。")
    assert civil_fee["sms_category"] == "court_service"
    assert civil_fee["item_type"] == "judicial_stage_and_doc"

    # Item 11: agency prefix exclusion, noisy 送达 phrase filter, bail_granted event, CN datetime
    no_sig = parse_sms_regex("您收到北京市朝阳区人民法院电子送达方式发送的通知，请查收。")
    assert no_sig["agency"] == "北京市朝阳区人民法院"
    assert no_sig["doc_title_hint"] is None

    bail = parse_sms_regex("【浦东公安】已对张某作出取保候审决定书。")
    assert bail["event_type_guess"] == "bail_granted"

    dt = _parse_received_at("2026年12月3日 下午3时30分")
    assert dt.year == 2026 and dt.month == 12 and dt.day == 3 and dt.hour == 7 and dt.minute == 30


def test_invoice_two_column_comma_amount_and_wrapped_item() -> None:
    # Item 6: digital invoice two-column buyer/seller, comma amount, wrapped tax item
    meta = _extract_invoice_fields_from_text(
        "电子发票（普通发票） 发票号码：26312000000123456789 开票日期：2026年06月12日\n"
        "购买方信息 销售方信息\n"
        "名称：上海甲科技有限公司 名称：上海乙律师事务所\n"
        "统一社会信用代码/纳税人识别号：91310115MA1K123456 统一社会信用代码/纳税人识别号：31310000123456789X\n"
        "*鉴证咨询服务*\n法律服务费\n"
        "价税合计（大写）壹万贰仟元整 （小写）¥12,000.00\n"
    )
    assert meta["buyer_name"] == "上海甲科技有限公司"
    assert meta["seller_name"] == "上海乙律师事务所"
    assert meta["item_name"] == "法律服务费"
    assert meta["total_amount"] == "12000.00"

    xml_meta = parse_invoice_xml_bytes(
        b"<EInvoice><Fphm>26312000000123456789</Fphm><Jshj>12,345.67</Jshj></EInvoice>"
    )
    assert xml_meta["total_amount"] == "12345.67"

    # Item 12: domain allowlist consistency
    assert host_matches_allowlist("pis.efapiao.com", TRUSTED_SMS_PORTAL_SUFFIXES)
    assert host_matches_allowlist("171.106.48.55", TRUSTED_SMS_PORTAL_SUFFIXES)


def test_ocr_multipage_pdf_includes_last_page() -> None:
    # Item 12: 5-page PDF rendered with max_pages=3 should include pages 0, 1, and 4 (last page)
    pdf_bytes = _make_multipage_pdf_bytes(5)
    pngs = render_pdf_pages_to_png_bytes(pdf_bytes, max_pages=3, dpi=72, include_last_page=True)
    assert len(pngs) == 3
    widths = [Image.open(io.BytesIO(raw)).size[0] for raw in pngs]
    # Page 0 width=200, page 1 width=220, page 4 (last) width=280 -> strictly wider than page 2 (240)
    assert widths[0] < widths[1] < widths[2]
    assert widths[2] - widths[1] > widths[1] - widths[0]


def test_bundled_service_auto_archive_also_creates_hearing_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Item 3: bundled evidence notice + summons must generate deadline AND hearing ScheduleItem
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CASES_ROOT", str(cases_dir))
    get_settings.cache_clear()

    suffix = secrets.token_hex(4)
    case_no = f"（2026）沪0115民初{suffix}号"
    created_case_id: int | None = None
    created_triage_id: int | None = None
    try:
        with Session(engine) as session:
            owner = session.exec(select(User).where(User.username == "lead_lawyer")).first()
            assert owner is not None and owner.id is not None

            payload: dict[str, Any] = {
                "sms_category": "court_service",
                "item_type": "judicial_stage_and_doc",
                "case_number": case_no,
                "case_category_guess": "civil",
                "event_type_guess": "evidence_notice_served",
                "event_date": "2026-06-10",
                "authority_specified_days": 15,
                "hearing_time": "2026-07-08T09:30:00+08:00",
                "hearing_location": "第二法庭",
                "summons_reason": "开庭审理",
                "doc_title_hint": "举证通知书",
            }
            triage = InboxTriageItem(
                sms_id=None,
                owner_user_id=owner.id,
                item_type="judicial_stage_and_doc",
                status=TriageStatus.PENDING,
                extracted_payload=payload,
                downloaded_files=[],
            )
            session.add(triage)
            session.flush()
            created_triage_id = triage.id

            evaluate_and_apply_auto_triage(
                session,
                owner=owner,
                triage=triage,
                match_res=CaseMatchResult(confidence="none"),
                allow_auto_archive=True,
            )
            session.commit()
            session.refresh(triage)

            assert triage.status == TriageStatus.CONFIRMED
            assert triage.matched_case_id is not None
            created_case_id = triage.matched_case_id

            dls = list(session.exec(select(Deadline).where(Deadline.case_id == created_case_id)).all())
            scheds = list(session.exec(select(ScheduleItem).where(ScheduleItem.case_id == created_case_id)).all())
            assert len(dls) >= 1
            assert len(scheds) == 1
            assert scheds[0].location == "第二法庭"
            assert (triage.extracted_payload or {}).get("auto_created_schedule_id") == scheds[0].id
    finally:
        with Session(engine) as session:
            if created_triage_id is not None:
                for row in session.exec(
                    select(ReminderDelivery).where(
                        ReminderDelivery.source_type == "triage_alert",
                        ReminderDelivery.source_id == created_triage_id,
                    )
                ).all():
                    session.delete(row)
                t = session.get(InboxTriageItem, created_triage_id)
                if t is not None:
                    t.matched_case_id = None
                    session.add(t)
                    session.flush()
                    session.delete(t)
            if created_case_id is not None:
                for dl in session.exec(select(Deadline).where(Deadline.case_id == created_case_id)).all():
                    session.delete(dl)
                for sc in session.exec(select(ScheduleItem).where(ScheduleItem.case_id == created_case_id)).all():
                    session.delete(sc)
                for ev in session.exec(select(CaseEvent).where(CaseEvent.case_id == created_case_id)).all():
                    session.delete(ev)
                for doc in session.exec(select(Document).where(Document.case_id == created_case_id)).all():
                    session.delete(doc)
                for cm in session.exec(select(CaseMember).where(CaseMember.case_id == created_case_id)).all():
                    session.delete(cm)
                for al in session.exec(select(AuditLog).where(AuditLog.case_id == created_case_id)).all():
                    session.delete(al)
                c = session.get(Case, created_case_id)
                if c is not None:
                    session.delete(c)
            session.commit()
        get_settings.cache_clear()


def test_merge_court_pdf_metadata_populates_category_client_and_judge() -> None:
    # Item 12: manual upload shares merge_court_pdf_metadata so case_category_guess / client / judge are preserved
    doc = _extract_court_fields_from_text(
        "上海市第一中级人民法院\n刑 事 判 决 书\n（2026）沪01刑初18号\n"
        "被告人：王某。\n辩护人：张晨，律师。\n审判长：李明\n联系电话：021-62751200",
        "scan_crim.pdf",
        has_text=True,
    )
    merged = merge_court_pdf_metadata(
        {"manual_upload": True},
        [doc],
        lawyer_names={"张晨"},
    )
    assert merged["case_number"] == "（2026）沪01刑初18号"
    assert merged["case_category_guess"] == "criminal"
    assert merged["client_name_guess"] == "王某"
    assert merged["judge_name"] == "李明"
    assert merged["judge_phone"] == "021-62751200"
    assert merged["event_type_guess"] == "judgment_served"
