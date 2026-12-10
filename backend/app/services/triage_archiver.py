"""Shared atomic triage archiving, confirmation, and undo/reopen service."""

from __future__ import annotations

import logging
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlmodel import Session, select

from app.core.constants import ALLOWED_CRIME_TYPES, AuditAction
from app.core.security import get_accessible_case_ids_filter, record_audit_log
from app.core.seed import resolve_default_subtype_and_stage
from app.models.entities import (
    AuditLog,
    Case,
    CaseCategory,
    CaseEvent,
    CaseMember,
    CaseMemberRole,
    CaseVisibility,
    Deadline,
    Document,
    InboxTriageItem,
    RiskLevel,
    ScheduleItem,
    TriageStatus,
    User,
    utcnow,
)
from app.services import file_bridge
from app.services.deadline_engine import derive_deadlines_for_event
from app.services.sms_parser import (
    _case_number_match_keys,
    normalize_case_number,
    suggest_stage_for_event,
)

logger = logging.getLogger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


class CaseGlobalConflictError(Exception):
    """Raised when global case-number dedup finds an archived or inaccessible existing case."""

    def __init__(self, conflict_kind: str, case: Optional[Case] = None) -> None:
        self.conflict_kind = conflict_kind
        self.case = case
        super().__init__(conflict_kind)


@dataclass
class TriageApplyResult:
    case_id: int
    created_event_id: Optional[int] = None
    generated_deadline_count: int = 0
    created_schedule_id: Optional[int] = None
    archived_documents: list[str] = field(default_factory=list)


def _to_utc(dt: datetime) -> datetime:
    localized = dt.replace(tzinfo=SHANGHAI_TZ) if dt.tzinfo is None else dt
    return localized.astimezone(timezone.utc)


def _parse_optional_date(raw: Any) -> Optional[date]:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, str) and len(raw.strip()) >= 10:
        try:
            return date.fromisoformat(raw.strip()[:10])
        except ValueError:
            return None
    return None


def _parse_optional_datetime(raw: Any) -> Optional[datetime]:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return dt.replace(tzinfo=SHANGHAI_TZ) if dt.tzinfo is None else dt
        except ValueError:
            return None
    return None


def find_global_cases_by_number(session: Session, case_number: str) -> list[Case]:
    """Search ALL cases globally (including archived/other users) by normalized case_number keys."""
    target_keys = _case_number_match_keys(case_number)
    if not target_keys:
        return []
    all_with_no = session.exec(select(Case).where(Case.case_number != None)).all()  # noqa: E711
    return [
        c for c in all_with_no if c.case_number and bool(_case_number_match_keys(c.case_number) & target_keys)
    ]


def infer_procedure_subtype_from_case_number(
    case_cat: CaseCategory, case_number: Optional[str]
) -> Optional[str]:
    """Infer accurate procedural subtype (e.g. 二审/再审/刑事二审) from normalized case number."""
    if not case_number:
        return None
    if case_cat == CaseCategory.CIVIL:
        if "民终" in case_number or "民辖终" in case_number:
            return "二审"
        if "民再" in case_number or "民申" in case_number:
            return "再审"
        if "民初" in case_number:
            return "一审"
    elif case_cat == CaseCategory.CRIMINAL:
        if "刑终" in case_number:
            return "刑事二审"
        if "刑初" in case_number:
            return "刑事一审"
        if any(tok in case_number for tok in ("刑检", "检刑", "检公诉", "检捕", "检诉", "检受")):
            return "审查起诉"
    elif case_cat == CaseCategory.ADMINISTRATIVE:
        if "行终" in case_number:
            return "行政二审"
        if "行复" in case_number or "复议" in case_number:
            return "行政复议"
        if "行初" in case_number:
            return "行政一审"
    elif case_cat == CaseCategory.ENFORCEMENT:
        if "执保" in case_number or "财保" in case_number:
            return "财产保全"
        return "执行"
    return None


def extract_judge_info_from_payload(
    payload: dict[str, Any] | None,
) -> tuple[Optional[str], Optional[str]]:
    """Extract judge/officer name and phone from triage extracted_payload."""
    if not isinstance(payload, dict):
        return None, None

    judge_name = str(payload.get("judge_name") or "").strip()
    judge_phone = str(payload.get("judge_phone") or "").strip()

    parsed_docs = payload.get("parsed_docs")
    if isinstance(parsed_docs, list):
        for doc in parsed_docs:
            if not isinstance(doc, dict):
                continue
            if not judge_name and doc.get("judge_name"):
                judge_name = str(doc["judge_name"]).strip()
            if not judge_phone and doc.get("judge_phone"):
                judge_phone = str(doc["judge_phone"]).strip()

    return (judge_name or None), (judge_phone or None)


