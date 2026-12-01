"""Regression tests for audit pipeline fixes (PIPE-1..PIPE-8 and FE-2 single-item API)."""

from __future__ import annotations

import asyncio
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.api import inbox as inbox_api
from app.config import Settings, get_settings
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
    SmsInbound,
    TriageStatus,
    User,
    utcnow,
)
from app.services import court_fetcher, file_bridge, invoice_fetcher, triage_archiver, triage_pipeline
from app.services.court_fetcher import CourtFetchResult
from app.services.reminder_scheduler import (
    ReminderSweepSummary,
    _build_triage_card_actions,
    _deliver_with_idempotency,
    evaluate_due_reminders,
)
from app.services.sms_parser import match_case_with_confidence
from app.services.triage_archiver import (
    apply_triage_to_case,
    build_confirm_kwargs_from_triage,
)
from app.services.triage_pipeline import enrich_and_fetch_triage_item
from app.services.wecom_callback import (
    execute_triage_quick_action,
    parse_triage_event_key,
)
from app.services.wecom_notifier import (
    _WECOM_TOKEN_CACHE,
    _send_wecom_batch,
    clear_wecom_token_cache,
)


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
    delivery_keys: list[str] | None = None,
    doc_paths: list[str] | None = None,
) -> None:
    with Session(engine) as session:
        if delivery_keys:
            for key in delivery_keys:
                row = session.exec(
                    select(ReminderDelivery).where(ReminderDelivery.idempotency_key == key)
                ).first()
                if row is not None:
                    session.delete(row)
        if triage_ids:
            for tid in triage_ids:
                for d in session.exec(
                    select(ReminderDelivery).where(
                        ReminderDelivery.source_type == "triage_alert",
                        ReminderDelivery.source_id == tid,
                    )
                ).all():
                    session.delete(d)
                for log in session.exec(
                    select(AuditLog).where(
                        AuditLog.entity_type == "inbox_triage_item",
                        AuditLog.entity_id == tid,
                    )
                ).all():
                    session.delete(log)
                item = session.get(InboxTriageItem, tid)
                if item is not None:
                    session.delete(item)
        if doc_paths:
            for rel in doc_paths:
                doc = session.exec(select(Document).where(Document.rel_file_path == rel)).first()
                if doc is not None:
                    session.delete(doc)
        if schedule_ids:
            for scid in schedule_ids:
                for d in session.exec(
                    select(ReminderDelivery).where(
                        ReminderDelivery.source_type == "schedule",
                        ReminderDelivery.source_id == scid,
                    )
                ).all():
                    session.delete(d)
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
                for doc in session.exec(select(Document).where(Document.case_id == cid)).all():
                    session.delete(doc)
                for m in session.exec(select(CaseMember).where(CaseMember.case_id == cid)).all():
                    session.delete(m)
                for log in session.exec(select(AuditLog).where(AuditLog.case_id == cid)).all():
                    session.delete(log)
                c = session.get(Case, cid)
                if c is not None:
                    session.delete(c)
        if sms_ids:
            for sid in sms_ids:
                sms = session.get(SmsInbound, sid)
                if sms is not None:
                    session.delete(sms)
        session.commit()


