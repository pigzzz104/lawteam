"""Tests for redesigned SMS forwarding protocol normalizer, single-source filter regex & noise gate."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.config import get_settings
from app.database import engine
from app.main import app
from app.models.entities import AuditLog, CaseCategory, InboxTriageItem, ReminderDelivery, SmsInbound, User
from app.services import court_fetcher
from app.services.court_fetcher import (
    _extract_court_fields_from_text,
    infer_client_name_from_parsed_docs,
)
from app.services.sms_normalizer import normalize_sms_request
from app.services.sms_parser import (
    build_sms_forward_filter_regex,
    classify_ruling_event_type,
    is_relevant_business_sms,
    parse_sms_regex,
    parse_sms_with_optional_llm,
)
from app.services.triage_archiver import infer_procedure_subtype_from_case_number


@pytest.fixture
def isolated_cases_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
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


def _login_headers(client: TestClient, username: str, password: str = "LawTeam@2026") -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _cleanup(sms_ids: list[int], triage_ids: list[int]) -> None:
    with Session(engine) as session:
        for tid in triage_ids:
            for row in session.exec(
                select(ReminderDelivery).where(
                    ReminderDelivery.source_type == "triage_alert",
                    ReminderDelivery.source_id == tid,
                )
            ).all():
                session.delete(row)
            for row in session.exec(
                select(AuditLog).where(
                    AuditLog.entity_type == "inbox_triage_item",
                    AuditLog.entity_id == tid,
                )
            ).all():
                session.delete(row)
            t = session.get(InboxTriageItem, tid)
            if t is not None:
                session.delete(t)
        for sid in sms_ids:
            s = session.get(SmsInbound, sid)
            if s is not None:
                session.delete(s)
        session.commit()


def test_single_source_filter_regex_matches_legal_and_blocks_noise(client: TestClient) -> None:
    headers = _login_headers(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=headers).json()
    regex_str = me["sms_filter_regex"]
    assert regex_str == build_sms_forward_filter_regex()
    compiled = re.compile(regex_str)

    must_match = [
        "【上海市第一中级人民法院】请查收（2026）沪01民终6604号送达文书。",
        "【12368】您有一条法院开庭传票通知。",
        "【12309中国检察网】案件已移送审查起诉。",
        "【浦东新区看守所】拘留通知书已签发。",
        "【上海劳动仲裁委】劳人仲案定于明日开庭。",
        "【诺诺网】您有一张电子发票已开具。",
        "https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?qdbh=1&sdbh=2&sdsin=3",
        "https://sd.gdems.com/v3/dzsd/Abc12345",
        "https://jysd.10102368.com/sd?key=xyz999",
    ]
    for sample in must_match:
        assert compiled.search(sample), f"Expected regex to match: {sample}"

    # Invoice portals do not split links, so invoice domains are intentionally omitted
    assert "nnfp\\.jss\\.com\\.cn" not in regex_str
    assert "nuonuo\\.com" not in regex_str

    must_not_match = [
        "【招商银行】您尾号8888的储蓄卡验证码为391024，5分钟内有效。",
        "【顺丰速运】您的快件已放至丰巢柜，取件码889122。",
        "【美团外卖】骑手已接单，预计30分钟送达餐品。",
        "【中国移动】您本月话费账单已出，请查收。",
    ]
    for sample in must_not_match:
        assert not compiled.search(sample), f"Expected regex NOT to match noise: {sample}"


def test_multi_format_normalizer_ios_android_multipart_and_malformed_json() -> None:
    dummy_user = User(id=99, username="u", full_name="u", hashed_password="x")

    # 1. iOS Shortcuts "File -> Shortcut Input" raw text/plain
    n_plain = normalize_sms_request(
        raw_body="【上海市浦东新区人民法院】请查收（2026）沪0115民初101号开庭传票。".encode("utf-8"),
        content_type="text/plain; charset=utf-8",
        query_params={},
        headers={"User-Agent": "BackgroundShortcutRunner/3607 CFNetwork/1568"},
        user=dummy_user,
    )
    assert n_plain.client_platform == "ios_shortcuts"
    assert n_plain.payload_format == "plain_text"
    assert "开庭传票" in n_plain.content

    # 2. Plain text with sender header envelope
    n_env = normalize_sms_request(
        raw_body="发件人：12368\n【上海法院】请查收判决书。".encode("utf-8"),
        content_type="application/octet-stream",
        query_params={},
        headers={},
        user=dummy_user,
    )
    assert n_env.sender_number == "12368"
    assert n_env.content == "【上海法院】请查收判决书。"

    # 3. iOS Shortcuts "Form" (multipart/form-data) + Chinese localized date
    boundary = "----LawTeamBoundary7MA4YWxkTrZu0gW"
    mp_body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="sender"\r\n\r\n'
        f"12368\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="content"\r\n\r\n'
        f"【上海一中院】请查收民事裁定书。\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="received_at"\r\n\r\n'
        f"2026年12月3日 下午3:30\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    n_mp = normalize_sms_request(
        raw_body=mp_body,
        content_type=f"multipart/form-data; boundary={boundary}",
        query_params={},
        headers={},
        user=dummy_user,
    )
    assert n_mp.payload_format == "multipart"
    assert n_mp.sender_number == "12368"
    assert n_mp.shanghai_date == "2026-12-03"
    assert "民事裁定书" in n_mp.content

    # 4. Malformed JSON with raw newline + unescaped quotes (common iOS Text template pitfall)
    bad_json = (
        '{"sender":"12368","content":"【上海法院】"民事判决书"\n请及时查收（2026）沪01民初77号"}'
    ).encode("utf-8")
    n_rescued = normalize_sms_request(
        raw_body=bad_json,
        content_type="application/json",
        query_params={},
        headers={},
        user=dummy_user,
    )
    assert n_rescued.payload_format in ("malformed_json_rescued", "json_repaired")
    assert n_rescued.sender_number == "12368"
    assert "民事判决书" in n_rescued.content

    # 5. Android MIT SMS to URL Forwarder default JSON (millisecond numeric timestamps)
    android_json = (
        '{"from":"106900012368","text":"【北京朝阳法院】请查收（2026）京0105民初88号传票",'
        '"sentStamp":1781254980000,"receivedStamp":1781254985000,"sim":"SIM1"}'
    ).encode("utf-8")
    n_android = normalize_sms_request(
        raw_body=android_json,
        content_type="application/json; charset=utf-8",
        query_params={},
        headers={"User-Agent": "okhttp/4.12.0"},
        user=dummy_user,
    )
    assert n_android.client_platform == "android_sms_webhook"
    assert n_android.sender_number == "106900012368"
    assert n_android.shanghai_date == "2026-06-12"

    # 6. Nested JSON wrapper
    nested_json = (
        '{"event":"sms.received","data":{"from":"12309","message":"【12309】审查起诉通知"}}'
    ).encode("utf-8")
    n_nested = normalize_sms_request(
        raw_body=nested_json,
        content_type="application/json",
        query_params={},
        headers={},
        user=dummy_user,
    )
    assert n_nested.sender_number == "12309"
    assert n_nested.content == "【12309】审查起诉通知"


def test_webhook_noise_filtered_before_db_and_header_secret_auth(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_net_fetch(*args: Any, **kwargs: Any) -> court_fetcher.CourtFetchResult:
        return court_fetcher.CourtFetchResult(
            status="manual_required",
            tier_used="tier3_manual",
            manual_reason="测试跳过抓取",
        )

    monkeypatch.setattr("app.services.triage_pipeline.fetch_court_documents", no_net_fetch)

    with Session(engine) as session:
        lawyer = session.exec(select(User).where(User.username == "lead_lawyer")).first()
        assert lawyer is not None
        token = lawyer.sms_webhook_token
        orig_secret = lawyer.sms_webhook_secret
        lawyer.sms_webhook_secret = "ios-header-secret-2026"
        session.add(lawyer)
        session.commit()

    sms_ids: list[int] = []
    triage_ids: list[int] = []
    suffix = secrets.token_hex(4)
    try:
        # 1. Missing secret -> 401
        r_unauth = client.post(
            f"/api/webhooks/sms/{token}",
            content=f"【上海法院】请查收（2026）沪01民初{suffix}号传票",
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )
        assert r_unauth.status_code == 401

        # 2. Direct X-Webhook-Secret header (iOS Shortcuts / Android custom header) + pure noise -> 202 ignored_noise, NOT persisted
        noise_text = f"【招商银行】您的验证码是847291，请勿泄露（{suffix}）。"
        r_noise = client.post(
            f"/api/webhooks/sms/{token}",
            content=noise_text.encode("utf-8"),
            headers={
                "Content-Type": "text/plain; charset=utf-8",
                "X-Webhook-Secret": "ios-header-secret-2026",
            },
        )
        assert r_noise.status_code == 202, r_noise.text
        b_noise = r_noise.json()
        assert b_noise["status"] == "ignored_noise"
        assert b_noise["sms_id"] is None
        assert b_noise["triage_id"] is None
        with Session(engine) as session:
            persisted = session.exec(
                select(SmsInbound).where(SmsInbound.dedup_key == b_noise["dedup_key"])
            ).first()
            assert persisted is None

        # 3. Direct X-Webhook-Secret + valid court SMS -> accepted & persisted
        legal_text = f"【上海市第一中级人民法院】请查收（2026）沪01民终9101号送达文书（{suffix}）。"
        r_ok = client.post(
            f"/api/webhooks/sms/{token}",
            content=legal_text.encode("utf-8"),
            headers={
                "Content-Type": "text/plain; charset=utf-8",
                "X-Webhook-Secret": "ios-header-secret-2026",
                "User-Agent": "BackgroundShortcutRunner/3607",
            },
        )
        assert r_ok.status_code == 202, r_ok.text
        b_ok = r_ok.json()
        assert b_ok["status"] == "accepted"
        assert b_ok["client_platform"] == "ios_shortcuts"
        assert b_ok["sms_id"] is not None
        assert b_ok["triage_id"] is not None
        sms_ids.append(b_ok["sms_id"])
        triage_ids.append(b_ok["triage_id"])

        # 4. Raw body HMAC-SHA256 + Android SMS to URL Forwarder JSON
        raw_android = (
            f'{{"from":"12368","text":"【北京一中院】请查收（2026）京01民初9202号传票（{suffix}）",'
            f'"sentStamp":1781254980000,"receivedStamp":1781254985000}}'
        ).encode("utf-8")
        raw_sig = hmac.new(b"ios-header-secret-2026", raw_android, hashlib.sha256).hexdigest()
        r_android = client.post(
            f"/api/webhooks/sms/{token}",
            content=raw_android,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-Webhook-Signature": f"sha256={raw_sig}",
            },
        )
        assert r_android.status_code == 202, r_android.text
        b_android = r_android.json()
        assert b_android["status"] == "accepted"
        assert b_android["client_platform"] == "android_sms_webhook"
        sms_ids.append(b_android["sms_id"])
        triage_ids.append(b_android["triage_id"])
    finally:
        with Session(engine) as session:
            lawyer = session.exec(select(User).where(User.username == "lead_lawyer")).first()
            if lawyer is not None:
                lawyer.sms_webhook_secret = orig_secret
                session.add(lawyer)
                session.commit()
        _cleanup(sms_ids, triage_ids)


@pytest.mark.asyncio
async def test_parse_sms_with_optional_llm_reuses_pre_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    pre = parse_sms_regex("【上海市第一中级人民法院】请查收（2026）沪01民终6604号民事判决书。")
    assert is_relevant_business_sms(pre) is True

    def fail_if_called(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("parse_sms_regex should not be called again when pre_parsed is passed")

    monkeypatch.setattr("app.services.sms_parser.parse_sms_regex", fail_if_called)
    out = await parse_sms_with_optional_llm("ignored", pre_parsed=pre)
    assert out["case_number"] == "（2026）沪01民终6604号"
    assert out["event_type_guess"] == "judgment_served"


def test_split_court_sms_merges_body_and_bare_url_within_60s(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_net_fetch(*args: Any, **kwargs: Any) -> court_fetcher.CourtFetchResult:
        return court_fetcher.CourtFetchResult(
            status="manual_required",
            tier_used="tier3_manual",
            manual_reason="测试跳过外网抓取",
        )

    monkeypatch.setattr("app.services.triage_pipeline.fetch_court_documents", no_net_fetch)

    with Session(engine) as session:
        lawyer = session.exec(select(User).where(User.username == "lead_lawyer")).first()
        assert lawyer is not None
        token = lawyer.sms_webhook_token

    sms_ids: list[int] = []
    triage_ids: list[int] = []
    suffix = secrets.token_hex(4)
    try:
        # 1. Normal order: Part A (standard body without URL) -> Part B (bare URL without prefix)
        part_a = (
            f"【上海市嘉定区人民法院】张晨你好，请查收（2026）沪0114民初14969号案件中你的送达文书（{suffix}）。"
            f"点击链接查阅："
        )
        part_b = (
            f"https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?"
            f"qdbh=aaa{suffix}&sdbh=bbb{suffix}&sdsin=ccc{suffix}"
        )
        r_a = client.post(
            f"/api/webhooks/sms/{token}",
            content=part_a.encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )
        assert r_a.status_code == 202, r_a.text
        b_a = r_a.json()
        assert b_a["status"] == "accepted"
        sms_ids.append(b_a["sms_id"])
        triage_ids.append(b_a["triage_id"])

        r_b = client.post(
            f"/api/webhooks/sms/{token}",
            content=part_b.encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )
        assert r_b.status_code == 202, r_b.text
        b_b = r_b.json()
        assert b_b["status"] == "merged"
        assert b_b["sms_id"] == b_a["sms_id"]
        assert b_b["triage_id"] == b_a["triage_id"]

        with Session(engine) as session:
            merged_sms = session.get(SmsInbound, b_a["sms_id"])
            merged_triage = session.get(InboxTriageItem, b_a["triage_id"])
            assert merged_sms is not None and merged_triage is not None
            assert "上海市嘉定区人民法院" in merged_sms.content
            assert "zxfw.court.gov.cn" in merged_sms.content
            payload = merged_triage.extracted_payload or {}
            assert payload.get("case_number") == "（2026）沪0114民初14969号"
            assert payload.get("merged_sms_parts") == 2
            assert len(payload.get("court_links") or []) == 1

        # 2. Out-of-order: Bare URL arrives first -> Body arrives second
        suffix2 = secrets.token_hex(4)
        url_first = (
            f"https://zxfw.court.gov.cn/zxfw/#/pagesAjkj/app/wssd/index?"
            f"qdbh=ddd{suffix2}&sdbh=eee{suffix2}&sdsin=fff{suffix2}"
        )
        body_second = (
            f"【上海市浦东新区人民法院】请查收（2026）沪0115民初2233号送达文书（{suffix2}），点击链接查阅："
        )
        r_1 = client.post(
            f"/api/webhooks/sms/{token}",
            content=url_first.encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )
        assert r_1.status_code == 202, r_1.text
        b_1 = r_1.json()
        sms_ids.append(b_1["sms_id"])
        triage_ids.append(b_1["triage_id"])

        r_2 = client.post(
            f"/api/webhooks/sms/{token}",
            content=body_second.encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )
        assert r_2.status_code == 202, r_2.text
        b_2 = r_2.json()
        assert b_2["status"] == "merged"
        assert b_2["sms_id"] == b_1["sms_id"]
        assert b_2["triage_id"] == b_1["triage_id"]

        with Session(engine) as session:
            merged_sms2 = session.get(SmsInbound, b_1["sms_id"])
            merged_triage2 = session.get(InboxTriageItem, b_1["triage_id"])
            assert merged_sms2 is not None and merged_triage2 is not None
            assert merged_sms2.content.startswith("【上海市浦东新区人民法院】")
            assert "zxfw.court.gov.cn" in merged_sms2.content
            assert (merged_triage2.extracted_payload or {}).get("case_number") == "（2026）沪0115民初2233号"
    finally:
        _cleanup(sms_ids, triage_ids)


def test_civil_ruling_appealability_classification() -> None:
    # Non-appealable procedural civil rulings -> document_served (never generate 10-day appeal deadline)
    non_appealable_cases = [
        (
            "民事裁定书（简易程序转为普通程序独任审理用）.pdf",
            "上海市嘉定区人民法院 民事裁定书 （2026）沪0114民初14969号 裁定如下：本案转为普通程序。本裁定一经作出即生效。",
        ),
        (
            "民事裁定书.pdf",
            "民事裁定书 裁定如下：准许原告撤回起诉。本裁定送达后立即生效。",
        ),
        (
            "民事裁定书.pdf",
            "民事裁定书 裁定如下：查封冻结被申请人银行存款50万元。本裁定立即开始执行。",
        ),
    ]
    for fname, text in non_appealable_cases:
        info = _extract_court_fields_from_text(text, fname, has_text=True, is_scanned=False)
        assert info["doc_event_type"] == "document_served", f"Should not be appealable: {fname} / {text}"

    # 3 statutory appealable civil rulings (Art. 157 CPL) -> ruling_served
    appealable_cases = [
        (
            "民事裁定书.pdf",
            "民事裁定书 裁定如下：对原告的起诉，本院不予受理。如不服本裁定，可以在裁定书送达之日起十日内递交上诉状。",
        ),
        (
            "民事裁定书.pdf",
            "民事裁定书 裁定如下：驳回被告对本案管辖权提出的异议。",
        ),
        (
            "民事裁定书.pdf",
            "民事裁定书 裁定如下：驳回原告上海某公司的起诉。",
        ),
    ]
    for fname, text in appealable_cases:
        info = _extract_court_fields_from_text(text, fname, has_text=True, is_scanned=False)
        assert info["doc_event_type"] == "ruling_served", f"Should be appealable: {text}"

    # Scanned/ambiguous generic civil ruling without subtype -> None (stays pending for manual check)
    ambiguous = _extract_court_fields_from_text("", "民事裁定书.pdf", has_text=False, is_scanned=True)
    assert ambiguous["doc_event_type"] is None

    # Criminal & administrative rulings remain ruling_served
    assert classify_ruling_event_type("刑事裁定书 （2026）沪01刑初10号") == "ruling_served"
    assert classify_ruling_event_type("行政裁定书 （2026）沪01行初10号") == "ruling_served"


def test_spaced_court_summons_pdf_extracts_case_no_time_location_and_names() -> None:
    raw_pdf_text = (
        "上海市第一中级人民法院\n"
        "传 票\n"
        "案号 （2026）沪 01 民终 25760 号\n"
        "案由 合伙合同纠纷\n"
        "被传唤人 王静\n"
        "传唤事由 庭询谈话\n"
        "应到时间 2027 年 01 月 14 日 10:00\n"
        "应到处所 虹桥路 1200 号第二十八法庭(九楼)\n"
        "审判长 庞建新\n"
        "书记员 张 庆\n"
    )
    info = _extract_court_fields_from_text(
        raw_pdf_text,
        "2026-12-03_未立案_传票（王静）.pdf",
        has_text=True,
        is_scanned=False,
    )
    assert info["document_type"] == "传票"
    assert info["doc_event_type"] == "hearing_scheduled"
    assert info["case_no"] == "（2026）沪01民终25760号"
    assert info["hearing_time"] == "2027-01-14T10:00:00+08:00"
    assert info["hearing_location"] == "虹桥路1200号第二十八法庭(九楼)"
    assert info["summons_reason"] == "庭询谈话"
    assert info["cause_of_action"] == "合伙合同纠纷"
    assert info["summoned_party"] == "王静"
    assert info["judge_name"] == "庞建新"
    assert info["clerk_name"] == "张庆"

    assert infer_procedure_subtype_from_case_number(CaseCategory.CIVIL, "（2026）沪01民终25760号") == "二审"
    assert infer_procedure_subtype_from_case_number(CaseCategory.CIVIL, "（2026）沪01民再12号") == "再审"
    assert infer_procedure_subtype_from_case_number(CaseCategory.CRIMINAL, "（2026）沪01刑终5号") == "刑事二审"
    assert infer_procedure_subtype_from_case_number(CaseCategory.ADMINISTRATIVE, "（2026）沪01行终3号") == "行政二审"

    # Summons PDF client inference excludes team lawyer names
    assert infer_client_name_from_parsed_docs([info], lawyer_names={"张晨"}) == "王静"
    assert infer_client_name_from_parsed_docs([info], lawyer_names={"王静"}) is None

    # Ruling/judgment PDF party-agent extraction & cause_of_action extraction
    ruling_text = (
        "上海市嘉定区人民法院\n民事裁定书\n（2026）沪0114民初14969号\n"
        "原告：章岩，女，2004年2月15日生。\n"
        "委托诉讼代理人：周悦，北京市京师（上海）律师事务所律师。\n"
        "被告：葛四才，男。\n"
        "被告：上海亚宙运输有限公司，住所地上海市。\n"
        "原告章岩与被告葛四才、上海亚宙运输有限公司机动车交通事故责任纠纷一案，本院裁定如下：\n"
        "本案转为普通程序独任审理。\n"
    )
    ruling_info = _extract_court_fields_from_text(
        ruling_text, "民事裁定书.pdf", has_text=True, is_scanned=False
    )
    assert ruling_info["cause_of_action"] == "机动车交通事故责任纠纷"
    assert infer_client_name_from_parsed_docs([ruling_info], lawyer_names={"周悦"}) == "章岩"
    assert infer_client_name_from_parsed_docs([ruling_info], lawyer_names={"张合伙人"}) == "章岩"


    sms_parsed = parse_sms_regex("【上海一中院】案号 （2026）沪 01 民终 25760 号，应到时间 2027 年 01 月 14 日 10：00 开庭。")
    assert sms_parsed["case_number"] == "（2026）沪01民终25760号"
    assert sms_parsed["case_category_guess"] == "civil"
    assert sms_parsed["hearing_time"] == "2027-01-14T10:00:00+08:00"

    from app.services.triage_archiver import extract_judge_info_from_payload

    j_name, j_phone = extract_judge_info_from_payload(
        {"judge_name": "庞建新", "clerk_name": "张庆", "judge_phone": "021-34254567"}
    )
    assert j_name == "庞建新（书记员：张庆）"
    assert j_phone == "021-34254567"

    j_from_docs, _ = extract_judge_info_from_payload(
        {"parsed_docs": [{"judge_name": "吕燕娜", "clerk_name": "杨莹"}]}
    )
    assert j_from_docs == "吕燕娜（书记员：杨莹）"