def auto_create_case_for_triage(
    session: Session,
    *,
    owner: User,
    payload: dict[str, Any],
) -> tuple[Case, bool, Optional[dict[str, Any]]]:
    """
    Create (or safely reuse under advisory lock) a Case from extracted SMS/PDF payload.

    Returns ``(case, created_case, related_case_hint)``.
    """
    assert owner.id is not None
    case_number = normalize_case_number(payload.get("case_number"))
    if not case_number:
        raise ValueError("Cannot auto-create case without a clear case_number")

    try:
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:cn))"),
                {"cn": case_number},
            )
    except Exception:  # noqa: BLE001
        pass

    accessible_ids = get_accessible_case_ids_filter(owner, session)
    global_matches = find_global_cases_by_number(session, case_number)
    if global_matches:
        accessible_active = [
            c for c in global_matches if c.id in accessible_ids and not c.is_archived
        ]
        if accessible_active:
            return accessible_active[0], False, None
        accessible_archived = [
            c for c in global_matches if c.id in accessible_ids and c.is_archived
        ]
        if accessible_archived:
            raise CaseGlobalConflictError("archived_accessible", accessible_archived[0])
        raise CaseGlobalConflictError("inaccessible_existing", None)

    raw_cat = str(payload.get("case_category_guess") or "civil").strip()
    try:
        case_cat = CaseCategory(raw_cat)
    except ValueError:
        case_cat = CaseCategory.CIVIL

    inferred_subtype = infer_procedure_subtype_from_case_number(case_cat, case_number)
    subtype, stage = resolve_default_subtype_and_stage(
        case_cat, requested_subtype=inferred_subtype
    )
    inv_meta = payload.get("invoice_meta") if isinstance(payload.get("invoice_meta"), dict) else {}
    client_raw = str(
        payload.get("client_name_guess")
        or payload.get("client_hint")
        or inv_meta.get("buyer_name")
        or ""
    ).strip()
    client_name = client_raw if len(client_raw) >= 2 else "待补充委托人"
    opponent_raw = str(payload.get("opponent_name") or "").strip()
    opponent_name = opponent_raw[:120] if len(opponent_raw) >= 2 else None
    cause_of_action = str(payload.get("cause_of_action") or "").strip()
    charge_name = str(payload.get("charge_name") or "").strip() or None
    is_invoice_payload = (
        payload.get("item_type") == "invoice_archive"
        or payload.get("sms_category") == "invoice"
    )
    agency = None if is_invoice_payload else (str(payload.get("agency") or "").strip() or None)
    judge_name, judge_phone = extract_judge_info_from_payload(payload)
    if client_name != "待补充委托人":
        case_title = f"{client_name}涉嫌{charge_name}" if (case_cat == CaseCategory.CRIMINAL and charge_name) else client_name
    elif cause_of_action:
        case_title = cause_of_action
    elif case_cat == CaseCategory.CRIMINAL and charge_name:
        case_title = f"{case_number} {charge_name}"
    else:
        case_title = f"{case_number} 待补充案件"

    ev_guess = str(payload.get("event_type_guess") or "").strip()
    inferred_custody: Optional[str] = None
    if case_cat == CaseCategory.CRIMINAL:
        if ev_guess in ("detention_notified", "case_transferred_arrest", "arrest_executed"):
            inferred_custody = "在押"
        elif ev_guess == "bail_granted":
            inferred_custody = "取保候审"
        elif ev_guess == "residential_surveillance_granted":
            inferred_custody = "监视居住"

    related_hint: Optional[dict[str, Any]] = None
    if client_name != "待补充委托人" and accessible_ids:
        related_cases = session.exec(
            select(Case).where(
                Case.id.in_(accessible_ids),  # type: ignore[union-attr]
                Case.is_archived == False,  # noqa: E712
                Case.client_name == client_name,
            )
        ).all()
        if related_cases:
            rc = related_cases[0]
            related_hint = {
                "case_id": rc.id,
                "case_title": rc.case_title,
                "case_number": rc.case_number,
                "procedure_subtype": rc.procedure_subtype,
            }

    now = utcnow()
    existing_paths = {p for p in session.exec(select(Case.folder_rel_path)).all() if p}
    folder_rel_path = file_bridge.build_case_folder_rel_path(
        case_number=case_number,
        client_name=client_name,
        case_title=case_title,
        existing_paths=existing_paths,
    )
    try:
        new_case = Case(
            case_title=case_title,
            case_number=case_number,
            case_category=case_cat,
            procedure_subtype=subtype,
            current_stage=stage,
            stage_entered_at=now,
            visibility=CaseVisibility.TEAM,
            owner_id=owner.id,
            client_name=client_name,
            opponent_name=opponent_name,
            handling_agency=agency,
            judge_or_officer_name=judge_name,
            judge_or_officer_phone=judge_phone,
            crime_type=ALLOWED_CRIME_TYPES[0] if case_cat == CaseCategory.CRIMINAL else None,
            charge_name=charge_name if case_cat == CaseCategory.CRIMINAL else None,
            custody_status=inferred_custody,
            folder_rel_path=folder_rel_path,
            created_at=now,
            updated_at=now,
        )
        session.add(new_case)
        session.flush()
        assert new_case.id is not None

        session.add(
            CaseMember(
                case_id=new_case.id,
                user_id=owner.id,
                role_in_case=CaseMemberRole.LEAD,
            )
        )
        record_audit_log(
            session,
            actor_user_id=owner.id,
            action=AuditAction.CASE_AUTO_CREATE,
            entity_type="case",
            entity_id=new_case.id,
            case_id=new_case.id,
            detail={
                "case_title": new_case.case_title,
                "case_number": new_case.case_number,
                "case_category": new_case.case_category.value,
            },
        )
        file_bridge.ensure_case_directories(folder_rel_path)
    except Exception:
        if not file_bridge.release_empty_reserved_folder(folder_rel_path):
            file_bridge.remove_empty_case_directory(folder_rel_path)
        raise
    return new_case, True, related_hint