def test_pipe1_enrich_aborts_writeback_when_finalized_concurrently(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PIPE-1: Concurrent confirm/ignore during slow fetch must not be overwritten or double-archived."""
    lawyer_headers = _login(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    tag = secrets.token_hex(4)
    case_no = f"（2026）沪0101民初{int(tag, 16) % 90000 + 10000}号"

    case_ids: list[int] = []
    triage_ids: list[int] = []
    try:
        c_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": f"并发保护案_{tag}",
                "case_number": case_no,
                "case_category": "civil",
                "client_name": "并发委托人",
                "visibility": "team",
            },
        )
        assert c_resp.status_code == 201, c_resp.text
        case_id = c_resp.json()["case"]["id"]
        case_ids.append(case_id)

        with Session(engine) as session:
            t_confirm = InboxTriageItem(
                owner_user_id=me["id"],
                matched_case_id=case_id,
                item_type="judicial_stage_and_doc",
                status=TriageStatus.PENDING,
                extracted_payload={
                    "case_number": case_no,
                    "event_type_guess": "judgment_served",
                    "event_date": datetime.now(timezone.utc).date().isoformat(),
                    "court_links": [{"url": "https://zxfw.court.gov.cn/mock", "params": {}}],
                    "llm_assisted": True,
                },
                downloaded_files=[],
            )
            t_ignore = InboxTriageItem(
                owner_user_id=me["id"],
                matched_case_id=case_id,
                item_type="judicial_stage_and_doc",
                status=TriageStatus.PENDING,
                extracted_payload={
                    "case_number": case_no,
                    "court_links": [{"url": "https://zxfw.court.gov.cn/mock2", "params": {}}],
                    "llm_assisted": True,
                },
                downloaded_files=[],
            )
            session.add(t_confirm)
            session.add(t_ignore)
            session.commit()
            session.refresh(t_confirm)
            session.refresh(t_ignore)
            assert t_confirm.id is not None and t_ignore.id is not None
            triage_ids.extend([t_confirm.id, t_ignore.id])
            t_confirm_id = t_confirm.id
            t_ignore_id = t_ignore.id

        async def _fake_fetch_confirm(*args: Any, **kwargs: Any) -> CourtFetchResult:
            # Simulate lawyer manually confirming while slow fetch is running
            resp = client.post(
                f"/api/inbox/{t_confirm_id}/confirm",
                headers=lawyer_headers,
                json={
                    "case_id": case_id,
                    "event_type": "judgment_served",
                    "event_date": datetime.now(timezone.utc).date().isoformat(),
                },
            )
            assert resp.status_code == 200, resp.text
            return CourtFetchResult(
                status="manual_required",
                tier_used="tier1_api",
                manual_reason="应被丢弃的过期抓取降级结果",
            )

        monkeypatch.setattr(triage_pipeline, "fetch_court_documents", _fake_fetch_confirm)
        asyncio.run(enrich_and_fetch_triage_item(t_confirm_id))

        with Session(engine) as session:
            refreshed = session.get(InboxTriageItem, t_confirm_id)
            assert refreshed is not None
            assert refreshed.status == TriageStatus.CONFIRMED
            assert refreshed.error_or_manual_reason is None
            events = session.exec(select(CaseEvent).where(CaseEvent.case_id == case_id)).all()
            assert len(events) == 1

        async def _fake_fetch_ignore(*args: Any, **kwargs: Any) -> CourtFetchResult:
            resp = client.post(f"/api/inbox/{t_ignore_id}/ignore", headers=lawyer_headers)
            assert resp.status_code == 200, resp.text
            return CourtFetchResult(
                status="manual_required",
                tier_used="tier1_api",
                manual_reason="忽略后不应被覆写",
            )

        monkeypatch.setattr(triage_pipeline, "fetch_court_documents", _fake_fetch_ignore)
        with Session(engine) as ext_session:
            asyncio.run(enrich_and_fetch_triage_item(t_ignore_id, session=ext_session))

        with Session(engine) as session:
            refreshed_ign = session.get(InboxTriageItem, t_ignore_id)
            assert refreshed_ign is not None
            assert refreshed_ign.status == TriageStatus.IGNORED
            assert refreshed_ign.error_or_manual_reason is None
    finally:
        _cleanup(case_ids=case_ids, triage_ids=triage_ids)


def test_pipe2_reminder_idempotency_conflict_preserves_batch(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PIPE-2: UniqueViolation on one reminder key must skip cleanly without rolling back others."""
    lawyer_headers = _login(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    tag = secrets.token_hex(4)
    key1 = f"test_pipe2_ok:{tag}"
    key2 = f"test_pipe2_conflict:{tag}"
    delivery_keys = [key1, key2]
    triage_ids: list[int] = []

    try:
        with Session(engine) as session:
            owner = session.get(User, me["id"])
            assert owner is not None
            users_by_id = {me["id"]: owner}
            now_utc = utcnow()
            summary = ReminderSweepSummary(evaluated_at=now_utc)
            settings = get_settings()

            # 1. First reminder succeeds and is immediately committed
            _deliver_with_idempotency(
                session=session,
                idempotency_key=key1,
                source_type="triage_alert",
                source_id=999001,
                recipient_ids=[me["id"]],
                scheduled_at_utc=now_utc,
                is_completed_skip=False,
                title="第一条提醒",
                markdown_body="应当持久化不被回滚",
                users_by_id=users_by_id,
                summary=summary,
                settings=settings,
                http_client=None,
                now_utc=now_utc,
            )
            assert summary.sent_count == 1

            # 2. Simulate concurrent worker inserting key2 right before our SAVEPOINT insert
            dispatch_calls: list[str] = []
            orig_begin_nested = session.begin_nested

            def _racing_begin_nested() -> Any:
                with Session(engine) as rival:
                    rival.add(
                        ReminderDelivery(
                            idempotency_key=key2,
                            source_type="triage_alert",
                            source_id=999002,
                            recipient_user_ids=[me["id"]],
                            sent_user_ids=[],
                            retry_count=0,
                            scheduled_at=now_utc,
                            status="pending",
                        )
                    )
                    rival.commit()
                return orig_begin_nested()

            def _spy_dispatch(**kwargs: Any) -> Any:
                dispatch_calls.append(kwargs["title"])
                raise AssertionError("Duplicate push must not fire after IntegrityError")

            with monkeypatch.context() as mp:
                mp.setattr(session, "begin_nested", _racing_begin_nested)
                mp.setattr(
                    "app.services.reminder_scheduler.dispatch_notification_to_users",
                    _spy_dispatch,
                )

                _deliver_with_idempotency(
                    session=session,
                    idempotency_key=key2,
                    source_type="triage_alert",
                    source_id=999002,
                    recipient_ids=[me["id"]],
                    scheduled_at_utc=now_utc,
                    is_completed_skip=False,
                    title="冲突的第二条提醒",
                    markdown_body="不应重复推送",
                    users_by_id=users_by_id,
                    summary=summary,
                    settings=settings,
                    http_client=None,
                    now_utc=now_utc,
                )
            assert summary.already_processed_count == 1
            assert dispatch_calls == []

        with Session(engine) as verify_sess:
            row1 = verify_sess.exec(
                select(ReminderDelivery).where(ReminderDelivery.idempotency_key == key1)
            ).first()
            row2 = verify_sess.exec(
                select(ReminderDelivery).where(ReminderDelivery.idempotency_key == key2)
            ).first()
            assert row1 is not None and row1.status == "sent"
            assert row2 is not None and row2.status == "pending"

        # 3. Also verify evaluate_due_reminders skips an already-pending manual triage key
        with Session(engine) as session:
            tr = InboxTriageItem(
                owner_user_id=me["id"],
                item_type="judicial_stage_and_doc",
                status=TriageStatus.MANUAL_FETCH_REQUIRED,
                error_or_manual_reason="测试手动核验",
                extracted_payload={"case_number": f"（2026）测试{tag}号"},
            )
            session.add(tr)
            session.commit()
            session.refresh(tr)
            assert tr.id is not None
            triage_ids.append(tr.id)
            manual_key = f"triage_manual:{tr.id}"
            delivery_keys.append(manual_key)
            session.add(
                ReminderDelivery(
                    idempotency_key=manual_key,
                    source_type="triage_alert",
                    source_id=tr.id,
                    recipient_user_ids=[me["id"]],
                    sent_user_ids=[],
                    retry_count=0,
                    scheduled_at=utcnow(),
                    status="pending",
                )
            )
            session.commit()

            sweep = evaluate_due_reminders(session, now=utcnow())
            assert manual_key not in sweep.delivery_keys
            assert sweep.already_processed_count >= 1
    finally:
        _cleanup(triage_ids=triage_ids, delivery_keys=delivery_keys)


def test_pipe3_case_number_matching_no_false_exact_fallback(client: TestClient) -> None:
    """PIPE-3: Explicit unmatched case_number must not fall back to body substring; missing '号' needs digit boundary."""
    lawyer_headers = _login(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    num = int(secrets.token_hex(2), 16) % 800 + 100
    first_inst_no = f"（2025）沪0101民初{num}号"
    second_inst_no = f"（2026）沪01民终{num + 50}号"
    no_hao_case_no = f"（2026）鄂0102民初{num}"

    case_ids: list[int] = []
    try:
        r1 = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": f"一审原案_{num}",
                "case_number": first_inst_no,
                "case_category": "civil",
                "client_name": f"一审委托人{num}",
                "visibility": "team",
            },
        )
        r2 = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": f"漏号字在办案_{num}",
                "case_number": no_hao_case_no,
                "case_category": "civil",
                "client_name": f"漏号委托人{num}",
                "visibility": "team",
            },
        )
        assert r1.status_code == 201 and r2.status_code == 201
        case_ids.extend([r1.json()["case"]["id"], r2.json()["case"]["id"]])

        with Session(engine) as session:
            user = session.get(User, me["id"])
            assert user is not None

            # (a) Second-instance SMS mentions both first-instance and new second-instance case_number
            res_second = match_case_with_confidence(
                session,
                user,
                {"case_number": second_inst_no},
                extra_text=f"原审{first_inst_no}，现已立案{second_inst_no}，请按时应诉。",
            )
            assert res_second.confidence != "exact_case_number"
            assert res_second.case is None

            # (b) No extracted case_number, body has ...{num}4号 while DB has ...{num} (without '号')
            res_prefix_collision = match_case_with_confidence(
                session,
                user,
                {"case_number": None},
                extra_text=f"本院已受理（2026）鄂0102民初{num}4号案件，请查收传票。",
            )
            assert res_prefix_collision.case is None

            # (c) No extracted case_number, body has exact ...{num}号 -> still matches Case B
            res_valid_boundary = match_case_with_confidence(
                session,
                user,
                {"case_number": None},
                extra_text=f"本院已受理（2026）鄂0102民初{num}号案件，请查收传票。",
            )
            assert res_valid_boundary.confidence == "exact_case_number"
            assert res_valid_boundary.case is not None
            assert res_valid_boundary.case.id == r2.json()["case"]["id"]
    finally:
        _cleanup(case_ids=case_ids)


