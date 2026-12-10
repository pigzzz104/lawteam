"""End-to-end SMS ingestion -> parsing -> document fetching -> auto-archive / triage pipeline."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.config import get_settings
from app.core.constants import ALLOWED_CRIME_TYPES, AuditAction
from app.core.security import record_audit_log
from app.core.seed import resolve_default_subtype_and_stage
from app.database import engine
from app.models.entities import (
    AutoTriagePolicy,
    Case,
    CaseCategory,
    DeadlineRule,
    Document,
    InboxTriageItem,
    SmsInbound,
    TriageStatus,
    User,
)
from app.services.court_fetcher import (
    fetch_court_documents,
    infer_client_name_from_parsed_docs,
    infer_opponent_name_from_parsed_docs,
)
from app.services.deadline_engine import rule_matches_case
from app.services.invoice_fetcher import fetch_and_stage_invoice
from app.services.proactive_enricher import (
    ProactiveEnrichContext,
    load_proactive_context,
    run_proactive_enrichment,
)
from app.services.sms_normalizer import NormalizedSmsPayload
from app.services.sms_parser import (
    CaseMatchResult,
    extract_case_number_from_text,
    is_relevant_business_sms,
    is_sms_awaiting_link_part,
    is_sms_bare_link_part,
    match_case_with_confidence,
    normalize_case_number,
    parse_sms_regex,
    parse_sms_with_optional_llm,
    suggest_stage_for_event,
)
from app.services.triage_archiver import (
    CaseGlobalConflictError,
    apply_triage_to_case,
    auto_create_case_for_triage,
    find_global_cases_by_number,
    infer_procedure_subtype_from_case_number,
)

logger = logging.getLogger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
SPLIT_SMS_MERGE_WINDOW_SECONDS = 60


def _parse_event_date(raw: Any) -> date:
    if isinstance(raw, str) and len(raw.strip()) >= 10:
        try:
            return date.fromisoformat(raw.strip()[:10])
        except ValueError:
            pass
    return datetime.now(SHANGHAI_TZ).date()


def _parse_hearing_datetime(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return dt.replace(tzinfo=SHANGHAI_TZ) if dt.tzinfo is None else dt
    except ValueError:
        return None


def _apply_match_metadata(
    payload: dict[str, Any], match_res: CaseMatchResult
) -> dict[str, Any]:
    updated = dict(payload)
    updated["match_confidence"] = match_res.confidence
    if match_res.candidate_case_ids:
        updated["ambiguous_case_ids"] = match_res.candidate_case_ids
    else:
        updated.pop("ambiguous_case_ids", None)
    return updated


_JUDGMENT_RULING_EVENTS = frozenset(
    {
        "judgment_served",
        "judgment_effective",
        "ruling_served",
        "arbitration_award_served",
        "labor_final_award_served",
        "reconsideration_decision_served",
        "enforcement_objection_served",
    }
)


def _get_triage_policy_map(session: Session) -> dict[str, AutoTriagePolicy]:
    rows = list(session.exec(select(AutoTriagePolicy)).all())
    return {row.policy_key: row for row in rows}


def _policy_requires_confirm(
    policies: dict[str, AutoTriagePolicy], policy_key: str
) -> Optional[AutoTriagePolicy]:
    policy = policies.get(policy_key)
    if policy is not None and policy.mode == "require_confirm":
        return policy
    return None


def evaluate_and_apply_auto_triage(
    session: Session,
    *,
    owner: User,
    triage: InboxTriageItem,
    match_res: CaseMatchResult,
    allow_auto_archive: bool = True,
) -> InboxTriageItem:
    """Apply default auto-archive / auto-ignore when rules cover the item; otherwise leave PENDING."""
    assert owner.id is not None
    payload = _apply_match_metadata(dict(triage.extracted_payload or {}), match_res)

    if triage.status in (TriageStatus.CONFIRMED, TriageStatus.IGNORED):
        triage.extracted_payload = payload
        return triage

    if triage.status == TriageStatus.MANUAL_FETCH_REQUIRED:
        payload["triage_decision"] = "manual_fetch"
        payload["triage_reason"] = triage.error_or_manual_reason or "需要人工核验或手动取回文书"
        triage.extracted_payload = payload
        return triage

    if not allow_auto_archive or not get_settings().auto_archive_enabled:
        payload["triage_decision"] = "needs_confirm"
        payload["triage_reason"] = "已暂存，等待人工核对后确认入案"
        triage.extracted_payload = payload
        return triage

    policies = _get_triage_policy_map(session)

    # 1. Auto-ignore obvious non-business noise SMS (single semantic source of truth)
    if not is_relevant_business_sms(payload) and not triage.downloaded_files:
        payload["auto_ignored"] = True
        payload["triage_decision"] = "auto_ignored"
        payload["triage_reason"] = "非涉案/非程序通知短信，已自动忽略降噪"
        triage.status = TriageStatus.IGNORED
        triage.extracted_payload = payload
        record_audit_log(
            session,
            actor_user_id=owner.id,
            action=AuditAction.INBOX_AUTO_IGNORE,
            entity_type="inbox_triage_item",
            entity_id=triage.id,
            case_id=None,
            detail={"sms_category": payload.get("sms_category")},
        )
        return triage

    # 2. Electronic invoice default auto-archive when unambiguously matched (or clear case_number -> auto-create)
    if triage.item_type == "invoice_archive":
        if not triage.downloaded_files:
            payload["triage_decision"] = "needs_confirm"
            payload["triage_reason"] = "未获取到电子发票文件，请手动上传或补充信息"
            triage.extracted_payload = payload
            return triage

        inv_policy = _policy_requires_confirm(policies, "invoice_archive")
        if match_res.case is not None and match_res.case.is_archived:
            payload["triage_decision"] = "needs_confirm"
            payload["triage_reason"] = (
                f"匹配到已归档案件「{match_res.case.case_title}」，请人工确认是否重启归档"
            )
            triage.extracted_payload = payload
            return triage
        if (
            match_res.confidence in ("exact_case_number", "unique_client", "unique_client_alias")
            and match_res.case is not None
            and not match_res.case.is_archived
        ):
            if inv_policy is not None:
                payload["triage_decision"] = "needs_confirm"
                payload["triage_reason"] = (
                    f"已匹配案件「{match_res.case.case_title}」，但团队策略已将「{inv_policy.label}」设为人工二次复核"
                )
                triage.extracted_payload = payload
                return triage
            triage.extracted_payload = payload
            apply_triage_to_case(
                session,
                item=triage,
                actor_user=owner,
                target_case=match_res.case,
                file_subfolder="05_财务与发票",
                auto_archived=True,
                triage_reason=f"电子发票已自动匹配案件「{match_res.case.case_title}」并归档至「05_财务与发票」",
            )
            return triage

        # No accessible active match: if invoice/SMS explicitly carries a case_number, check global dedup & auto-create
        inv_case_no = normalize_case_number(payload.get("case_number"))
        if match_res.confidence == "none" and inv_case_no:
            if inv_policy is not None:
                payload["triage_decision"] = "needs_confirm"
                payload["triage_reason"] = (
                    f"识别到案号 {inv_case_no}，但团队策略已将「{inv_policy.label}」设为人工二次复核"
                )
                triage.extracted_payload = payload
                return triage
            try:
                created_target, did_create, related_hint = auto_create_case_for_triage(
                    session, owner=owner, payload=payload
                )
                if related_hint:
                    payload["related_case_hint"] = related_hint
                triage.extracted_payload = payload
                apply_triage_to_case(
                    session,
                    item=triage,
                    actor_user=owner,
                    target_case=created_target,
                    file_subfolder="05_财务与发票",
                    auto_archived=True,
                    created_case=did_create,
                    triage_reason=(
                        f"已根据案号 {inv_case_no} 自动新建案件「{created_target.case_title}」并将发票归档至「05_财务与发票」"
                        if did_create
                        else f"电子发票已自动匹配案件「{created_target.case_title}」并归档至「05_财务与发票」"
                    ),
                )
                return triage
            except CaseGlobalConflictError as exc:
                payload["triage_decision"] = "needs_confirm"
                payload["triage_reason"] = (
                    f"案号 {inv_case_no} 匹配到已归档案件「{exc.case.case_title}」，请人工确认是否重启归档"
                    if exc.conflict_kind == "archived_accessible" and exc.case is not None
                    else f"系统内已存在案号 {inv_case_no} 的相关记录，请人工核对归属"
                )
                triage.extracted_payload = payload
                return triage

        payload["triage_decision"] = "needs_confirm"
        payload["triage_reason"] = match_res.reason or "未匹配到唯一案件，请人工选择归属案件"
        triage.extracted_payload = payload
        return triage

    # 3. Judicial SMS / Court Docs: require exact case number match OR explicit case_number for auto-create
    parsed_case_no = normalize_case_number(payload.get("case_number"))
    if match_res.confidence == "ambiguous":
        should_block_ambiguous = True
        if parsed_case_no and match_res.candidate_case_ids:
            # If this SMS carries a brand-new explicit case_number and every ambiguous same-client
            # candidate already has its own distinct case_number, allow auto-creating the new case
            # (e.g. a repeat client's new 二审/执保/执行 proceeding) with related_case_hint.
            cand_cases = list(
                session.exec(
                    select(Case).where(col(Case.id).in_(match_res.candidate_case_ids))
                ).all()
            )
            if cand_cases and all(
                bool(normalize_case_number(c.case_number))
                and normalize_case_number(c.case_number) != parsed_case_no
                for c in cand_cases
            ):
                should_block_ambiguous = False
        if should_block_ambiguous:
            payload["triage_decision"] = "needs_confirm"
            payload["triage_reason"] = match_res.reason or "命中多个在办案件，请人工指定归属"
            triage.extracted_payload = payload
            return triage

    target_case: Optional[Case] = None
    auto_created_flag = False
    related_hint: Optional[dict[str, Any]] = None

    if match_res.case is not None and match_res.case.is_archived:
        payload["triage_decision"] = "needs_confirm"
        case_no_label = parsed_case_no or match_res.case.case_number or ""
        prefix = f"案号 {case_no_label} " if case_no_label else ""
        payload["triage_reason"] = (
            f"{prefix}匹配到已归档案件「{match_res.case.case_title}」，请确认是否重启归档"
        )
        triage.extracted_payload = payload
        return triage

    if (
        match_res.confidence == "exact_case_number"
        and match_res.case is not None
        and not match_res.case.is_archived
    ):
        target_case = match_res.case
    elif parsed_case_no:
        global_hits = find_global_cases_by_number(session, parsed_case_no)
        if global_hits:
            payload["triage_decision"] = "needs_confirm"
            if match_res.case is not None and match_res.case.is_archived:
                payload["triage_reason"] = (
                    f"案号 {parsed_case_no} 匹配到已归档案件「{match_res.case.case_title}」，请确认是否重启归档"
                )
            else:
                payload["triage_reason"] = (
                    f"系统内已存在案号 {parsed_case_no} 的相关案件，请人工核对归属（未自动重复建案）"
                )
            triage.extracted_payload = payload
            return triage

        # Probe category & rule coverage BEFORE creating case so non-covered items don't spawn empty cases
        try:
            probe_cat = CaseCategory(str(payload.get("case_category_guess") or "civil"))
        except ValueError:
            probe_cat = CaseCategory.CIVIL
        ev_type_probe = payload.get("event_type_guess")
        hearing_dt_probe = _parse_hearing_datetime(payload.get("hearing_time"))
        parsed_docs_probe = payload.get("parsed_docs") or []

        can_auto_cover = False
        blocked_policy: Optional[AutoTriagePolicy] = None
        blocked_reason: Optional[str] = None

        if ev_type_probe == "hearing_scheduled" and hearing_dt_probe is not None:
            blocked_policy = _policy_requires_confirm(policies, "hearing_notice")
            can_auto_cover = blocked_policy is None
        elif ev_type_probe == "document_served" and triage.downloaded_files and payload.get("doc_title_hint"):
            blocked_policy = _policy_requires_confirm(policies, "routine_doc")
            can_auto_cover = blocked_policy is None
        elif ev_type_probe in ("preservation_lifted", "mediation_served", "enforcement_terminated"):
            pk = "routine_doc" if triage.downloaded_files else "progress_notice"
            blocked_policy = _policy_requires_confirm(policies, pk)
            can_auto_cover = blocked_policy is None
        elif ev_type_probe in ("case_filed", "case_progress_notified"):
            blocked_policy = _policy_requires_confirm(policies, "progress_notice")
            can_auto_cover = blocked_policy is None
        elif ev_type_probe:
            inferred_probe_subtype = infer_procedure_subtype_from_case_number(
                probe_cat, parsed_case_no
            )
            probe_subtype, _ = resolve_default_subtype_and_stage(
                probe_cat, requested_subtype=inferred_probe_subtype
            )
            probe_case = Case(
                case_title="probe",
                case_category=probe_cat,
                procedure_subtype=probe_subtype,
                owner_id=owner.id,
                client_name="probe",
                folder_rel_path="probe",
                crime_type=ALLOWED_CRIME_TYPES[0] if probe_cat == CaseCategory.CRIMINAL else None,
            )
            probe_rules = [
                r
                for r in session.exec(
                    select(DeadlineRule)
                    .where(
                        DeadlineRule.case_category == probe_cat,
                        DeadlineRule.trigger_event_type == ev_type_probe,
                        DeadlineRule.is_enabled == True,  # noqa: E712
                    )
                    .order_by(DeadlineRule.id)
                ).all()
                if rule_matches_case(r, probe_case)
            ]
            if probe_rules:
                if (
                    ev_type_probe == "evidence_notice_served"
                    and not payload.get("authority_specified_days")
                    and any(
                        isinstance(d, dict) and (d.get("has_text") is False or d.get("is_scanned"))
                        for d in parsed_docs_probe
                    )
                ):
                    blocked_reason = "举证通知书为扫描件，未能自动提取法院指定举证天数，请人工核对"
                else:
                    pk = (
                        "judgment_ruling_doc"
                        if ev_type_probe in _JUDGMENT_RULING_EVENTS
                        else "procedural_deadline_doc"
                    )
                    blocked_policy = _policy_requires_confirm(policies, pk)
                    can_auto_cover = blocked_policy is None

        if not can_auto_cover:
            payload["triage_decision"] = "needs_confirm"
            if blocked_reason:
                payload["triage_reason"] = blocked_reason
            elif blocked_policy is not None:
                payload["triage_reason"] = (
                    f"识别到新案号 {parsed_case_no}，团队策略已将「{blocked_policy.label}」设为人工二次复核"
                )
            else:
                payload["triage_reason"] = (
                    f"识别到案号 {parsed_case_no}，但暂无对应自动处理规则，请人工确认建案"
                )
            triage.extracted_payload = payload
            return triage

        try:
            target_case, auto_created_flag, related_hint = auto_create_case_for_triage(
                session, owner=owner, payload=payload
            )
            if related_hint:
                payload["related_case_hint"] = related_hint
        except CaseGlobalConflictError as exc:
            payload["triage_decision"] = "needs_confirm"
            payload["triage_reason"] = (
                f"案号 {parsed_case_no} 匹配到已归档案件「{exc.case.case_title}」，请人工确认是否重启归档"
                if exc.conflict_kind == "archived_accessible" and exc.case is not None
                else f"系统内已存在案号 {parsed_case_no} 的相关记录，请人工核对归属"
            )
            triage.extracted_payload = payload
            return triage
    else:
        payload["triage_decision"] = "needs_confirm"
        payload["triage_reason"] = (
            "未识别到明确案号（如刑拘或口头通知），请人工确认或新建案件"
        )
        triage.extracted_payload = payload
        return triage

    assert target_case is not None
    ev_type = payload.get("event_type_guess")
    hearing_dt = _parse_hearing_datetime(payload.get("hearing_time"))
    parsed_docs = payload.get("parsed_docs") or []

    # 3a. Hearing notice with parsed date/time -> auto-archive + write ScheduleItem
    if ev_type == "hearing_scheduled" and hearing_dt is not None:
        hearing_policy = _policy_requires_confirm(policies, "hearing_notice")
        if hearing_policy is not None:
            payload["triage_decision"] = "needs_confirm"
            payload["triage_reason"] = (
                f"已匹配案号并识别开庭时间，团队策略已将「{hearing_policy.label}」设为人工二次复核"
            )
            triage.extracted_payload = payload
            return triage
        triage.extracted_payload = payload
        ev_date = _parse_event_date(payload.get("event_date")) if payload.get("event_date") else hearing_dt.date()
        doc_hint = payload.get("doc_title_hint") or "开庭通知"
        summons_reason = str(payload.get("summons_reason") or "").strip() or "开庭审理"
        apply_triage_to_case(
            session,
            item=triage,
            actor_user=owner,
            target_case=target_case,
            file_subfolder="01_司法与程序文书",
            event_type="hearing_scheduled",
            event_date=ev_date,
            event_notes=f"自动归档：{doc_hint}",
            hearing_category="hearing",
            hearing_title=summons_reason,
            hearing_start=hearing_dt,
            hearing_end=hearing_dt + timedelta(minutes=90),
            hearing_location=payload.get("hearing_location"),
            auto_archived=True,
            created_case=auto_created_flag,
            triage_reason=(
                f"已自动新建案件「{target_case.case_title}」、归档文书并写入开庭日程"
                if auto_created_flag
                else "已精确匹配案号并识别开庭时间，自动归档文书并写入开庭日程"
            ),
        )
        return triage

    # 3b. Routine non-deadline document (e.g. 上诉缴费单) -> auto-archive file + log event
    if ev_type == "document_served" and triage.downloaded_files and payload.get("doc_title_hint"):
        routine_policy = _policy_requires_confirm(policies, "routine_doc")
        if routine_policy is not None:
            payload["triage_decision"] = "needs_confirm"
            payload["triage_reason"] = (
                f"已取回常规文书并匹配案号，团队策略已将「{routine_policy.label}」设为人工二次复核"
            )
            triage.extracted_payload = payload
            return triage
        triage.extracted_payload = payload
        doc_hint = str(payload.get("doc_title_hint"))
        routine_hearing_kwargs: dict[str, Any] = {}
        if hearing_dt is not None:
            routine_hearing_kwargs = {
                "hearing_category": "hearing",
                "hearing_title": str(payload.get("summons_reason") or "").strip() or "开庭审理",
                "hearing_start": hearing_dt,
                "hearing_end": hearing_dt + timedelta(minutes=90),
                "hearing_location": payload.get("hearing_location"),
            }
        apply_triage_to_case(
            session,
            item=triage,
            actor_user=owner,
            target_case=target_case,
            file_subfolder="01_司法与程序文书",
            event_type="document_served",
            event_date=_parse_event_date(payload.get("event_date")),
            event_notes=f"自动归档：{doc_hint}",
            auto_archived=True,
            created_case=auto_created_flag,
            triage_reason=(
                f"已自动新建案件「{target_case.case_title}」并归档「{doc_hint}」至「01_司法与程序文书」"
                if auto_created_flag
                else f"常规程序文书「{doc_hint}」已自动归档至「01_司法与程序文书」"
            ),
            **routine_hearing_kwargs,
        )
        return triage

    # 3b-1b. Preservation lifted notice/ruling -> auto-archive & conservatively link related 执保 case
    if ev_type == "preservation_lifted":
        pk = "routine_doc" if triage.downloaded_files else "progress_notice"
        lift_policy = _policy_requires_confirm(policies, pk)
        if lift_policy is not None:
            payload["triage_decision"] = "needs_confirm"
            payload["triage_reason"] = (
                f"已识别解除保全信息，团队策略已将「{lift_policy.label}」设为人工二次复核"
            )
            triage.extracted_payload = payload
            return triage
        triage.extracted_payload = payload
        doc_hint = str(payload.get("doc_title_hint") or "解除保全裁定书")
        apply_triage_to_case(
            session,
            item=triage,
            actor_user=owner,
            target_case=target_case,
            file_subfolder="01_司法与程序文书",
            event_type="preservation_lifted",
            event_date=_parse_event_date(payload.get("event_date")),
            event_notes=f"自动归档：{doc_hint}",
            auto_archived=True,
            created_case=auto_created_flag,
            triage_reason=(
                f"已自动新建案件「{target_case.case_title}」并归档解除保全文书「{doc_hint}」"
                if auto_created_flag
                else f"已归档解除保全文书「{doc_hint}」并记录解除保全节点"
            ),
        )
        return triage

    # 3b-1c. Mediation agreement / enforcement termination ruling -> auto-archive & advance to closing stage
    if ev_type in ("mediation_served", "enforcement_terminated"):
        pk = "routine_doc" if triage.downloaded_files else "progress_notice"
        close_policy = _policy_requires_confirm(policies, pk)
        if close_policy is not None:
            payload["triage_decision"] = "needs_confirm"
            payload["triage_reason"] = (
                f"已识别结案类程序文书，团队策略已将「{close_policy.label}」设为人工二次复核"
            )
            triage.extracted_payload = payload
            return triage
        triage.extracted_payload = payload
        default_doc_label = "民事调解书" if ev_type == "mediation_served" else "终结执行裁定书"
        doc_hint = str(payload.get("doc_title_hint") or default_doc_label)
        apply_triage_to_case(
            session,
            item=triage,
            actor_user=owner,
            target_case=target_case,
            file_subfolder="01_司法与程序文书",
            event_type=ev_type,
            event_date=_parse_event_date(payload.get("event_date")),
            event_notes=f"自动归档：{doc_hint}",
            auto_archived=True,
            created_case=auto_created_flag,
            triage_reason=(
                f"已自动新建案件「{target_case.case_title}」、归档「{doc_hint}」并推进结案阶段"
                if auto_created_flag
                else f"已归档「{doc_hint}」并自动推进至结案阶段（无上诉期）"
            ),
        )
        return triage

    # 3b-2. Plain-text judicial progress notices (立案受理 / 承办法官告知 / 程序进度通知 across all categories)
    if ev_type in ("case_filed", "case_progress_notified"):
        progress_policy = _policy_requires_confirm(policies, "progress_notice")
        if progress_policy is not None:
            payload["triage_decision"] = "needs_confirm"
            payload["triage_reason"] = (
                f"已识别明确案号与程序进展，团队策略已将「{progress_policy.label}」设为人工二次复核"
            )
            triage.extracted_payload = payload
            return triage
        triage.extracted_payload = payload
        judge_note = str(payload.get("judge_name") or "").strip()
        progress_label = (
            "立案受理告知"
            if ev_type == "case_filed"
            else (f"承办法官确定（{judge_note}）" if judge_note else "程序进度告知")
        )
        apply_triage_to_case(
            session,
            item=triage,
            actor_user=owner,
            target_case=target_case,
            file_subfolder="01_司法与程序文书",
            event_type=ev_type,
            event_date=_parse_event_date(payload.get("event_date")),
            event_notes=f"自动记录：{progress_label}",
            auto_archived=True,
            created_case=auto_created_flag,
            triage_reason=(
                f"已自动新建案件「{target_case.case_title}」并记录「{progress_label}」"
                if auto_created_flag
                else f"已匹配案号并自动记录「{progress_label}」"
            ),
        )
        return triage

    # 3c. Statutory deadline event covered by enabled DeadlineRule(s) for this case
    if ev_type:
        candidate_rules = list(
            session.exec(
                select(DeadlineRule)
                .where(
                    DeadlineRule.case_category == target_case.case_category,
                    DeadlineRule.trigger_event_type == ev_type,
                    DeadlineRule.is_enabled == True,  # noqa: E712
                )
                .order_by(DeadlineRule.id)
            ).all()
        )
        matching_rules = [r for r in candidate_rules if rule_matches_case(r, target_case)]
        if matching_rules:
            if (
                ev_type == "evidence_notice_served"
                and not payload.get("authority_specified_days")
                and any(
                    isinstance(d, dict) and (d.get("has_text") is False or d.get("is_scanned"))
                    for d in parsed_docs
                )
            ):
                payload["triage_decision"] = "needs_confirm"
                payload["triage_reason"] = "举证通知书为扫描件，未能自动提取法院指定举证天数，请人工核对"
                triage.extracted_payload = payload
                return triage

            policy_key = (
                "judgment_ruling_doc"
                if ev_type in _JUDGMENT_RULING_EVENTS
                else "procedural_deadline_doc"
            )
            doc_policy = _policy_requires_confirm(policies, policy_key)
            if doc_policy is not None:
                payload["triage_decision"] = "needs_confirm"
                payload["triage_reason"] = (
                    f"已匹配案号并命中 {len(matching_rules)} 条期限规则，团队策略已将「{doc_policy.label}」设为人工二次复核"
                )
                triage.extracted_payload = payload
                return triage

            triage.extracted_payload = payload
            doc_hint = payload.get("doc_title_hint") or ev_type
            bundled_hearing_kwargs: dict[str, Any] = {}
            if hearing_dt is not None:
                bundled_hearing_kwargs = {
                    "hearing_category": "hearing",
                    "hearing_title": str(payload.get("summons_reason") or "").strip() or "开庭审理",
                    "hearing_start": hearing_dt,
                    "hearing_end": hearing_dt + timedelta(minutes=90),
                    "hearing_location": payload.get("hearing_location"),
                }
            hearing_suffix = "并同步写入开庭日程" if hearing_dt is not None else ""
            apply_triage_to_case(
                session,
                item=triage,
                actor_user=owner,
                target_case=target_case,
                file_subfolder="01_司法与程序文书",
                event_type=ev_type,
                event_date=_parse_event_date(payload.get("event_date")),
                authority_specified_days=payload.get("authority_specified_days"),
                event_notes=f"自动归档：{doc_hint}",
                auto_archived=True,
                created_case=auto_created_flag,
                triage_reason=(
                    f"已自动新建案件「{target_case.case_title}」，归档文书、生成 {len(matching_rules)} 条法定期限{hearing_suffix}"
                    if auto_created_flag
                    else f"命中 {len(matching_rules)} 条法定期限规则，已自动归档、推进阶段、生成期限{hearing_suffix}"
                ),
                **bundled_hearing_kwargs,
            )
            return triage

    # 3d. Fallback: no covering rule -> alert human confirmation
    payload["triage_decision"] = "needs_confirm"
    if not ev_type:
        payload["triage_reason"] = "未能识别具体程序事件或文书类型（无覆盖规则），请人工确认"
    else:
        payload["triage_reason"] = (
            f"案件类别「{target_case.case_category.value}」下暂无事件「{ev_type}」的自动处理规则，请人工确认"
        )
    triage.extracted_payload = payload
    return triage


def _try_merge_split_court_sms(
    session: Session,
    user: User,
    normalized: NormalizedSmsPayload,
    parsed: dict[str, Any],
) -> Optional[tuple[SmsInbound, InboxTriageItem, bool]]:
    """Merge two halves of a split court SMS (body + bare URL) arriving within 60s."""
    assert user.id is not None
    new_is_bare_link = is_sms_bare_link_part(normalized.content, parsed)
    new_is_awaiting_link = is_sms_awaiting_link_part(normalized.content, parsed)
    if not new_is_bare_link and not new_is_awaiting_link:
        return None

    cutoff = datetime.now(timezone.utc) - timedelta(seconds=SPLIT_SMS_MERGE_WINDOW_SECONDS)
    recent_triages = list(
        session.exec(
            select(InboxTriageItem)
            .where(
                InboxTriageItem.owner_user_id == user.id,
                InboxTriageItem.created_at >= cutoff,
            )
            .order_by(col(InboxTriageItem.id).desc())
            .limit(5)
            .with_for_update()
        ).all()
    )

    for cand_triage in recent_triages:
        if cand_triage.sms_id is None or cand_triage.status == TriageStatus.IGNORED:
            continue
        cand_payload = dict(cand_triage.extracted_payload or {})
        if int(cand_payload.get("merged_sms_parts") or 1) >= 2:
            continue
        cand_sms = session.get(SmsInbound, cand_triage.sms_id)
        if cand_sms is None:
            continue

        # Case 1 (Normal order): Body Part A arrived first -> Bare Link Part B arrives now
        if (
            new_is_bare_link
            and not cand_payload.get("court_links")
            and not cand_triage.downloaded_files
            and cand_triage.status in (TriageStatus.PENDING, TriageStatus.MANUAL_FETCH_REQUIRED)
            and (
                bool(cand_payload.get("awaiting_link_part"))
                or is_sms_awaiting_link_part(cand_sms.content, cand_payload)
            )
        ):
            merged_content = f"{cand_sms.content.rstrip()}\n{normalized.content.strip()}"
            merged_parsed = parse_sms_regex(
                merged_content,
                received_at=cand_sms.received_at,
                sender_number=cand_sms.sender_number or normalized.sender_number,
            )
            match_res = match_case_with_confidence(
                session, user, merged_parsed, extra_text=merged_content
            )
            merged_parsed = _apply_match_metadata(merged_parsed, match_res)
            merged_parsed["merged_sms_parts"] = 2
            merged_parsed["merge_version"] = int(cand_payload.get("merge_version") or 0) + 1
            merged_parsed["awaiting_link_part"] = False
            merged_parsed["bare_link_part"] = False

            cand_sms.content = merged_content
            cand_sms.sms_category = merged_parsed["sms_category"]
            cand_triage.item_type = merged_parsed["item_type"]
            if match_res.case is not None:
                cand_triage.matched_case_id = match_res.case.id
            cand_triage.status = TriageStatus.PENDING
            cand_triage.error_or_manual_reason = None
            cand_triage.extracted_payload = merged_parsed
            session.add(cand_sms)
            session.add(cand_triage)
            session.commit()
            session.refresh(cand_sms)
            session.refresh(cand_triage)
            return cand_sms, cand_triage, False

        # Case 2 (Out of order): Bare Link Part B arrived first -> Body Part A arrives now
        if new_is_awaiting_link and (
            bool(cand_payload.get("bare_link_part"))
            or is_sms_bare_link_part(cand_sms.content, cand_payload)
        ):
            merged_content = f"{normalized.content.strip()}\n{cand_sms.content.lstrip()}"
            merged_parsed = parse_sms_regex(
                merged_content,
                received_at=cand_sms.received_at,
                sender_number=normalized.sender_number or cand_sms.sender_number,
            )
            updated_payload = dict(cand_payload)
            for k, v in merged_parsed.items():
                if v is not None and v != "" and (not updated_payload.get(k) or k in ("court_links", "sms_category", "item_type")):
                    updated_payload[k] = v
            if normalized.sender_number and normalized.sender_number != "unknown" and cand_sms.sender_number == "unknown":
                cand_sms.sender_number = normalized.sender_number

            match_res = match_case_with_confidence(
                session, user, updated_payload, extra_text=merged_content
            )
            updated_payload = _apply_match_metadata(updated_payload, match_res)
            updated_payload["merged_sms_parts"] = 2
            updated_payload["merge_version"] = int(cand_payload.get("merge_version") or 0) + 1
            updated_payload["awaiting_link_part"] = False
            updated_payload["bare_link_part"] = False

            cand_sms.content = merged_content
            cand_sms.sms_category = str(updated_payload.get("sms_category") or cand_sms.sms_category)
            if cand_triage.matched_case_id is None and match_res.case is not None:
                cand_triage.matched_case_id = match_res.case.id
            already_finalized = cand_triage.status == TriageStatus.CONFIRMED
            if not already_finalized:
                cand_triage.status = TriageStatus.PENDING
                cand_triage.error_or_manual_reason = None
            cand_triage.extracted_payload = updated_payload
            session.add(cand_sms)
            session.add(cand_triage)
            session.commit()
            session.refresh(cand_sms)
            session.refresh(cand_triage)
            return cand_sms, cand_triage, already_finalized

    return None


def ingest_sms_and_create_triage(
    session: Session,
    user: User,
    normalized: NormalizedSmsPayload,
    *,
    dedup_override: Optional[str] = None,
    pre_parsed: Optional[dict[str, Any]] = None,
    allow_split_merge: bool = True,
) -> tuple[SmsInbound, InboxTriageItem, bool]:
    """Persist ``SmsInbound`` and create an ``InboxTriageItem`` (idempotent on ``dedup_key``)."""
    assert user.id is not None
    eff_dedup_key = dedup_override or normalized.dedup_key

    existing_sms = session.exec(
        select(SmsInbound).where(SmsInbound.dedup_key == eff_dedup_key)
    ).first()
    if existing_sms is not None:
        existing_triage = session.exec(
            select(InboxTriageItem)
            .where(InboxTriageItem.sms_id == existing_sms.id)
            .order_by(col(InboxTriageItem.id).desc())
        ).first()
        if existing_triage is None:
            existing_triage = InboxTriageItem(
                sms_id=existing_sms.id,
                owner_user_id=user.id,
                item_type="invoice_archive" if existing_sms.sms_category == "invoice" else "judicial_stage_and_doc",
                status=TriageStatus.PENDING,
                extracted_payload={},
            )
            session.add(existing_triage)
            session.commit()
            session.refresh(existing_triage)
        return existing_sms, existing_triage, True

    parsed = (
        dict(pre_parsed)
        if pre_parsed is not None
        else parse_sms_regex(
            normalized.content,
            received_at=normalized.received_at,
            sender_number=normalized.sender_number,
        )
    )

    if allow_split_merge and dedup_override is None:
        merged = _try_merge_split_court_sms(session, user, normalized, parsed)
        if merged is not None:
            return merged

    if is_sms_awaiting_link_part(normalized.content, parsed):
        parsed["awaiting_link_part"] = True
        parsed["merge_version"] = 0
    elif is_sms_bare_link_part(normalized.content, parsed):
        parsed["bare_link_part"] = True
        parsed["merge_version"] = 0

    match_res = match_case_with_confidence(
        session, user, parsed, extra_text=normalized.content
    )
    parsed = _apply_match_metadata(parsed, match_res)

    sms_row = SmsInbound(
        receiver_user_id=user.id,
        client_platform=normalized.client_platform,
        sender_number=normalized.sender_number,
        content=normalized.content,
        content_hash=normalized.content_hash,
        dedup_key=eff_dedup_key,
        sms_category=parsed["sms_category"],
        received_at=normalized.received_at,
    )
    try:
        session.add(sms_row)
        session.flush()

        triage = InboxTriageItem(
            sms_id=sms_row.id,
            owner_user_id=user.id,
            matched_case_id=match_res.case.id if match_res.case else None,
            item_type=parsed["item_type"],
            status=TriageStatus.PENDING,
            extracted_payload=parsed,
            downloaded_files=[],
        )
        session.add(triage)
        session.commit()
    except IntegrityError:
        session.rollback()
        existing_sms = session.exec(
            select(SmsInbound).where(SmsInbound.dedup_key == eff_dedup_key)
        ).first()
        if existing_sms is None:
            raise
        existing_triage = session.exec(
            select(InboxTriageItem)
            .where(InboxTriageItem.sms_id == existing_sms.id)
            .order_by(col(InboxTriageItem.id).desc())
        ).first()
        if existing_triage is None:
            existing_triage = InboxTriageItem(
                sms_id=existing_sms.id,
                owner_user_id=user.id,
                item_type="invoice_archive" if existing_sms.sms_category == "invoice" else "judicial_stage_and_doc",
                status=TriageStatus.PENDING,
                extracted_payload={},
            )
            session.add(existing_triage)
            session.commit()
            session.refresh(existing_triage)
        return existing_sms, existing_triage, True

    session.refresh(sms_row)
    session.refresh(triage)
    return sms_row, triage, False


_GENERIC_DOC_TITLE_PLACEHOLDERS = frozenset(
    {"送达文书", "司法文书", "湖北送达文书", "电子送达直链", "仲裁电子送达链接"}
)
_DOC_EVENT_PRIORITY: dict[str, int] = {
    "judgment_served": 100,
    "labor_final_award_served": 96,
    "arbitration_award_served": 95,
    "reconsideration_decision_served": 95,
    "enforcement_objection_served": 92,
    "ruling_served": 90,
    "evidence_notice_served": 80,
    "pleading_served": 75,
    "enforcement_notice_served": 75,
    "detention_notified": 75,
    "case_transferred_arrest": 75,
    "arrest_executed": 75,
    "prosecution_review_started": 75,
    "pre_litigation_preservation_done": 75,
    "preservation_bank_done": 75,
    "preservation_movable_done": 75,
    "preservation_real_estate_done": 75,
    "bail_granted": 70,
    "residential_surveillance_granted": 70,
    "judgment_effective": 70,
    "mediation_served": 65,
    "enforcement_terminated": 65,
    "preservation_lifted": 60,
    "hearing_scheduled": 50,
    "case_filed": 25,
    "case_progress_notified": 20,
    "document_served": 10,
}


def merge_court_pdf_metadata(
    payload: dict[str, Any],
    parsed_docs: list[dict[str, Any]],
    court_name: Optional[str] = None,
    sent_at: Optional[str] = None,
    *,
    lawyer_names: Optional[set[str]] = None,
) -> dict[str, Any]:
    updated = dict(payload)
    updated["parsed_docs"] = parsed_docs
    if court_name and not updated.get("agency"):
        updated["agency"] = court_name
    if sent_at:
        updated["platform_sent_at"] = sent_at

    best_pdf_event: Optional[str] = None
    best_pdf_priority = -1
    best_pdf_doc_title: Optional[str] = None

    for doc in parsed_docs:
        if not updated.get("agency") and doc.get("court_name"):
            updated["agency"] = doc["court_name"]
        if not updated.get("case_number") and doc.get("case_no"):
            updated["case_number"] = doc["case_no"]
        if doc.get("case_no"):
            inferred_cat = parse_sms_regex(str(doc["case_no"])).get("case_category_guess")
            if inferred_cat and not updated.get("case_category_guess"):
                updated["case_category_guess"] = inferred_cat
        elif not updated.get("case_category_guess") and updated.get("case_number"):
            inferred_cat = parse_sms_regex(str(updated["case_number"])).get("case_category_guess")
            if inferred_cat:
                updated["case_category_guess"] = inferred_cat
        if not updated.get("hearing_time") and doc.get("hearing_time"):
            updated["hearing_time"] = doc["hearing_time"]
        if not updated.get("hearing_location") and doc.get("hearing_location"):
            updated["hearing_location"] = doc["hearing_location"]
        if not updated.get("summons_reason") and doc.get("summons_reason"):
            updated["summons_reason"] = doc["summons_reason"]
        if not updated.get("cause_of_action") and doc.get("cause_of_action"):
            updated["cause_of_action"] = doc["cause_of_action"]
        if not updated.get("charge_name") and doc.get("charge_name"):
            updated["charge_name"] = doc["charge_name"]
        if not updated.get("judge_name") and doc.get("judge_name"):
            updated["judge_name"] = doc["judge_name"]
        if not updated.get("clerk_name") and doc.get("clerk_name"):
            updated["clerk_name"] = doc["clerk_name"]
        if not updated.get("judge_phone") and doc.get("judge_phone"):
            updated["judge_phone"] = doc["judge_phone"]
        if doc.get("authority_specified_days") and not updated.get("authority_specified_days"):
            updated["authority_specified_days"] = doc["authority_specified_days"]

        doc_ev = doc.get("doc_event_type")
        doc_type = str(doc.get("document_type") or "").strip()
        if isinstance(doc_ev, str) and doc_ev:
            prio = _DOC_EVENT_PRIORITY.get(doc_ev, 40)
            if prio > best_pdf_priority:
                best_pdf_priority = prio
                best_pdf_event = doc_ev
                if doc_type and doc_type not in _GENERIC_DOC_TITLE_PLACEHOLDERS:
                    best_pdf_doc_title = doc_type
        if not best_pdf_doc_title and doc_type and doc_type not in _GENERIC_DOC_TITLE_PLACEHOLDERS:
            best_pdf_doc_title = doc_type

    if best_pdf_event is not None:
        cur_ev = updated.get("event_type_guess")
        cur_prio = _DOC_EVENT_PRIORITY.get(str(cur_ev or ""), 0)
        # Authoritative PDF event upgrades generic SMS guesses, and corrects coarse SMS guesses
        # (e.g. non-appealable ruling -> document_served, small-claims final judgment -> judgment_effective,
        #  labor final award -> labor_final_award_served).
        if (
            cur_ev in (None, "document_served", "ruling_served")
            or (cur_ev == "judgment_served" and best_pdf_event == "judgment_effective")
            or (cur_ev == "arbitration_award_served" and best_pdf_event == "labor_final_award_served")
            or best_pdf_priority > cur_prio
        ):
            updated["event_type_guess"] = best_pdf_event

    cur_title = str(updated.get("doc_title_hint") or "").strip()
    if best_pdf_doc_title and (not cur_title or cur_title in _GENERIC_DOC_TITLE_PLACEHOLDERS):
        updated["doc_title_hint"] = best_pdf_doc_title

    if not updated.get("suggested_stage") and updated.get("case_category_guess") and updated.get("event_type_guess"):
        updated["suggested_stage"] = suggest_stage_for_event(
            str(updated["case_category_guess"]),
            str(updated["event_type_guess"]),
        )

    if not updated.get("client_hint") and not updated.get("client_name_guess"):
        norm_lawyers = {
            re.sub(r"\s+", "", n).strip()
            for n in (lawyer_names or set())
            if n and len(re.sub(r"\s+", "", n).strip()) >= 2
        }
        recipient_name = str(updated.get("sms_recipient_name") or "").strip()
        norm_recipient = re.sub(r"\s+", "", recipient_name)
        recipient_is_listed_agent = False
        recipient_is_listed_party = False
        if norm_recipient:
            for doc in parsed_docs:
                for party in doc.get("party_agents") or []:
                    party_norm = re.sub(r"\s+", "", str(party.get("name") or ""))
                    if party_norm and party_norm == norm_recipient:
                        recipient_is_listed_party = True
                    agents_norm = {
                        re.sub(r"\s+", "", str(a)) for a in (party.get("agents") or [])
                    }
                    if norm_recipient in agents_norm:
                        recipient_is_listed_agent = True
                summoned_norm = re.sub(r"\s+", "", str(doc.get("summoned_party") or ""))
                if summoned_norm and summoned_norm == norm_recipient:
                    recipient_is_listed_party = True

        effective_lawyers = set(norm_lawyers)
        if recipient_is_listed_agent and norm_recipient:
            effective_lawyers.add(norm_recipient)

        inferred_client = infer_client_name_from_parsed_docs(
            parsed_docs, lawyer_names=effective_lawyers
        )
        # If SMS addressee is explicitly a listed party in the PDF (and not a lawyer/agent)
        # and no lawyer-agent anchor matched another party, prefer the actual addressee party.
        if (
            recipient_name
            and recipient_is_listed_party
            and not recipient_is_listed_agent
            and not updated.get("sms_recipient_is_agent")
            and norm_recipient not in effective_lawyers
        ):
            has_lawyer_anchor = False
            if effective_lawyers:
                for doc in parsed_docs:
                    for party in doc.get("party_agents") or []:
                        agents = {re.sub(r"\s+", "", str(a)) for a in (party.get("agents") or [])}
                        if agents & effective_lawyers:
                            has_lawyer_anchor = True
                            break
                    if has_lawyer_anchor:
                        break
            if not has_lawyer_anchor:
                inferred_client = recipient_name
        if inferred_client:
            updated["client_name_guess"] = inferred_client

    resolved_client = str(
        updated.get("client_hint") or updated.get("client_name_guess") or ""
    ).strip()
    if resolved_client and not updated.get("opponent_name"):
        inferred_opponent = infer_opponent_name_from_parsed_docs(
            parsed_docs,
            client_name=resolved_client,
            lawyer_names=lawyer_names,
        )
        if inferred_opponent:
            updated["opponent_name"] = inferred_opponent
    return updated


_merge_court_pdf_metadata = merge_court_pdf_metadata


@dataclass
class _EnrichInputSnapshot:
    triage_id: int
    owner_id: int
    item_type: str
    payload: dict[str, Any]
    sms_content: str
    sms_received_at: Optional[datetime]
    owner_phone_last4: Optional[str]
    owner_id_card_last4: Optional[str]
    owner_fetch_mode: Optional[str]
    proactive_context: ProactiveEnrichContext = field(default_factory=ProactiveEnrichContext)


@dataclass
class _EnrichFetchArtifacts:
    llm_fields: dict[str, Any] = field(default_factory=dict)
    sms_content: str = ""
    invoice_result: Any = None
    court_result: Any = None
    phone_tail: Optional[str] = None
    ai_enrichment: Optional[dict[str, Any]] = None


def _load_enrich_snapshot(
    session: Session,
    triage_id: int,
    *,
    expected_merge_version: Optional[int] = None,
) -> Optional[_EnrichInputSnapshot]:
    triage = session.get(InboxTriageItem, triage_id)
    if triage is None or triage.status in (TriageStatus.CONFIRMED, TriageStatus.IGNORED):
        return None
    payload = dict(triage.extracted_payload or {})
    if expected_merge_version is not None:
        current_ver = int(payload.get("merge_version") or 0)
        if current_ver != expected_merge_version:
            return None
    owner = session.get(User, triage.owner_user_id)
    if owner is None or owner.id is None:
        return None
    sms_row = session.get(SmsInbound, triage.sms_id) if triage.sms_id else None
    try:
        proactive_ctx = load_proactive_context(session, owner)
    except Exception:  # noqa: BLE001
        logger.warning("Failed to load proactive enrichment context for triage %s", triage_id)
        proactive_ctx = ProactiveEnrichContext(enabled=False)
    return _EnrichInputSnapshot(
        triage_id=triage_id,
        owner_id=owner.id,
        item_type=triage.item_type,
        payload=payload,
        sms_content=sms_row.content if sms_row else "",
        sms_received_at=sms_row.received_at if sms_row else None,
        owner_phone_last4=owner.phone_last4,
        owner_id_card_last4=owner.id_card_last4,
        owner_fetch_mode=owner.court_auto_fetch_mode,
        proactive_context=proactive_ctx,
    )


async def _run_enrich_io(
    snapshot: _EnrichInputSnapshot,
    *,
    phone_last4_override: Optional[str] = None,
    id_card_last4_override: Optional[str] = None,
    confirm_sign: bool = False,
    run_fetch: bool = True,
) -> _EnrichFetchArtifacts:
    """Execute slow LLM/HTTP/Playwright I/O completely outside any DB transaction."""
    payload = dict(snapshot.payload)
    llm_fields: dict[str, Any] = {}
    sms_content = snapshot.sms_content

    # Optional LLM fallback when regex missed key factual fields; reuse sync-parsed payload
    if sms_content and not payload.get("llm_assisted"):
        reparsed = await parse_sms_with_optional_llm(
            sms_content,
            received_at=snapshot.sms_received_at,
            pre_parsed=payload,
        )
        for k, v in reparsed.items():
            if v is not None and v != "" and not payload.get(k):
                payload[k] = v
                llm_fields[k] = v
        if reparsed.get("llm_assisted"):
            payload["llm_assisted"] = True
            llm_fields["llm_assisted"] = True

    invoice_result: Any = None
    court_result: Any = None
    phone_tail: Optional[str] = None

    if snapshot.item_type == "invoice_archive" and run_fetch and payload.get("invoice_links"):
        invoice_result = await fetch_and_stage_invoice(payload)
    elif run_fetch and payload.get("court_links"):
        phone_tail = (phone_last4_override or snapshot.owner_phone_last4 or "").strip() or None
        id_tail = (id_card_last4_override or snapshot.owner_id_card_last4 or "").strip() or None
        batch_key = f"triage_{snapshot.triage_id}"
        eff_fetch_mode = snapshot.owner_fetch_mode or get_settings().court_auto_fetch_mode
        court_result = await fetch_court_documents(
            payload,
            batch_key=batch_key,
            phone_last4=phone_tail,
            id_card_last4=id_tail,
            confirm_sign=confirm_sign,
            auto_fetch_mode=eff_fetch_mode,
            sms_text=sms_content,
        )

    # Optional single-shot proactive AI enrichment (strictly gated & fail-safe, outside DB tx)
    ai_enrichment: Optional[dict[str, Any]] = None
    if snapshot.proactive_context.enabled:
        try:
            parsed_docs: list[dict[str, Any]] = []
            effective_payload = dict(payload)
            if court_result is not None and getattr(court_result, "status", None) == "fetched":
                raw_docs = getattr(court_result, "parsed_docs", None)
                if isinstance(raw_docs, list):
                    parsed_docs = [d for d in raw_docs if isinstance(d, dict)]
                    effective_payload = _merge_court_pdf_metadata(
                        effective_payload,
                        parsed_docs,
                        getattr(court_result, "court_name", None),
                        getattr(court_result, "sent_at", None),
                        lawyer_names=set(snapshot.proactive_context.team_lawyer_names),
                    )
            inv_meta: Optional[dict[str, Any]] = None
            if invoice_result is not None and getattr(invoice_result, "status", None) == "fetched":
                raw_inv_meta = getattr(invoice_result, "invoice_meta", None)
                if isinstance(raw_inv_meta, dict):
                    inv_meta = raw_inv_meta
            ai_enrichment = await run_proactive_enrichment(
                context=snapshot.proactive_context,
                item_type=snapshot.item_type,
                sms_content=sms_content,
                payload=effective_payload,
                parsed_docs=parsed_docs,
                invoice_meta=inv_meta,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Proactive enrichment failed cleanly for triage %s: %s",
                snapshot.triage_id,
                exc,
            )
            ai_enrichment = None

    return _EnrichFetchArtifacts(
        llm_fields=llm_fields,
        sms_content=sms_content,
        invoice_result=invoice_result,
        court_result=court_result,
        phone_tail=phone_tail,
        ai_enrichment=ai_enrichment,
    )


def _commit_enrich_result(
    session: Session,
    triage_id: int,
    artifacts: _EnrichFetchArtifacts,
) -> Optional[InboxTriageItem]:
    """Re-read and lock ``InboxTriageItem`` via ``FOR UPDATE``, aborting if finalized concurrently."""
    triage = session.exec(
        select(InboxTriageItem)
        .where(InboxTriageItem.id == triage_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    if triage is None or triage.status in (TriageStatus.CONFIRMED, TriageStatus.IGNORED):
        return None
    owner = session.get(User, triage.owner_user_id)
    if owner is None:
        return None

    payload = dict(triage.extracted_payload or {})
    for k, v in artifacts.llm_fields.items():
        if v is not None and v != "" and not payload.get(k):
            payload[k] = v

    extra_match_parts: list[str] = [artifacts.sms_content]

    inv_res = artifacts.invoice_result
    if inv_res is not None:
        if inv_res.status == "fetched" and inv_res.rel_file_path:
            files = list(triage.downloaded_files or [])
            if inv_res.rel_file_path not in files:
                files.append(inv_res.rel_file_path)
            triage.downloaded_files = files
            prev_inv = payload.get("invoice_meta") if isinstance(payload.get("invoice_meta"), dict) else {}
            merged_inv = dict(inv_res.invoice_meta or {})
            for mk, mv in prev_inv.items():
                if mk not in ("file_format", "raw_extracted", "source") and not merged_inv.get(mk) and mv:
                    merged_inv[mk] = mv
            payload["invoice_meta"] = merged_inv

            if not payload.get("case_number") and merged_inv.get("remark"):
                found_inv_cn = extract_case_number_from_text(str(merged_inv["remark"]))
                if found_inv_cn:
                    payload["case_number"] = found_inv_cn
                    if not payload.get("case_category_guess"):
                        inferred_cat = parse_sms_regex(found_inv_cn).get("case_category_guess")
                        if inferred_cat:
                            payload["case_category_guess"] = inferred_cat

            existing_doc = session.exec(
                select(Document).where(Document.rel_file_path == inv_res.rel_file_path)
            ).first()
            if existing_doc is None:
                doc = Document(
                    case_id=None,
                    folder_category="_待认领发票",
                    file_name=inv_res.file_name or "电子发票.pdf",
                    rel_file_path=inv_res.rel_file_path,
                    doc_subtype="电子发票",
                    invoice_meta=merged_inv,
                    uploaded_by=owner.id,  # type: ignore[arg-type]
                )
                session.add(doc)
            else:
                existing_doc.invoice_meta = merged_inv
                session.add(existing_doc)

            for v in (
                merged_inv.get("remark"),
                merged_inv.get("buyer_name"),
            ):
                if v:
                    extra_match_parts.append(str(v))
            triage.status = TriageStatus.PENDING
            triage.error_or_manual_reason = None
        elif inv_res.status == "manual_required":
            triage.status = TriageStatus.MANUAL_FETCH_REQUIRED
            triage.error_or_manual_reason = inv_res.manual_reason

    court_res = artifacts.court_result
    if court_res is not None:
        payload["fetch_tier"] = court_res.tier_used
        payload["requires_phone_last4"] = court_res.requires_phone_last4
        if artifacts.phone_tail:
            payload["phone_last4_used"] = artifacts.phone_tail

        if court_res.status == "fetched":
            existing_files = list(triage.downloaded_files or [])
            for rel in court_res.downloaded_files:
                if rel not in existing_files:
                    existing_files.append(rel)
            triage.downloaded_files = existing_files
            team_lawyer_names = {
                str(n).strip()
                for n in session.exec(select(User.full_name).where(User.is_active == True)).all()  # noqa: E712
                if n
            }
            payload = _merge_court_pdf_metadata(
                payload,
                court_res.parsed_docs,
                court_res.court_name,
                court_res.sent_at,
                lawyer_names=team_lawyer_names,
            )
            triage.status = TriageStatus.PENDING
            triage.error_or_manual_reason = None
        elif court_res.status == "manual_required":
            triage.status = TriageStatus.MANUAL_FETCH_REQUIRED
            triage.error_or_manual_reason = court_res.manual_reason

    match_res = match_case_with_confidence(
        session, owner, payload, extra_text=" ".join(p for p in extra_match_parts if p)
    )
    if match_res.case is not None:
        triage.matched_case_id = match_res.case.id

    if artifacts.ai_enrichment is not None:
        payload["ai_enrichment"] = artifacts.ai_enrichment

    triage.extracted_payload = payload
    evaluate_and_apply_auto_triage(
        session,
        owner=owner,
        triage=triage,
        match_res=match_res,
    )
    session.add(triage)
    session.commit()
    session.refresh(triage)
    return triage


def _dispatch_post_enrich_alert(session: Session, triage: InboxTriageItem) -> None:
    try:
        if triage.status == TriageStatus.MANUAL_FETCH_REQUIRED:
            from app.services.reminder_scheduler import push_manual_fetch_alert

            push_manual_fetch_alert(session, triage)
        elif triage.status == TriageStatus.PENDING:
            from app.services.reminder_scheduler import push_pending_confirm_alert

            push_pending_confirm_alert(session, triage)
        elif (
            triage.status == TriageStatus.CONFIRMED
            and (triage.extracted_payload or {}).get("triage_decision") == "auto_archived"
        ):
            from app.services.reminder_scheduler import push_auto_archived_alert

            push_auto_archived_alert(session, triage)
    except Exception:  # noqa: BLE001
        logger.exception("Post-enrich alert dispatch failed for triage %s", triage.id)


async def _enrich_with_session(
    session: Session,
    triage_id: int,
    *,
    phone_last4_override: Optional[str] = None,
    id_card_last4_override: Optional[str] = None,
    confirm_sign: bool = False,
    run_fetch: bool = True,
) -> None:
    snapshot = _load_enrich_snapshot(session, triage_id)
    if snapshot is None:
        return
    # Release read-only DB transaction/connection before slow async network/OCR work
    if not session.new and not session.dirty and not session.deleted:
        session.rollback()

    artifacts = await _run_enrich_io(
        snapshot,
        phone_last4_override=phone_last4_override,
        id_card_last4_override=id_card_last4_override,
        confirm_sign=confirm_sign,
        run_fetch=run_fetch,
    )
    triage = _commit_enrich_result(session, triage_id, artifacts)
    if triage is not None:
        _dispatch_post_enrich_alert(session, triage)


async def enrich_and_fetch_triage_item(
    triage_id: int,
    *,
    phone_last4_override: Optional[str] = None,
    id_card_last4_override: Optional[str] = None,
    confirm_sign: bool = False,
    run_fetch: bool = True,
    session: Optional[Session] = None,
    delay_seconds: float = 0.0,
    expected_merge_version: Optional[int] = None,
) -> None:
    """Enrich an ``InboxTriageItem``, fetch docs/invoices, and auto-archive if covered by rules."""
    if delay_seconds > 0:
        await asyncio.sleep(delay_seconds)

    if session is not None:
        await _enrich_with_session(
            session,
            triage_id,
            phone_last4_override=phone_last4_override,
            id_card_last4_override=id_card_last4_override,
            confirm_sign=confirm_sign,
            run_fetch=run_fetch,
        )
        return

    try:
        with Session(engine) as read_session:
            snapshot = _load_enrich_snapshot(
                read_session,
                triage_id,
                expected_merge_version=expected_merge_version,
            )
        if snapshot is None:
            return

        artifacts = await _run_enrich_io(
            snapshot,
            phone_last4_override=phone_last4_override,
            id_card_last4_override=id_card_last4_override,
            confirm_sign=confirm_sign,
            run_fetch=run_fetch,
        )

        with Session(engine) as write_session:
            triage = _commit_enrich_result(write_session, triage_id, artifacts)
            if triage is not None:
                _dispatch_post_enrich_alert(write_session, triage)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Unhandled error in enrich_and_fetch_triage_item(%s)", triage_id)
        with Session(engine) as err_session:
            triage = err_session.exec(
                select(InboxTriageItem)
                .where(InboxTriageItem.id == triage_id)
                .with_for_update()
            ).first()
            if triage is not None and triage.status not in (
                TriageStatus.CONFIRMED,
                TriageStatus.IGNORED,
            ):
                triage.status = TriageStatus.MANUAL_FETCH_REQUIRED
                triage.error_or_manual_reason = f"自动抓取或解析异常：{str(exc)[:180]}"
                err_session.add(triage)
                err_session.commit()