def build_confirm_kwargs_from_triage(
    item: InboxTriageItem, target_case: Case
) -> dict[str, Any]:
    """Build complete Event/Deadline/Schedule/Subfolder kwargs from extracted triage payload."""
    payload = item.extracted_payload or {}
    if item.item_type == "invoice_archive":
        return {"file_subfolder": "05_财务与发票"}

    hearing_dt = _parse_optional_datetime(payload.get("hearing_time"))
    ev_type = str(payload.get("event_type_guess") or "").strip() or None
    if ev_type is None and hearing_dt is not None:
        ev_type = "hearing_scheduled"

    ev_date = _parse_optional_date(payload.get("event_date"))
    if ev_date is None:
        ev_date = hearing_dt.date() if hearing_dt is not None else datetime.now(SHANGHAI_TZ).date()

    auth_days_raw = payload.get("authority_specified_days")
    auth_days = int(auth_days_raw) if isinstance(auth_days_raw, int) and auth_days_raw > 0 else None
    doc_hint = str(payload.get("doc_title_hint") or "").strip() or None

    kwargs: dict[str, Any] = {
        "file_subfolder": "01_司法与程序文书",
        "event_type": ev_type,
        "event_date": ev_date if ev_type else None,
        "authority_specified_days": auth_days,
        "event_notes": f"自动识别入案：{doc_hint}" if doc_hint else "收件箱快捷确认入案",
        "new_stage": None,
    }
    if hearing_dt is not None:
        summons_reason = str(payload.get("summons_reason") or "").strip() or "开庭审理"
        kwargs["hearing_category"] = "hearing"
        kwargs["hearing_title"] = summons_reason
        kwargs["hearing_start"] = hearing_dt
        kwargs["hearing_end"] = hearing_dt + timedelta(minutes=90)
        kwargs["hearing_location"] = payload.get("hearing_location")
    return kwargs


_PRESERVATION_RENEWAL_RULE_CODES = frozenset(
    {
        "PRESERVATION_BANK_1Y",
        "PRESERVATION_MOVABLE_2Y",
        "PRESERVATION_REAL_ESTATE_3Y",
        "ENF_PRESERVATION_BANK_1Y",
        "ENF_PRESERVATION_MOVABLE_2Y",
        "ENF_PRESERVATION_REAL_ESTATE_3Y",
    }
)


def _norm_party_key(name: Optional[str]) -> str:
    return re.sub(r"[\s()（）·]+", "", (name or "").strip())


def _opponents_overlap(opp_a: Optional[str], opp_b: Optional[str]) -> bool:
    tokens_a = [_norm_party_key(p) for p in re.split(r"[、,，;；/]+", opp_a or "") if _norm_party_key(p)]
    tokens_b = [_norm_party_key(p) for p in re.split(r"[、,，;；/]+", opp_b or "") if _norm_party_key(p)]
    if not tokens_a or not tokens_b:
        return False
    for a in tokens_a:
        for b in tokens_b:
            if a == b or (len(a) >= 4 and len(b) >= 4 and (a in b or b in a)):
                return True
    return False


