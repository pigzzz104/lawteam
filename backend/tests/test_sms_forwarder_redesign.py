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
from app.models.entities import AuditLog, InboxTriageItem, ReminderDelivery, SmsInbound, User
from app.services import court_fetcher
from app.services.sms_normalizer import normalize_sms_request
from app.services.sms_parser import (
    build_sms_forward_filter_regex,
    is_relevant_business_sms,
    parse_sms_regex,
    parse_sms_with_optional_llm,
)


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
    ]
    for sample in must_match:
        assert compiled.search(sample), f"Expected regex to match: {sample}"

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