def test_pipe4_quick_confirm_respects_target_case_procedure_stage(client: TestClient) -> None:
    """PIPE-4: build_confirm_kwargs_from_triage must leave new_stage=None so apply_triage_to_case uses real subtype."""
    lawyer_headers = _login(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    tag = secrets.token_hex(4)
    case_ids: list[int] = []
    triage_ids: list[int] = []

    try:
        c_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": f"二审防倒退案_{tag}",
                "case_number": f"（2026）沪01民终{int(tag, 16) % 9000 + 1000}号",
                "case_category": "civil",
                "procedure_subtype": "二审",
                "current_stage": "开庭审理",
                "client_name": "二审委托人",
                "visibility": "team",
            },
        )
        assert c_resp.status_code == 201, c_resp.text
        case_id = c_resp.json()["case"]["id"]
        case_ids.append(case_id)

        with Session(engine) as session:
            user = session.get(User, me["id"])
            target_case = session.get(Case, case_id)
            assert user is not None and target_case is not None

            item = InboxTriageItem(
                owner_user_id=me["id"],
                matched_case_id=case_id,
                item_type="judicial_stage_and_doc",
                status=TriageStatus.PENDING,
                extracted_payload={
                    "event_type_guess": "evidence_notice_served",
                    "event_date": datetime.now(timezone.utc).date().isoformat(),
                    "suggested_stage": "一审立案与举证",
                },
            )
            session.add(item)
            session.commit()
            session.refresh(item)
            assert item.id is not None
            triage_ids.append(item.id)

            kwargs = build_confirm_kwargs_from_triage(item, target_case)
            assert kwargs["new_stage"] is None

            apply_triage_to_case(
                session,
                item=item,
                actor_user=user,
                target_case=target_case,
                **kwargs,
            )
            session.commit()
            session.refresh(target_case)
            # Must NOT overwrite with first-instance stage or regress from current_stage
            assert target_case.current_stage == "开庭审理"
    finally:
        _cleanup(case_ids=case_ids, triage_ids=triage_ids)