def _link_preservation_lift_conservatively(
    session: Session,
    *,
    actor_user: User,
    source_case: Case,
    event_date: date,
    doc_title: str,
    source_sms_id: Optional[int],
    now: datetime,
) -> Optional[dict[str, Any]]:
    """Conservatively link preservation lift to related active 财产保全 case(s) without auto-closing deadlines.

    Strictly respects PRIVATE isolation: only touches cases accessible to AND editable by ``actor_user``.
    """
    assert actor_user.id is not None
    assert source_case.id is not None

    open_self_renewals = list(
        session.exec(
            select(Deadline).where(
                Deadline.case_id == source_case.id,
                Deadline.is_completed == False,  # noqa: E712
                Deadline.rule_code.in_(_PRESERVATION_RENEWAL_RULE_CODES),  # type: ignore[union-attr]
            )
        ).all()
    )

    linked_cases_info: list[dict[str, Any]] = []
    total_open_renewals = len(open_self_renewals)

    # When lift arrives on a main litigation case (e.g. 民初), look for related active 财产保全 case(s)
    src_client_norm = _norm_party_key(source_case.client_name)
    if (
        source_case.procedure_subtype != "财产保全"
        and src_client_norm
        and source_case.client_name != "待补充委托人"
    ):
        accessible_ids = get_accessible_case_ids_filter(actor_user, session)
        if accessible_ids:
            cand_pres_cases = list(
                session.exec(
                    select(Case).where(
                        Case.id.in_(accessible_ids),  # type: ignore[union-attr]
                        Case.id != source_case.id,
                        Case.is_archived == False,  # noqa: E712
                        Case.procedure_subtype == "财产保全",
                    )
                ).all()
            )
            for pc in cand_pres_cases:
                if pc.id is None:
                    continue
                if pc.visibility == CaseVisibility.PRIVATE and pc.owner_id != actor_user.id:
                    continue
                if _norm_party_key(pc.client_name) != src_client_norm:
                    continue
                if source_case.opponent_name and pc.opponent_name:
                    if not _opponents_overlap(source_case.opponent_name, pc.opponent_name):
                        continue

                # Advance related 财产保全 case stage conservatively to 续保/解保处理
                next_stage = suggest_stage_for_event(
                    pc.case_category.value,
                    "preservation_lifted",
                    procedure_subtype=pc.procedure_subtype,
                    current_stage=pc.current_stage,
                )
                if next_stage and next_stage != pc.current_stage:
                    pc.current_stage = next_stage
                    pc.stage_entered_at = now
                    pc.updated_at = now
                    session.add(pc)

                # Idempotently record cross-case preservation_lifted event on related 执保 case
                existing_rel_ev = None
                if source_sms_id is not None:
                    existing_rel_ev = session.exec(
                        select(CaseEvent).where(
                            CaseEvent.case_id == pc.id,
                            CaseEvent.event_type == "preservation_lifted",
                            CaseEvent.source_sms_id == source_sms_id,
                        )
                    ).first()
                if existing_rel_ev is None:
                    src_ref = source_case.case_number or source_case.case_title
                    session.add(
                        CaseEvent(
                            case_id=pc.id,
                            event_type="preservation_lifted",
                            event_date=event_date,
                            service_method="electronic",
                            source_sms_id=source_sms_id,
                            notes=(
                                f"关联主案 {src_ref} 收到「{doc_title}」；"
                                "已保守保留未办结续封提醒，请核对是否全部解保后手动办结"
                            ),
                            created_by=actor_user.id,
                        )
                    )

                pc_open_renewals = list(
                    session.exec(
                        select(Deadline).where(
                            Deadline.case_id == pc.id,
                            Deadline.is_completed == False,  # noqa: E712
                            Deadline.rule_code.in_(_PRESERVATION_RENEWAL_RULE_CODES),  # type: ignore[union-attr]
                        )
                    ).all()
                )
                total_open_renewals += len(pc_open_renewals)
                linked_cases_info.append(
                    {
                        "case_id": pc.id,
                        "case_number": pc.case_number,
                        "case_title": pc.case_title,
                        "stage": pc.current_stage,
                        "open_renewal_count": len(pc_open_renewals),
                    }
                )

    if not linked_cases_info and total_open_renewals == 0:
        return None

    parts: list[str] = []
    if linked_cases_info:
        labels = "、".join(
            str(x.get("case_number") or x.get("case_title")) for x in linked_cases_info
        )
        parts.append(f"已同步推进关联财产保全案（{labels}）至「续保/解保处理」")
    if total_open_renewals > 0:
        parts.append(
            f"检测到 {total_open_renewals} 条未办结续封提醒，为防部分解保误关，请人工核对后手动办结"
        )
    else:
        parts.append("若涉及续封提醒请结合裁定书内容核对")
    return {
        "message": "；".join(parts),
        "linked_cases": linked_cases_info,
        "open_renewal_count": total_open_renewals,
    }


