"""Tests for Phase 2: deterministic ±2h schedule conflict service & proactive inbox enrichment."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlmodel import Session, select

from app.agent.config_service import update_agent_config
from app.agent.gateway import AgentLLMGateway
from app.agent.schemas import (
    GatewayTurnResult,
    ModelConfig,
    ProviderConfigInput,
)
from app.database import engine
from app.models.entities import (
    AgentConfig,
    Case,
    CaseCategory,
    CaseVisibility,
    HolidayRollMode,
    InboxTriageItem,
    NotifyTargetType,
    RiskLevel,
    ScheduleItem,
    SmsInbound,
    SystemRole,
    TriageStatus,
    User,
)
from app.services import proactive_enricher
from app.services.deadline_engine import calculate_due_date
from app.services.file_bridge import STANDARD_CASE_SUBFOLDERS
from app.services.proactive_enricher import (
    load_proactive_context,
    parse_ai_enrichment,
    run_proactive_enrichment,
)
from app.services.schedule_conflict import (
    build_schedule_conflict_map,
    find_schedule_conflicts,
)
from app.services.sms_parser import parse_sms_regex
from app.services.triage_pipeline import enrich_and_fetch_triage_item

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


# ---------------------------------------------------------------------------
# 1. Deterministic ±2h Schedule Conflict Service & PRIVATE Isolation
# ---------------------------------------------------------------------------
def test_schedule_conflict_detection_and_private_isolation() -> None:
    suffix = uuid.uuid4().hex[:8]
    with Session(engine) as session:
        admin = User(
            username=f"sc_admin_{suffix}",
            full_name="冲突管理员",
            hashed_password="x",
            system_role=SystemRole.ADMIN,
        )
        lawyer = User(
            username=f"sc_lawyer_{suffix}",
            full_name="私密案律师",
            hashed_password="x",
            system_role=SystemRole.LAWYER,
        )
        session.add(admin)
        session.add(lawyer)
        session.commit()
        session.refresh(admin)
        session.refresh(lawyer)
        assert admin.id is not None and lawyer.id is not None

        team_case = Case(
            case_title=f"团队案-{suffix}",
            case_number=f"（2026）沪01民初{suffix}号",
            case_category=CaseCategory.CIVIL,
            visibility=CaseVisibility.TEAM,
            owner_id=admin.id,
            client_name="团队委托人",
            folder_rel_path=f"sc_team_{suffix}",
        )
        private_case = Case(
            case_title=f"他人私密案-{suffix}",
            case_number=f"（2026）沪01刑初{suffix}号",
            case_category=CaseCategory.CRIMINAL,
            visibility=CaseVisibility.PRIVATE,
            owner_id=lawyer.id,
            client_name="私密委托人",
            folder_rel_path=f"sc_priv_{suffix}",
        )
        session.add(team_case)
        session.add(private_case)
        session.commit()
        session.refresh(team_case)
        session.refresh(private_case)
        assert team_case.id is not None and private_case.id is not None

        # Base query target: 2026-07-10 10:00-11:00 +08:00
        # 1) Overlapping team schedule: 10:30-11:30
        s_overlap = ScheduleItem(
            case_id=team_case.id,
            owner_id=admin.id,
            category="hearing",
            title="团队开庭重叠",
            start_time=datetime(2026, 7, 10, 10, 30, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            end_time=datetime(2026, 7, 10, 11, 30, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            location="第一法庭",
            risk_level=RiskLevel.HIGH,
            notify_target_type=NotifyTargetType.CASE_TEAM,
        )
        # 2) Nearby team schedule (45 min after 11:00 -> 11:45-12:30)
        s_nearby = ScheduleItem(
            case_id=team_case.id,
            owner_id=admin.id,
            category="meeting",
            title="团队临近调解",
            start_time=datetime(2026, 7, 10, 11, 45, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            end_time=datetime(2026, 7, 10, 12, 30, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            risk_level=RiskLevel.NORMAL,
            notify_target_type=NotifyTargetType.CASE_TEAM,
        )
        # 3) Beyond ±2h window (13:30-14:30 -> 150 min gap)
        s_far = ScheduleItem(
            case_id=team_case.id,
            owner_id=admin.id,
            category="meeting",
            title="下午远期日程",
            start_time=datetime(2026, 7, 10, 13, 30, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            end_time=datetime(2026, 7, 10, 14, 30, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            risk_level=RiskLevel.NORMAL,
            notify_target_type=NotifyTargetType.CASE_TEAM,
        )
        # 4) Completed schedule at exact same time (must be ignored!)
        s_done = ScheduleItem(
            case_id=team_case.id,
            owner_id=admin.id,
            category="task",
            title="已完成日程",
            start_time=datetime(2026, 7, 10, 10, 0, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            end_time=datetime(2026, 7, 10, 11, 0, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            is_completed=True,
        )
        # 5) Lawyer's PRIVATE case schedule at 10:15-11:15 (ADMIN MUST NOT SEE!)
        s_private_case = ScheduleItem(
            case_id=private_case.id,
            owner_id=lawyer.id,
            category="detention_meet",
            title="私密案会见",
            start_time=datetime(2026, 7, 10, 10, 15, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            end_time=datetime(2026, 7, 10, 11, 15, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
        )
        # 6) Lawyer's private personal schedule (case_id=None, ADMIN MUST NOT SEE!)
        s_private_personal = ScheduleItem(
            case_id=None,
            owner_id=lawyer.id,
            category="task",
            title="律师私人行程",
            start_time=datetime(2026, 7, 10, 10, 20, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            end_time=datetime(2026, 7, 10, 11, 0, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            notify_target_type=NotifyTargetType.SELF,
        )
        created_scheds = [s_overlap, s_nearby, s_far, s_done, s_private_case, s_private_personal]
        for s in created_scheds:
            session.add(s)
        session.commit()
        for s in created_scheds:
            session.refresh(s)

        # Query with naive Shanghai datetime to verify timezone alignment
        admin_conflicts = find_schedule_conflicts(
            session,
            admin,
            datetime(2026, 7, 10, 10, 0),  # noqa: DTZ001
            datetime(2026, 7, 10, 11, 0),  # noqa: DTZ001
            window_hours=2,
        )
        admin_titles = [c["title"] for c in admin_conflicts]
        assert "团队开庭重叠" in admin_titles
        assert "团队临近调解" in admin_titles
        assert "下午远期日程" not in admin_titles
        assert "已完成日程" not in admin_titles
        # Strict PRIVATE isolation: ADMIN must NEVER see lawyer's PRIVATE case or personal schedule!
        assert "私密案会见" not in admin_titles
        assert "律师私人行程" not in admin_titles

        overlap_item = next(c for c in admin_conflicts if c["title"] == "团队开庭重叠")
        assert overlap_item["overlap_type"] == "overlap"
        assert overlap_item["gap_minutes"] == 0
        assert overlap_item["case_title"] == team_case.case_title

        nearby_item = next(c for c in admin_conflicts if c["title"] == "团队临近调解")
        assert nearby_item["overlap_type"] == "nearby"
        assert nearby_item["gap_minutes"] == 45

        # Exclude self works
        filtered = find_schedule_conflicts(
            session,
            admin,
            datetime(2026, 7, 10, 10, 30, tzinfo=SHANGHAI_TZ),
            datetime(2026, 7, 10, 11, 30, tzinfo=SHANGHAI_TZ),
            exclude_schedule_id=s_overlap.id,
        )
        assert all(c["schedule_id"] != s_overlap.id for c in filtered)

        # Lawyer DOES see their own PRIVATE case & personal schedules
        lawyer_conflicts = find_schedule_conflicts(
            session,
            lawyer,
            datetime(2026, 7, 10, 10, 0, tzinfo=SHANGHAI_TZ),
            datetime(2026, 7, 10, 11, 0, tzinfo=SHANGHAI_TZ),
        )
        lawyer_titles = {c["title"] for c in lawyer_conflicts}
        assert "私密案会见" in lawyer_titles
        assert "律师私人行程" in lawyer_titles

        # Batch conflict map skips completed schedules and computes symmetric pairs
        assert s_overlap.id is not None and s_nearby.id is not None and s_far.id is not None
        cmap = build_schedule_conflict_map(
            [s_overlap, s_nearby, s_far, s_done],
            window_hours=2,
            case_title_map={team_case.id: team_case.case_title},
        )
        assert s_done.id not in cmap
        assert s_overlap.id in cmap and any(c["schedule_id"] == s_nearby.id for c in cmap[s_overlap.id])
        assert s_nearby.id in cmap and any(c["schedule_id"] == s_overlap.id for c in cmap[s_nearby.id])
        # s_nearby ends at 12:30, s_far starts at 13:30 (60 min gap -> within ±2h!)
        assert any(c["schedule_id"] == s_far.id and c["gap_minutes"] == 60 for c in cmap[s_nearby.id])
        # s_overlap ends at 11:30, s_far starts at 13:30 (120 min gap -> boundary <= 2h!)
        assert any(c["schedule_id"] == s_far.id and c["gap_minutes"] == 120 for c in cmap[s_overlap.id])

        # Cleanup
        for s in created_scheds:
            session.delete(s)
        session.commit()
        session.delete(team_case)
        session.delete(private_case)
        session.commit()
        session.delete(admin)
        session.delete(lawyer)
        session.commit()


# ---------------------------------------------------------------------------
# 2. Proactive Enricher: Switch Gate, Full Enrichment, PRIVATE Isolation,
#    Deadline Engine Determinism, PENDING Guard, and Error Degradation
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_proactive_enrichment_disabled_skips_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    suffix = uuid.uuid4().hex[:8]
    llm_calls = 0

    async def fake_complete_turn(*args: Any, **kwargs: Any) -> GatewayTurnResult:
        nonlocal llm_calls
        llm_calls += 1
        return GatewayTurnResult(
            text="{}",
            protocol="openai_compatible",
            model_id="deepseek-chat",
        )

    monkeypatch.setattr(AgentLLMGateway, "complete_turn", fake_complete_turn)

    with Session(engine) as session:
        user = User(
            username=f"pe_off_{suffix}",
            full_name="关闭开关测试",
            hashed_password="x",
            system_role=SystemRole.ADMIN,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        assert user.id is not None

        for cfg in session.exec(select(AgentConfig)).all():
            session.delete(cfg)
        session.commit()
        saved_cfg = update_agent_config(
            session,
            assistant_enabled=True,
            proactive_enabled=False,
            default_model_id="deepseek-chat",
            providers=[
                ProviderConfigInput(
                    id="ds-test",
                    label="DeepSeek",
                    protocol="openai_compatible",
                    base_url="https://api.deepseek.com/v1",
                    api_key="sk-test-off",
                    models=[ModelConfig(id="deepseek-chat", label="DeepSeek Chat")],
                )
            ],
        )

        ctx = load_proactive_context(session, user)
        assert ctx.enabled is False

        sms = SmsInbound(
            receiver_user_id=user.id,
            content="书记员通知：下周二开庭改期，请及时查看。",
            content_hash=f"h_{suffix}",
            dedup_key=f"d_{suffix}",
            sms_category="court_service",
        )
        session.add(sms)
        session.commit()
        session.refresh(sms)

        triage_payload = parse_sms_regex(sms.content)
        triage_payload["court_name"] = "上海市浦东新区人民法院"
        triage = InboxTriageItem(
            sms_id=sms.id,
            owner_user_id=user.id,
            item_type="judicial_stage_and_doc",
            status=TriageStatus.PENDING,
            extracted_payload=triage_payload,
        )
        session.add(triage)
        session.commit()
        session.refresh(triage)
        assert triage.id is not None

        await enrich_and_fetch_triage_item(triage.id, run_fetch=False, session=session)
        session.refresh(triage)

        assert llm_calls == 0
        assert "ai_enrichment" not in (triage.extracted_payload or {})
        assert triage.status == TriageStatus.PENDING

        # Cleanup
        session.delete(triage)
        session.commit()
        session.delete(sms)
        session.delete(saved_cfg)
        session.delete(user)
        session.commit()


@pytest.mark.asyncio
async def test_proactive_enrichment_full_capabilities_and_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid.uuid4().hex[:8]
    captured_user_prompts: list[str] = []

    with Session(engine) as session:
        owner = User(
            username=f"pe_owner_{suffix}",
            full_name="主办管理员",
            hashed_password="x",
            system_role=SystemRole.ADMIN,
        )
        other_lawyer = User(
            username=f"pe_other_{suffix}",
            full_name="私密案同事",
            hashed_password="x",
            system_role=SystemRole.LAWYER,
        )
        session.add(owner)
        session.add(other_lawyer)
        session.commit()
        session.refresh(owner)
        session.refresh(other_lawyer)
        assert owner.id is not None and other_lawyer.id is not None

        team_case = Case(
            case_title=f"未来科技买卖合同案-{suffix}",
            case_number=f"（2026）沪0115民初{suffix}号",
            case_category=CaseCategory.CIVIL,
            visibility=CaseVisibility.TEAM,
            owner_id=owner.id,
            client_name="上海未来科技有限公司",
            opponent_name="华东供应链有限公司",
            folder_rel_path=f"pe_team_{suffix}",
        )
        # Other lawyer's PRIVATE case with similar client name — MUST NOT be exposed to owner (even ADMIN!)
        private_case = Case(
            case_title=f"私密未来科技刑事案-{suffix}",
            case_number=f"（2026）沪0115刑初{suffix}号",
            case_category=CaseCategory.CRIMINAL,
            visibility=CaseVisibility.PRIVATE,
            owner_id=other_lawyer.id,
            client_name="上海未来科技有限公司",
            folder_rel_path=f"pe_priv_{suffix}",
        )
        session.add(team_case)
        session.add(private_case)
        session.commit()
        session.refresh(team_case)
        session.refresh(private_case)
        assert team_case.id is not None and private_case.id is not None

        existing_hearing = ScheduleItem(
            case_id=team_case.id,
            owner_id=owner.id,
            category="hearing",
            title="未来科技案一审开庭",
            start_time=datetime(2026, 12, 25, 9, 30, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            end_time=datetime(2026, 12, 25, 11, 0, tzinfo=SHANGHAI_TZ).astimezone(timezone.utc),
            location="第三法庭",
        )
        session.add(existing_hearing)
        session.commit()
        session.refresh(existing_hearing)
        assert existing_hearing.id is not None

        for cfg in session.exec(select(AgentConfig)).all():
            session.delete(cfg)
        session.commit()
        saved_cfg = update_agent_config(
            session,
            assistant_enabled=False,
            proactive_enabled=True,
            default_model_id="deepseek-chat",
            providers=[
                ProviderConfigInput(
                    id="ds-proactive",
                    label="DeepSeek",
                    protocol="openai_compatible",
                    base_url="https://api.deepseek.com/v1",
                    api_key="sk-test-on",
                    models=[ModelConfig(id="deepseek-chat", label="DeepSeek Chat")],
                )
            ],
        )

        # Mock LLM returning:
        # - suggested_fields including court_name (which regex already has -> MUST NOT overwrite!)
        # - multi_doc_hints including one invalid folder name (-> must normalize to STANDARD_CASE_SUBFOLDERS)
        # - candidate_cases containing BOTH team_case.id AND hallucinated/leaked private_case.id!
        # - reschedule_hint matching existing_hearing
        # - custom_deadline_hints: base_date=2026-09-28 + 3 days -> raw 2026-10-01 (National Day!)
        #   must be rolled forward by deadline_engine.calculate_due_date!
        mock_payload = {
            "summary": "未来科技案开庭改期，并要求限期提交补充质证意见",
            "suggested_fields": {
                "court_name": "试图覆写既有法院名",
                "hearing_location": "第八法庭",
                "doc_title_hint": "开庭改期通知与质证通知书",
                "hearing_time": "2026-09-30T14:00:00+08:00",
                "client_hint": "上海未来科技有限公司",
                "opponent_name": "华东供应链有限公司",
                "parties": ["上海未来科技有限公司", "华东供应链有限公司"],
            },
            "multi_doc_hints": [
                {
                    "doc_title": "传票（改期）",
                    "doc_type": "传票",
                    "suggested_folder": "01_司法与程序文书",
                    "summary": "改期至9月30日下午2点",
                },
                {
                    "doc_title": "补充证据清单",
                    "doc_type": "证据材料",
                    "suggested_folder": "不存在的非法目录",
                    "summary": "对方补充提交的对账单",
                },
            ],
            "candidate_cases": [
                {
                    "case_id": team_case.id,
                    "confidence": 0.92,
                    "reason": "委托人与案情关键词完全吻合",
                },
                {
                    "case_id": private_case.id,
                    "confidence": 0.99,
                    "reason": "试图越权推荐他人私密案",
                },
            ],
            "reschedule_hint": {
                "schedule_id": existing_hearing.id,
                "case_id": team_case.id,
                "new_start_time": "2026-12-30T14:00:00+08:00",
                "new_location": "第八法庭",
                "reason": "法庭调整排期",
                "evidence_quote": "原定12月25日开庭改期至12月30日14:00第八法庭",
            },
            "custom_deadline_hints": [
                {
                    "title": "提交补充质证意见",
                    "base_date": "2026-09-28",
                    "duration_days": 3,
                    "holiday_roll_mode": "roll_workday",
                    "risk_level": "high",
                    "evidence_quote": "请于收到本通知（2026年9月28日）之日起3日内提交补充质证意见",
                },
                {
                    "title": "补交鉴定费",
                    "explicit_due_date": "2026-10-01",
                    "holiday_roll_mode": "calendar_exact",
                    "risk_level": "critical",
                    "evidence_quote": "须于2026年10月1日前完成缴费",
                },
            ],
        }

        async def fake_complete_turn(
            self: AgentLLMGateway,
            model: Any,
            messages: Any,
            **kwargs: Any,
        ) -> GatewayTurnResult:
            captured_user_prompts.append(messages[0].content)
            import json as _json

            return GatewayTurnResult(
                text=_json.dumps(mock_payload, ensure_ascii=False),
                protocol=model.protocol,
                model_id=model.model_id,
            )

        monkeypatch.setattr(AgentLLMGateway, "complete_turn", fake_complete_turn)

        # SMS intentionally has NO exact case_number so item MUST remain PENDING!
        sms = SmsInbound(
            receiver_user_id=owner.id,
            content="浦东法院书记员通知：未来科技那个案子原定9月25日开庭改期至9月30日14:00第八法庭，请于9月28日起3日内提交补充质证意见。",
            content_hash=f"h_full_{suffix}",
            dedup_key=f"d_full_{suffix}",
            sms_category="court_service",
        )
        session.add(sms)
        session.commit()
        session.refresh(sms)

        triage_payload = parse_sms_regex(sms.content)
        triage_payload["court_name"] = "上海市浦东新区人民法院"
        triage = InboxTriageItem(
            sms_id=sms.id,
            owner_user_id=owner.id,
            item_type="judicial_stage_and_doc",
            status=TriageStatus.PENDING,
            extracted_payload=triage_payload,
        )
        session.add(triage)
        session.commit()
        session.refresh(triage)
        assert triage.id is not None

        await enrich_and_fetch_triage_item(triage.id, run_fetch=False, session=session)
        session.refresh(triage)

        # 1. Verify PRIVATE case was NEVER sent to LLM prompt
        assert len(captured_user_prompts) == 1
        assert private_case.case_title not in captured_user_prompts[0]
        assert str(private_case.case_number) not in captured_user_prompts[0]

        # 2. Verify NO auto-archive without exact case number (remains PENDING!)
        assert triage.status == TriageStatus.PENDING
        assert triage.extracted_payload.get("court_name") == "上海市浦东新区人民法院"

        enrichment = parse_ai_enrichment(triage.extracted_payload)
        assert enrichment is not None
        assert enrichment.status == "completed"

        # 3. Existing regex field court_name NOT overwritten or duplicated in suggested_fields
        assert "court_name" not in enrichment.suggested_fields
        assert enrichment.suggested_fields["hearing_location"] == "第八法庭"
        assert enrichment.suggested_fields["hearing_time"] == "2026-09-30T14:00:00+08:00"
        assert enrichment.suggested_fields["client_hint"] == "上海未来科技有限公司"
        assert enrichment.suggested_fields["opponent_name"] == "华东供应链有限公司"
        assert "parties" not in enrichment.suggested_fields

        # 4. Multi-doc hints sanitized to valid STANDARD_CASE_SUBFOLDERS
        assert len(enrichment.multi_doc_hints) == 2
        for h in enrichment.multi_doc_hints:
            assert h.suggested_folder in STANDARD_CASE_SUBFOLDERS

        # 5. Candidate cases strictly filtered: private_case.id stripped even though LLM returned it!
        assert [c.case_id for c in enrichment.candidate_cases] == [team_case.id]
        assert enrichment.candidate_cases[0].case_title == team_case.case_title

        # 6. Reschedule hint enriched with authoritative DB old time/location
        assert enrichment.reschedule_hint is not None
        assert enrichment.reschedule_hint.schedule_id == existing_hearing.id
        assert enrichment.reschedule_hint.old_location == "第三法庭"
        assert enrichment.reschedule_hint.new_location == "第八法庭"
        assert enrichment.reschedule_hint.new_start_time == "2026-12-30T14:00:00+08:00"

        # 7. Custom deadline hints deterministically computed by deadline_engine (National Day holiday roll!)
        assert len(enrichment.custom_deadline_hints) == 2
        dl1 = enrichment.custom_deadline_hints[0]
        expected_calc = calculate_due_date(
            event_date=date(2026, 9, 28),
            duration_value=3,
            duration_unit="days",
            holiday_roll_mode=HolidayRollMode.ROLL_FORWARD_WORKDAY,
        )
        assert dl1.raw_due_date == "2026-10-01"
        assert dl1.due_date == expected_calc.due_date.isoformat()
        assert dl1.due_date != "2026-10-01"  # Rolled forward past National Day holiday
        assert dl1.roll_reason == expected_calc.roll_reason

        dl2 = enrichment.custom_deadline_hints[1]
        assert dl2.due_date == "2026-10-01"  # calendar_exact does not roll

        # Cleanup
        session.delete(triage)
        session.commit()
        session.delete(sms)
        session.delete(existing_hearing)
        session.commit()
        session.delete(team_case)
        session.delete(private_case)
        session.delete(saved_cfg)
        session.commit()
        session.delete(owner)
        session.delete(other_lawyer)
        session.commit()


@pytest.mark.asyncio
async def test_proactive_enrichment_llm_failure_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid.uuid4().hex[:8]

    async def failing_complete_turn(*args: Any, **kwargs: Any) -> GatewayTurnResult:
        raise RuntimeError("Upstream 503 Service Unavailable")

    monkeypatch.setattr(AgentLLMGateway, "complete_turn", failing_complete_turn)

    with Session(engine) as session:
        user = User(
            username=f"pe_err_{suffix}",
            full_name="降级测试",
            hashed_password="x",
            system_role=SystemRole.ADMIN,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        assert user.id is not None

        for cfg in session.exec(select(AgentConfig)).all():
            session.delete(cfg)
        session.commit()
        saved_cfg = update_agent_config(
            session,
            proactive_enabled=True,
            default_model_id="deepseek-chat",
            providers=[
                ProviderConfigInput(
                    id="ds-err",
                    label="DeepSeek",
                    protocol="openai_compatible",
                    base_url="https://api.deepseek.com/v1",
                    api_key="sk-test-err",
                    models=[ModelConfig(id="deepseek-chat", label="DeepSeek Chat")],
                )
            ],
        )

        # Direct call returns None instead of raising
        ctx = load_proactive_context(session, user)
        assert ctx.enabled is True
        direct_res = await run_proactive_enrichment(
            context=ctx,
            item_type="judicial_stage_and_doc",
            sms_content="开庭通知测试",
            payload={},
        )
        assert direct_res is None

        # Full pipeline does NOT crash or switch triage to MANUAL_FETCH_REQUIRED on LLM error
        sms = SmsInbound(
            receiver_user_id=user.id,
            content="浦东法院通知：请查收材料。",
            content_hash=f"h_err_{suffix}",
            dedup_key=f"d_err_{suffix}",
            sms_category="court_service",
        )
        session.add(sms)
        session.commit()
        session.refresh(sms)

        triage_payload = parse_sms_regex(sms.content)
        triage_payload["court_name"] = "上海市浦东新区人民法院"
        triage = InboxTriageItem(
            sms_id=sms.id,
            owner_user_id=user.id,
            item_type="judicial_stage_and_doc",
            status=TriageStatus.PENDING,
            extracted_payload=triage_payload,
        )
        session.add(triage)
        session.commit()
        session.refresh(triage)
        assert triage.id is not None

        await enrich_and_fetch_triage_item(triage.id, run_fetch=False, session=session)
        session.refresh(triage)

        assert triage.status == TriageStatus.PENDING
        assert triage.extracted_payload.get("court_name") == "上海市浦东新区人民法院"
        assert "ai_enrichment" not in triage.extracted_payload

        # Cleanup
        session.delete(triage)
        session.commit()
        session.delete(sms)
        session.delete(saved_cfg)
        session.delete(user)
        session.commit()


def test_parse_ai_enrichment_handles_invalid_payloads() -> None:
    assert parse_ai_enrichment(None) is None
    assert parse_ai_enrichment({}) is None
    assert parse_ai_enrichment({"ai_enrichment": "corrupted"}) is None
    assert proactive_enricher.parse_ai_enrichment({"ai_enrichment": {"status": "bad"}}) is None