def test_pipe5_wecom_token_expired_evicts_cache_and_retries_once() -> None:
    """PIPE-5: WeCom 40001/40014/42001 evicts cached token, refreshes, and retries message/send once."""
    clear_wecom_token_cache()
    calls: list[tuple[str, str | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/gettoken"):
            calls.append(("gettoken", None))
            return httpx.Response(
                200,
                json={"errcode": 0, "access_token": "fresh_tok_999", "expires_in": 7200},
            )
        if request.url.path.endswith("/message/send"):
            tok = request.url.params.get("access_token")
            calls.append(("send", tok))
            if tok == "stale_tok_111":
                return httpx.Response(200, json={"errcode": 42001, "errmsg": "access_token expired"})
            return httpx.Response(200, json={"errcode": 0, "errmsg": "ok", "msgid": "m1"})
        return httpx.Response(404)

    settings = Settings(
        wecom_dry_run=False,
        wecom_corp_id="corp_pipe5",
        wecom_agent_id="1000001",
        wecom_secret="secret_pipe5",
    )
    _WECOM_TOKEN_CACHE[("corp_pipe5", "1000001")] = ("stale_tok_111", time.monotonic() + 7000)
    try:
        with httpx.Client(transport=httpx.MockTransport(_handler)) as mock_client:
            attempt = _send_wecom_batch(
                user_ids=[1],
                wecom_userids=["lawyer_a"],
                title="紧急提醒",
                markdown_body="测试刷新 token",
                textcard_url=None,
                card_buttons=None,
                settings=settings,
                http_client=mock_client,
            )
        assert attempt.ok is True
        assert calls == [
            ("send", "stale_tok_111"),
            ("gettoken", None),
            ("send", "fresh_tok_999"),
        ]
        assert _WECOM_TOKEN_CACHE[("corp_pipe5", "1000001")][0] == "fresh_tok_999"
    finally:
        clear_wecom_token_cache()


def test_pipe6_fetchers_and_retry_fetch_degrade_gracefully(
    client: TestClient,
    isolated_cases_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PIPE-6: Direct invoice timeout falls back, malformed zxfw JSON degrades, retry-fetch avoids 500."""
    _ = isolated_cases_root
    # (a) Invoice direct download network timeout continues to API artifact probe
    async def _timeout_pdf(url: str) -> bytes | None:
        raise httpx.ReadTimeout("simulated direct timeout")

    async def _ok_artifact(url: str) -> tuple[str, bytes, dict[str, Any]]:
        return ".pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n" + b"0" * 64, {"invoice_number": "12345678"}

    async def _fake_parse_inv(data: bytes, ext: str = ".pdf") -> dict[str, Any]:
        return {"invoice_number": "12345678", "buyer_name": "测试律所"}

    monkeypatch.setattr(invoice_fetcher, "_download_invoice_pdf_direct", _timeout_pdf)
    monkeypatch.setattr(invoice_fetcher, "_download_invoice_artifact_direct", _ok_artifact)
    monkeypatch.setattr(invoice_fetcher, "parse_invoice_bytes_with_ocr", _fake_parse_inv)

    inv_res = asyncio.run(
        invoice_fetcher.fetch_and_stage_invoice(
            {"invoice_links": [{"url": "https://pis.baiwang.com/inv?param=abc"}]}
        )
    )
    assert inv_res.status == "fetched"
    assert inv_res.rel_file_path is not None

    # (b) Court Tier-1 zxfw malformed data structures degrade gracefully without raising
    async def _bad_zxfw_str(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"success": True, "data": "unexpected-string"}

    monkeypatch.setattr(court_fetcher, "_post_zxfw_api", _bad_zxfw_str)
    res_bad_str, err_str, _ = asyncio.run(
        court_fetcher._tier1_fetch_zxfw(
            {"params": {"qdbh": "1", "sdbh": "2", "sdsin": "3"}},
            batch_key="b1",
            case_number=None,
            received_date="2026-12-01",
            phone_last4=None,
        )
    )
    assert res_bad_str is None and err_str is not None

    async def _bad_zxfw_items(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"success": True, "data": ["not-a-dict", None]}

    monkeypatch.setattr(court_fetcher, "_post_zxfw_api", _bad_zxfw_items)
    res_bad_items, err_items, _ = asyncio.run(
        court_fetcher._tier1_fetch_zxfw(
            {"params": {"qdbh": "1", "sdbh": "2", "sdsin": "3"}},
            batch_key="b2",
            case_number=None,
            received_date="2026-12-01",
            phone_last4=None,
        )
    )
    assert res_bad_items is None and err_items is not None

    # (c) retry-fetch catches unexpected fetch exception and degrades to MANUAL_FETCH_REQUIRED (HTTP 200)
    lawyer_headers = _login(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    triage_ids: list[int] = []
    try:
        with Session(engine) as session:
            tr = InboxTriageItem(
                owner_user_id=me["id"],
                item_type="judicial_stage_and_doc",
                status=TriageStatus.PENDING,
                extracted_payload={"court_links": [{"url": "https://zxfw.court.gov.cn/x", "params": {}}]},
            )
            session.add(tr)
            session.commit()
            session.refresh(tr)
            assert tr.id is not None
            triage_ids.append(tr.id)
            tid = tr.id

        async def _boom_enrich(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("unexpected playwright crash")

        monkeypatch.setattr(inbox_api, "enrich_and_fetch_triage_item", _boom_enrich)
        resp = client.post(
            f"/api/inbox/{tid}/retry-fetch",
            headers=lawyer_headers,
            json={"confirm_sign": True},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == TriageStatus.MANUAL_FETCH_REQUIRED.value
        assert "unexpected playwright crash" in (body["error_or_manual_reason"] or "")
    finally:
        _cleanup(triage_ids=triage_ids)


def test_pipe7_private_hijack_and_wecom_epoch_replay_guard(client: TestClient) -> None:
    """PIPE-7: Block cross-user hijack into PRIVATE case/schedule and reject replayed WeCom EventKey."""
    admin_headers = _login(client, "partner_admin")
    lawyer_headers = _login(client, "lead_lawyer")
    lawyer_me = client.get("/api/auth/me", headers=lawyer_headers).json()
    admin_me = client.get("/api/auth/me", headers=admin_headers).json()
    tag = secrets.token_hex(4)

    case_ids: list[int] = []
    triage_ids: list[int] = []
    schedule_ids: list[int] = []

    try:
        # Admin owns a PRIVATE case; lawyer owns a TEAM case, a triage item, and a team schedule
        admin_priv = client.post(
            "/api/cases",
            headers=admin_headers,
            json={
                "case_title": f"管理员私密案_{tag}",
                "case_category": "civil",
                "client_name": "管理员私密委托人",
                "visibility": "private",
            },
        )
        team_case = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": f"团队共享案_{tag}",
                "case_category": "civil",
                "client_name": "团队委托人",
                "visibility": "team",
            },
        )
        assert admin_priv.status_code == 201 and team_case.status_code == 201
        admin_priv_id = admin_priv.json()["case"]["id"]
        team_case_id = team_case.json()["case"]["id"]
        case_ids.extend([admin_priv_id, team_case_id])

        with Session(engine) as session:
            tr = InboxTriageItem(
                owner_user_id=lawyer_me["id"],
                matched_case_id=team_case_id,
                item_type="judicial_stage_and_doc",
                status=TriageStatus.PENDING,
                extracted_payload={"action_epoch": 0},
            )
            session.add(tr)
            session.commit()
            session.refresh(tr)
            assert tr.id is not None
            triage_ids.append(tr.id)
            tid = tr.id

            # Verify button EventKey contains action_epoch and parser supports new + legacy keys
            _, buttons = _build_triage_card_actions(tr, settings=get_settings())
            confirm_key = next(b["key"] for b in buttons if b["key"].startswith("triage:confirm:"))
            ignore_key = next(b["key"] for b in buttons if b["key"].startswith("triage:ignore:"))
            assert confirm_key == f"triage:confirm:{tid}:{team_case_id}:0"
            assert ignore_key == f"triage:ignore:{tid}::0"
            assert parse_triage_event_key(confirm_key) == ("confirm", tid, team_case_id, 0)
            assert parse_triage_event_key(ignore_key) == ("ignore", tid, None, 0)
            assert parse_triage_event_key(f"triage:confirm:{tid}:{team_case_id}") == (
                "confirm",
                tid,
                team_case_id,
                0,
            )
            assert parse_triage_event_key(f"triage:ignore:{tid}") == ("ignore", tid, None, 0)

        # (a) Admin cannot confirm lawyer's triage item into admin's PRIVATE case
        hijack_confirm = client.post(
            f"/api/inbox/{tid}/confirm",
            headers=admin_headers,
            json={"case_id": admin_priv_id},
        )
        assert hijack_confirm.status_code == 403

        with Session(engine) as session:
            admin_user = session.get(User, admin_me["id"])
            item_row = session.get(InboxTriageItem, tid)
            assert admin_user is not None and item_row is not None
            with pytest.raises(HTTPException) as exc_info:
                execute_triage_quick_action(
                    session,
                    item=item_row,
                    actor_user=admin_user,
                    action="confirm",
                    case_id=admin_priv_id,
                    expected_action_epoch=0,
                )
            assert exc_info.value.status_code == 403
            session.rollback()

        # (b) Admin cannot hijack lawyer's team schedule into admin's PRIVATE case or private schedule (None)
        st = datetime.now(timezone.utc) + timedelta(days=2)
        en = st + timedelta(hours=1)
        sc_resp = client.post(
            "/api/schedules",
            headers=lawyer_headers,
            json={
                "case_id": team_case_id,
                "category": "meeting",
                "title": f"团队日程_{tag}",
                "start_time": st.isoformat(),
                "end_time": en.isoformat(),
            },
        )
        assert sc_resp.status_code == 201, sc_resp.text
        sc_id = sc_resp.json()["id"]
        schedule_ids.append(sc_id)

        hijack_priv = client.patch(
            f"/api/schedules/{sc_id}",
            headers=admin_headers,
            json={"case_id": admin_priv_id},
        )
        assert hijack_priv.status_code == 403

        hijack_detach = client.patch(
            f"/api/schedules/{sc_id}",
            headers=admin_headers,
            json={"case_id": None},
        )
        assert hijack_detach.status_code == 403

        # (c) Reopen bumps action_epoch -> stale epoch=0 quick action rejected with 409 inside row lock
        ok_confirm = client.post(
            f"/api/inbox/{tid}/confirm",
            headers=lawyer_headers,
            json={"case_id": team_case_id},
        )
        assert ok_confirm.status_code == 200
        reopen_resp = client.post(f"/api/inbox/{tid}/reopen", headers=lawyer_headers)
        assert reopen_resp.status_code == 200

        with Session(engine) as session:
            lawyer_user = session.get(User, lawyer_me["id"])
            item_row = session.get(InboxTriageItem, tid)
            assert lawyer_user is not None and item_row is not None
            with pytest.raises(HTTPException) as replay_exc:
                execute_triage_quick_action(
                    session,
                    item=item_row,
                    actor_user=lawyer_user,
                    action="confirm",
                    case_id=team_case_id,
                    expected_action_epoch=0,
                )
            assert replay_exc.value.status_code == 409
            session.rollback()
    finally:
        _cleanup(case_ids=case_ids, triage_ids=triage_ids, schedule_ids=schedule_ids)


def test_pipe8_file_rollback_reopen_missing_file_and_ignore_confirmed(
    client: TestClient,
    isolated_cases_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PIPE-8: Rollback moves files back on error; reopen cleans missing files/docs; confirmed cannot be ignored."""
    lawyer_headers = _login(client, "lead_lawyer")
    me = client.get("/api/auth/me", headers=lawyer_headers).json()
    tag = secrets.token_hex(4)
    case_ids: list[int] = []
    triage_ids: list[int] = []

    try:
        c_resp = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": f"文件回滚测试案_{tag}",
                "case_category": "civil",
                "client_name": "回滚委托人",
                "visibility": "team",
            },
        )
        assert c_resp.status_code == 201
        case_id = c_resp.json()["case"]["id"]
        case_ids.append(case_id)

        # (a) apply_triage_to_case error rolls back moved file to original staging path
        staged_abs, staged_rel = file_bridge.save_staged_triage_file(
            f"rb_{tag}", "传票.pdf", b"%PDF-1.4 rollback test"
        )
        assert staged_abs.exists()

        with Session(engine) as session:
            user = session.get(User, me["id"])
            target_case = session.get(Case, case_id)
            assert user is not None and target_case is not None
            tr_rb = InboxTriageItem(
                owner_user_id=me["id"],
                matched_case_id=case_id,
                item_type="judicial_stage_and_doc",
                status=TriageStatus.PENDING,
                extracted_payload={},
                downloaded_files=[staged_rel],
            )
            session.add(tr_rb)
            session.commit()
            session.refresh(tr_rb)
            assert tr_rb.id is not None
            triage_ids.append(tr_rb.id)

            def _fail_derive(*args: Any, **kwargs: Any) -> list[Deadline]:
                raise RuntimeError("simulated deadline error")

            with monkeypatch.context() as mp:
                mp.setattr(triage_archiver, "derive_deadlines_for_event", _fail_derive)
                with pytest.raises(RuntimeError, match="simulated deadline error"):
                    apply_triage_to_case(
                        session,
                        item=tr_rb,
                        actor_user=user,
                        target_case=target_case,
                        event_type="judgment_served",
                        event_date=datetime.now(timezone.utc).date(),
                    )
            session.rollback()
            assert staged_abs.exists(), "File must be restored to staging path after apply failure"

        # (b) Reopen when archived file was deleted on NAS clears downloaded_files & stale Document, no 500 deadlock
        _, missing_rel = file_bridge.save_staged_triage_file(
            f"miss_{tag}", "判决书.pdf", b"%PDF-1.4 missing nas file test"
        )
        with Session(engine) as session:
            tr_miss = InboxTriageItem(
                owner_user_id=me["id"],
                matched_case_id=case_id,
                item_type="judicial_stage_and_doc",
                status=TriageStatus.PENDING,
                extracted_payload={},
                downloaded_files=[missing_rel],
            )
            session.add(tr_miss)
            session.commit()
            session.refresh(tr_miss)
            assert tr_miss.id is not None
            triage_ids.append(tr_miss.id)
            tid_miss = tr_miss.id

        conf_resp = client.post(
            f"/api/inbox/{tid_miss}/confirm",
            headers=lawyer_headers,
            json={"case_id": case_id},
        )
        assert conf_resp.status_code == 200, conf_resp.text
        archived_paths = conf_resp.json()["archived_documents"]
        assert len(archived_paths) == 1
        archived_abs = file_bridge.resolve_safe_path(archived_paths[0], must_exist=True)
        archived_abs.unlink()  # Simulate user deleting/moving file in Finder/NAS

        reopen_resp = client.post(f"/api/inbox/{tid_miss}/reopen", headers=lawyer_headers)
        assert reopen_resp.status_code == 200, reopen_resp.text
        assert reopen_resp.json()["downloaded_files"] == []

        with Session(engine) as session:
            stale = session.exec(
                select(Document).where(Document.rel_file_path == archived_paths[0])
            ).first()
            assert stale is None

        # Re-confirm must now succeed cleanly without FileNotFoundError 500 deadlock
        reconfirm = client.post(
            f"/api/inbox/{tid_miss}/confirm",
            headers=lawyer_headers,
            json={"case_id": case_id},
        )
        assert reconfirm.status_code == 200, reconfirm.text

        # (c) Confirmed triage item cannot be overwritten by ignore or batch-ignore
        ign_single = client.post(f"/api/inbox/{tid_miss}/ignore", headers=lawyer_headers)
        assert ign_single.status_code == 409

        ign_batch = client.post(
            "/api/inbox/batch-ignore",
            headers=lawyer_headers,
            json={"triage_ids": [tid_miss]},
        )
        assert ign_batch.status_code == 200
        assert ign_batch.json()["ignored_count"] == 0
    finally:
        _cleanup(case_ids=case_ids, triage_ids=triage_ids)


def test_fe2_get_single_inbox_item_and_private_isolation(client: TestClient) -> None:
    """FE-2: GET /api/inbox/{triage_id} returns single item and enforces PRIVATE isolation even against ADMIN."""
    admin_headers = _login(client, "partner_admin")
    lawyer_headers = _login(client, "lead_lawyer")
    lawyer_me = client.get("/api/auth/me", headers=lawyer_headers).json()
    tag = secrets.token_hex(4)

    case_ids: list[int] = []
    triage_ids: list[int] = []
    try:
        priv_case = client.post(
            "/api/cases",
            headers=lawyer_headers,
            json={
                "case_title": f"单条查询私密案_{tag}",
                "case_category": "civil",
                "client_name": "私密当事人",
                "visibility": "private",
            },
        )
        assert priv_case.status_code == 201
        priv_case_id = priv_case.json()["case"]["id"]
        case_ids.append(priv_case_id)

        with Session(engine) as session:
            tr_priv = InboxTriageItem(
                owner_user_id=lawyer_me["id"],
                matched_case_id=priv_case_id,
                item_type="judicial_stage_and_doc",
                status=TriageStatus.PENDING,
                extracted_payload={"case_number": f"（2026）私密{tag}号"},
            )
            session.add(tr_priv)
            session.commit()
            session.refresh(tr_priv)
            assert tr_priv.id is not None
            triage_ids.append(tr_priv.id)
            tid_priv = tr_priv.id

        # Owner can read single item
        ok_resp = client.get(f"/api/inbox/{tid_priv}", headers=lawyer_headers)
        assert ok_resp.status_code == 200, ok_resp.text
        data = ok_resp.json()
        assert data["id"] == tid_priv
        assert data["matched_case_id"] == priv_case_id

        # Even ADMIN is blocked from reading another user's PRIVATE triage item
        admin_resp = client.get(f"/api/inbox/{tid_priv}", headers=admin_headers)
        assert admin_resp.status_code == 403

        # Missing ID returns 404
        missing_resp = client.get("/api/inbox/99999999", headers=lawyer_headers)
        assert missing_resp.status_code == 404
    finally:
        _cleanup(case_ids=case_ids, triage_ids=triage_ids)