def apply_triage_to_case(
    session: Session,
    *,
    item: InboxTriageItem,
    actor_user: User,
    target_case: Case,
    file_subfolder: Optional[str] = None,
    event_type: Optional[str] = None,
    event_date: Optional[date] = None,
    service_method: str = "electronic",
    authority_specified_days: Optional[int] = None,
    event_notes: Optional[str] = None,
    new_stage: Optional[str] = None,
    auto_advance_stage: bool = True,
    hearing_category: str = "hearing",
    hearing_title: Optional[str] = None,
    hearing_start: Optional[datetime] = None,
    hearing_end: Optional[datetime] = None,
    hearing_location: Optional[str] = None,
    hearing_risk_level: RiskLevel = RiskLevel.HIGH,
    auto_archived: bool = False,
    triage_reason: Optional[str] = None,
    created_case: bool = False,
) -> TriageApplyResult:
    """Atomically archive triage files and commit Event/Deadlines/Schedule/Stage to ``target_case``."""
    assert actor_user.id is not None
    assert target_case.id is not None

    now = utcnow()
    default_subfolder = (
        "05_财务与发票" if item.item_type == "invoice_archive" else "01_司法与程序文书"
    )
    target_subfolder = file_subfolder or default_subfolder
    if target_subfolder not in file_bridge.STANDARD_CASE_SUBFOLDERS:
        raise ValueError(f"Invalid file_subfolder: {target_subfolder}")

    st_utc: Optional[datetime] = None
    en_utc: Optional[datetime] = None
    if hearing_start is not None and hearing_end is not None:
        st_utc = _to_utc(hearing_start)
        en_utc = _to_utc(hearing_end)
        if en_utc <= st_utc:
            raise ValueError("hearing_end must be after hearing_start")

    archived_paths: list[str] = []
    moved_files: list[tuple[str, str]] = []
    extracted = dict(item.extracted_payload or {})
    try:
        for src_rel in list(item.downloaded_files or []):
            desired_name = Path(src_rel).name
            new_rel = file_bridge.move_rel_file_to_case(
                src_rel,
                target_case.folder_rel_path,
                target_subfolder,
                desired_filename=desired_name,
            )
            moved_files.append((src_rel, new_rel))
            archived_paths.append(new_rel)
            existing_doc = session.exec(
                select(Document).where(Document.rel_file_path == src_rel)
            ).first()
            if existing_doc is not None:
                existing_doc.case_id = target_case.id
                existing_doc.folder_category = target_subfolder
                existing_doc.file_name = Path(new_rel).name
                existing_doc.rel_file_path = new_rel
                session.add(existing_doc)
            else:
                session.add(
                    Document(
                        case_id=target_case.id,
                        folder_category=target_subfolder,
                        file_name=Path(new_rel).name,
                        rel_file_path=new_rel,
                        doc_subtype=extracted.get("doc_title_hint"),
                        invoice_meta=extracted.get("invoice_meta"),
                        uploaded_by=actor_user.id,
                    )
                )

        created_event_id: Optional[int] = None
        deadline_count = 0
        clean_event_type = event_type.strip() if event_type else None

        # Update criminal custody status BEFORE deriving deadlines so current & existing events
        # evaluate holiday_roll_mode / condition_match against the new custody state.
        custody_changed = False
        if target_case.case_category == CaseCategory.CRIMINAL and clean_event_type:
            next_custody: Optional[str] = None
            if clean_event_type in ("detention_notified", "case_transferred_arrest", "arrest_executed"):
                next_custody = "在押"
            elif clean_event_type == "bail_granted":
                next_custody = "取保候审"
            elif clean_event_type == "residential_surveillance_granted":
                next_custody = "监视居住"
            if next_custody and target_case.custody_status != next_custody:
                extracted["previous_custody_status"] = target_case.custody_status
                extracted["custody_status_changed"] = True
                target_case.custody_status = next_custody
                custody_changed = True
                session.add(target_case)
                session.flush()

        if clean_event_type and event_date:
            ev = CaseEvent(
                case_id=target_case.id,
                event_type=clean_event_type,
                event_date=event_date,
                service_method=service_method,
                authority_specified_days=authority_specified_days,
                source_sms_id=item.sms_id,
                notes=event_notes,
                created_by=actor_user.id,
            )
            session.add(ev)
            session.flush()
            created_event_id = ev.id
            deadlines = derive_deadlines_for_event(session, target_case, ev)
            deadline_count = len(deadlines)

        if custody_changed:
            existing_events = list(
                session.exec(select(CaseEvent).where(CaseEvent.case_id == target_case.id)).all()
            )
            for existing_ev in existing_events:
                if existing_ev.id != created_event_id:
                    derive_deadlines_for_event(session, target_case, existing_ev)

        created_schedule_id: Optional[int] = None
        if st_utc is not None and en_utc is not None:
            sched = ScheduleItem(
                case_id=target_case.id,
                owner_id=actor_user.id,
                category=hearing_category,
                title=(hearing_title or "开庭审理").strip(),
                start_time=st_utc,
                end_time=en_utc,
                location=hearing_location,
                risk_level=hearing_risk_level,
            )
            session.add(sched)
            session.flush()
            created_schedule_id = sched.id

        previous_stage = target_case.current_stage
        resolved_stage = new_stage.strip() if new_stage and new_stage.strip() else None
        if not resolved_stage and auto_advance_stage and clean_event_type:
            resolved_stage = suggest_stage_for_event(
                target_case.case_category.value,
                clean_event_type,
                procedure_subtype=target_case.procedure_subtype,
                current_stage=target_case.current_stage,
            )
        if resolved_stage and resolved_stage != target_case.current_stage:
            extracted["previous_case_stage"] = previous_stage
            target_case.current_stage = resolved_stage
            target_case.stage_entered_at = now
        extracted_judge, extracted_phone = extract_judge_info_from_payload(extracted)
        if not target_case.judge_or_officer_name and extracted_judge:
            target_case.judge_or_officer_name = extracted_judge
        if not target_case.judge_or_officer_phone and extracted_phone:
            target_case.judge_or_officer_phone = extracted_phone
        if item.item_type != "invoice_archive":
            extracted_client = str(
                extracted.get("client_hint") or extracted.get("client_name_guess") or ""
            ).strip()
            if (
                target_case.client_name == "待补充委托人"
                and len(extracted_client) >= 2
                and extracted_client != "待补充委托人"
            ):
                target_case.client_name = extracted_client[:120]
                if target_case.case_title.endswith("待补充案件"):
                    target_case.case_title = (
                        f"{extracted_client}涉嫌{target_case.charge_name}"
                        if (target_case.case_category == CaseCategory.CRIMINAL and target_case.charge_name)
                        else extracted_client
                    )
        if not target_case.opponent_name and item.item_type != "invoice_archive":
            extracted_opp = str(extracted.get("opponent_name") or "").strip()
            if len(extracted_opp) >= 2:
                target_case.opponent_name = extracted_opp[:120]
        if not target_case.handling_agency and item.item_type != "invoice_archive":
            extracted_agency = str(extracted.get("agency") or "").strip()
            if extracted_agency:
                target_case.handling_agency = extracted_agency
        if target_case.case_category == CaseCategory.CRIMINAL:
            if not target_case.charge_name and extracted.get("charge_name"):
                target_case.charge_name = str(extracted["charge_name"]).strip() or None
        target_case.updated_at = now
        session.add(target_case)

        if clean_event_type == "preservation_lifted" and event_date is not None:
            lift_doc_title = str(extracted.get("doc_title_hint") or "解除保全裁定书")
            lift_notice = _link_preservation_lift_conservatively(
                session,
                actor_user=actor_user,
                source_case=target_case,
                event_date=event_date,
                doc_title=lift_doc_title,
                source_sms_id=item.sms_id,
                now=now,
            )
            if lift_notice is not None:
                extracted["preservation_lift_notice"] = lift_notice
                notice_msg = str(lift_notice.get("message") or "").strip()
                if notice_msg:
                    triage_reason = (
                        f"{triage_reason}；{notice_msg}" if triage_reason else notice_msg
                    )

        if created_case:
            extracted["auto_created_case_id"] = target_case.id
            extracted["auto_created_case"] = True
        extracted["auto_archived"] = auto_archived
        extracted["archived_subfolder"] = target_subfolder
        if created_event_id is not None:
            extracted["auto_created_event_id"] = created_event_id
        if created_schedule_id is not None:
            extracted["auto_created_schedule_id"] = created_schedule_id
        if auto_archived:
            extracted["triage_decision"] = "auto_archived"
        else:
            extracted["triage_decision"] = "confirmed"
        if triage_reason:
            extracted["triage_reason"] = triage_reason

        item.status = TriageStatus.CONFIRMED
        item.matched_case_id = target_case.id
        item.confirmed_by = actor_user.id
        item.confirmed_at = now
        item.error_or_manual_reason = None
        item.extracted_payload = extracted
        if archived_paths:
            item.downloaded_files = archived_paths
        session.add(item)

        record_audit_log(
            session,
            actor_user_id=actor_user.id,
            action=AuditAction.INBOX_AUTO_ARCHIVE if auto_archived else AuditAction.INBOX_CONFIRM,
            entity_type="inbox_triage_item",
            entity_id=item.id,
            case_id=target_case.id,
            detail={
                "auto_archived": auto_archived,
                "created_case": created_case,
                "created_event_id": created_event_id,
                "generated_deadline_count": deadline_count,
                "created_schedule_id": created_schedule_id,
                "archived_documents": archived_paths,
                "new_stage": target_case.current_stage,
                "reason": triage_reason,
            },
        )
    except Exception:
        for orig_rel, dst_rel in reversed(moved_files):
            try:
                dst_abs = file_bridge.resolve_safe_path(dst_rel, must_exist=True)
                orig_abs = file_bridge.resolve_safe_path(orig_rel, must_exist=False)
                orig_abs.parent.mkdir(parents=True, exist_ok=True)
                if not orig_abs.exists():
                    shutil.move(os.fspath(dst_abs), os.fspath(orig_abs))
                else:
                    file_bridge.move_rel_file_to_staging(
                        dst_rel,
                        is_invoice=(item.item_type == "invoice_archive"),
                        batch_key=f"triage_{item.id}_rollback",
                        desired_filename=Path(orig_rel).name,
                    )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Failed to roll back moved file %s -> %s", dst_rel, orig_rel, exc_info=True
                )
        raise

    return TriageApplyResult(
        case_id=target_case.id,
        created_event_id=created_event_id,
        generated_deadline_count=deadline_count,
        created_schedule_id=created_schedule_id,
        archived_documents=archived_paths,
    )


def reopen_triage_item(
    session: Session,
    *,
    item: InboxTriageItem,
    actor_user: User,
) -> InboxTriageItem:
    """Undo a confirmed/auto-archived triage item back to ``PENDING`` for manual re-triage."""
    assert actor_user.id is not None
    extracted = dict(item.extracted_payload or {})
    prev_case_id = item.matched_case_id
    is_invoice = item.item_type == "invoice_archive"
    batch_key = f"triage_{item.id}_reopen"

    restored_files: list[str] = []
    missing_files: list[str] = []
    for rel_path in list(item.downloaded_files or []):
        try:
            new_rel = file_bridge.move_rel_file_to_staging(
                rel_path,
                is_invoice=is_invoice,
                batch_key=batch_key,
                desired_filename=Path(rel_path).name,
            )
            restored_files.append(new_rel)
            existing_doc = session.exec(
                select(Document).where(Document.rel_file_path == rel_path)
            ).first()
            if existing_doc is not None:
                if is_invoice:
                    existing_doc.case_id = None
                    existing_doc.folder_category = file_bridge.UNCLAIMED_INVOICES_DIR
                    existing_doc.file_name = Path(new_rel).name
                    existing_doc.rel_file_path = new_rel
                    session.add(existing_doc)
                else:
                    session.delete(existing_doc)
        except (FileNotFoundError, file_bridge.PathSecurityError):
            missing_files.append(rel_path)
            stale_doc = session.exec(
                select(Document).where(Document.rel_file_path == rel_path)
            ).first()
            if stale_doc is not None:
                session.delete(stale_doc)
            continue

    sched_id = extracted.pop("auto_created_schedule_id", None)
    if isinstance(sched_id, int):
        sched = session.get(ScheduleItem, sched_id)
        if sched is not None:
            session.delete(sched)

    event_id = extracted.pop("auto_created_event_id", None)
    if isinstance(event_id, int):
        dls = list(
            session.exec(select(Deadline).where(Deadline.source_event_id == event_id)).all()
        )
        has_manual_override = False
        for dl in dls:
            if dl.is_manual_override:
                has_manual_override = True
            else:
                session.delete(dl)
        if not has_manual_override:
            ev = session.get(CaseEvent, event_id)
            if ev is not None:
                session.delete(ev)

    prev_stage = extracted.pop("previous_case_stage", None)
    custody_was_changed = bool(extracted.pop("custody_status_changed", False))
    prev_custody = extracted.pop("previous_custody_status", None)
    auto_case_id = extracted.pop("auto_created_case_id", None)
    extracted.pop("auto_created_case", None)
    extracted.pop("archived_subfolder", None)
    extracted["action_epoch"] = int(extracted.get("action_epoch") or 0) + 1
    extracted["auto_archived"] = False
    extracted["triage_decision"] = "needs_confirm"
    extracted["triage_reason"] = "已撤回归档，请人工重新确认归属案件与事项"

    item.status = TriageStatus.PENDING
    item.confirmed_by = None
    item.confirmed_at = None
    item.error_or_manual_reason = None
    item.extracted_payload = extracted
    item.downloaded_files = restored_files
    session.add(item)
    session.flush()

    deleted_empty_auto_case = False
    if prev_case_id is not None:
        prev_case = session.get(Case, prev_case_id)
        if prev_case is not None:
            if isinstance(prev_stage, str) and prev_stage.strip():
                prev_case.current_stage = prev_stage.strip()
                session.add(prev_case)
            if custody_was_changed:
                prev_case.custody_status = prev_custody if isinstance(prev_custody, str) else None
                session.add(prev_case)
                session.flush()
                for rem_ev in session.exec(
                    select(CaseEvent).where(CaseEvent.case_id == prev_case.id)
                ).all():
                    derive_deadlines_for_event(session, prev_case, rem_ev)
            if auto_case_id == prev_case_id:
                has_ev = session.exec(select(CaseEvent.id).where(CaseEvent.case_id == prev_case_id)).first() is not None
                has_dl = session.exec(select(Deadline.id).where(Deadline.case_id == prev_case_id)).first() is not None
                has_sc = session.exec(select(ScheduleItem.id).where(ScheduleItem.case_id == prev_case_id)).first() is not None
                has_doc = session.exec(select(Document.id).where(Document.case_id == prev_case_id)).first() is not None
                has_other_triage = session.exec(
                    select(InboxTriageItem.id).where(
                        InboxTriageItem.matched_case_id == prev_case_id,
                        InboxTriageItem.id != item.id,
                    )
                ).first() is not None
                if not (has_ev or has_dl or has_sc or has_doc or has_other_triage):
                    item.matched_case_id = None
                    session.add(item)
                    for m in session.exec(select(CaseMember).where(CaseMember.case_id == prev_case_id)).all():
                        session.delete(m)
                    for log in session.exec(select(AuditLog).where(AuditLog.case_id == prev_case_id)).all():
                        log.case_id = None
                        session.add(log)
                    folder_rel = prev_case.folder_rel_path
                    session.delete(prev_case)
                    session.flush()
                    file_bridge.remove_empty_case_directory(folder_rel)
                    deleted_empty_auto_case = True

    record_audit_log(
        session,
        actor_user_id=actor_user.id,
        action=AuditAction.INBOX_REOPEN,
        entity_type="inbox_triage_item",
        entity_id=item.id,
        case_id=None if deleted_empty_auto_case else prev_case_id,
        detail={
            "restored_files": restored_files,
            "removed_missing_files": missing_files,
            "deleted_empty_auto_case": deleted_empty_auto_case,
        },
    )
    return item


def mark_triage_ignored(
    session: Session,
    *,
    item: InboxTriageItem,
    actor_user: User,
    source: str = "inbox",
) -> InboxTriageItem:
    """Atomically ignore a non-confirmed triage item and write an audit entry."""
    assert actor_user.id is not None
    if item.item_type == "invoice_archive":
        for rel in list(item.downloaded_files or []):
            doc = session.exec(
                select(Document).where(
                    Document.rel_file_path == rel,
                    Document.case_id == None,  # noqa: E711
                )
            ).first()
            if doc is not None:
                session.delete(doc)
    item.status = TriageStatus.IGNORED
    session.add(item)
    record_audit_log(
        session,
        actor_user_id=actor_user.id,
        action=AuditAction.INBOX_IGNORE,
        entity_type="inbox_triage_item",
        entity_id=item.id,
        case_id=item.matched_case_id,
        detail={"item_type": item.item_type, "source": source},
    )
    return item
