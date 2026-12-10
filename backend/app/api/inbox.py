"""Inbox triage queue, manual upload, retry-fetch, simulation, and atomic confirmation API."""

from __future__ import annotations

import logging
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field as PydanticField
from sqlmodel import Session, col, select

from app.core.constants import ALLOWED_CRIME_TYPES, AuditAction, clean_optional_str
from app.core.security import (
    check_case_access,
    check_triage_access,
    filter_visible_triage_items,
    get_accessible_case_ids_filter,
    get_current_user,
    record_audit_log,
)
from app.core.seed import resolve_default_subtype_and_stage
from app.database import get_session
from app.models.entities import (
    Case,
    CaseCategory,
    CaseMember,
    CaseMemberRole,
    CaseVisibility,
    Deadline,
    Document,
    HolidayRollMode,
    InboxTriageItem,
    NotifyTargetType,
    RiskLevel,
    ScheduleItem,
    SmsInbound,
    TriageStatus,
    User,
    utcnow,
)
from app.services import file_bridge
from app.services.court_fetcher import parse_court_document_bytes_with_ocr
from app.services.deadline_engine import calculate_due_date
from app.services.invoice_fetcher import format_invoice_filename, parse_invoice_bytes_with_ocr
from app.services.proactive_enricher import InboxAiEnrichment, parse_ai_enrichment
from app.services.sms_normalizer import compute_sms_hashes, NormalizedSmsPayload
from app.services.sms_parser import (
    CaseMatchResult,
    extract_case_number_from_text,
    match_case_with_confidence,
    parse_sms_regex,
)
from app.services.triage_archiver import (
    apply_triage_to_case,
    build_confirm_kwargs_from_triage,
    extract_judge_info_from_payload,
    infer_procedure_subtype_from_case_number,
    mark_triage_ignored,
    reopen_triage_item,
)
from app.services.triage_pipeline import (
    enrich_and_fetch_triage_item,
    evaluate_and_apply_auto_triage,
    ingest_sms_and_create_triage,
    merge_court_pdf_metadata,
)

logger = logging.getLogger(__name__)
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
router = APIRouter(prefix="/api/inbox", tags=["inbox"])


# --- Schemas ---
class InboxTriageRead(BaseModel):
    id: int
    sms_id: Optional[int]
    owner_user_id: int
    owner_name: str
    matched_case_id: Optional[int]
    matched_case_title: Optional[str] = None
    matched_case_number: Optional[str] = None
    item_type: str
    status: TriageStatus
    auto_archived: bool = False
    triage_reason: Optional[str] = None
    extracted_payload: dict[str, Any]
    ai_enrichment: Optional[InboxAiEnrichment] = None
    downloaded_files: list[str]
    error_or_manual_reason: Optional[str]
    sms_content: Optional[str] = None
    sms_sender: Optional[str] = None
    sms_platform: Optional[str] = None
    sms_category: Optional[str] = None
    confirmed_by: Optional[int] = None
    confirmed_at: Optional[datetime] = None
    created_at: datetime


class BatchIgnoreRequest(BaseModel):
    triage_ids: list[int]


class BatchIgnoreResponse(BaseModel):
    ignored_count: int
    ignored_ids: list[int]


class InboxSimulateRequest(BaseModel):
    content: str
    sender: str = "12368"
    client_platform: str = "ios_shortcuts"
    auto_fetch: bool = True
    phone_last4: Optional[str] = None
    confirm_sign: bool = False
    bypass_dedup: bool = True


class RetryFetchRequest(BaseModel):
    phone_last4: Optional[str] = None
    id_card_last4: Optional[str] = None
    extraction_code: Optional[str] = None
    confirm_sign: bool = True


class ConfirmCreateCasePayload(BaseModel):
    case_title: str
    case_number: Optional[str] = None
    case_category: CaseCategory = CaseCategory.CIVIL
    procedure_subtype: Optional[str] = None
    current_stage: Optional[str] = None
    visibility: CaseVisibility = CaseVisibility.TEAM
    client_name: str = "待补充委托人"
    opponent_name: Optional[str] = None
    handling_agency: Optional[str] = None
    crime_type: Optional[str] = None
    charge_name: Optional[str] = None


class ConfirmCreateHearingPayload(BaseModel):
    category: str = "hearing"
    title: str
    start_time: datetime
    end_time: datetime
    location: Optional[str] = None
    risk_level: RiskLevel = RiskLevel.HIGH


class InboxConfirmRequest(BaseModel):
    case_id: Optional[int] = None
    create_case: Optional[ConfirmCreateCasePayload] = None
    event_type: Optional[str] = None
    event_date: Optional[date] = None
    service_method: str = "electronic"
    authority_specified_days: Optional[int] = None
    event_notes: Optional[str] = None
    new_stage: Optional[str] = None
    create_hearing: Optional[ConfirmCreateHearingPayload] = None
    file_subfolder: Optional[str] = None


class InboxConfirmResponse(BaseModel):
    triage_item: InboxTriageRead
    case_id: int
    created_case: bool
    created_event_id: Optional[int] = None
    generated_deadline_count: int = 0
    created_schedule_id: Optional[int] = None
    archived_documents: list[str] = PydanticField(default_factory=list)


class InboxAdoptAiRequest(BaseModel):
    action: Literal[
        "apply_fields",
        "select_candidate_case",
        "apply_reschedule",
        "create_custom_deadline",
    ]
    case_id: Optional[int] = None
    confirm_archive: bool = False
    schedule_id: Optional[int] = None
    hint_index: int = 0
    target_case_id: Optional[int] = None


class InboxAdoptAiResponse(BaseModel):
    action: str
    adopted_key: str
    triage_item: InboxTriageRead
    message: str
    applied_fields: dict[str, Any] = PydanticField(default_factory=dict)
    case_id: Optional[int] = None
    archived: bool = False
    updated_schedule_id: Optional[int] = None
    created_deadline_id: Optional[int] = None


def _filter_enrichment_for_viewer(
    enrichment: Optional[InboxAiEnrichment],
    accessible_case_ids: Optional[set[int]],
) -> Optional[InboxAiEnrichment]:
    if enrichment is None or accessible_case_ids is None:
        return enrichment
    filtered_candidates = [
        c for c in enrichment.candidate_cases if c.case_id in accessible_case_ids
    ]
    reschedule = enrichment.reschedule_hint
    if (
        reschedule is not None
        and reschedule.case_id is not None
        and reschedule.case_id not in accessible_case_ids
    ):
        reschedule = None
    return enrichment.model_copy(
        update={
            "candidate_cases": filtered_candidates,
            "reschedule_hint": reschedule,
        }
    )


# --- Helpers ---
def _serialize_triage_items(
    session: Session,
    items: list[InboxTriageItem],
    *,
    viewer: Optional[User] = None,
) -> list[InboxTriageRead]:
    if not items:
        return []
    user_ids = {i.owner_user_id for i in items}
    case_ids = {i.matched_case_id for i in items if i.matched_case_id is not None}
    sms_ids = {i.sms_id for i in items if i.sms_id is not None}
    accessible_case_ids = (
        get_accessible_case_ids_filter(viewer, session) if viewer is not None else None
    )

    users_map = {
        u.id: u
        for u in session.exec(select(User).where(col(User.id).in_(user_ids))).all()
    }
    cases_map = (
        {
            c.id: c
            for c in session.exec(select(Case).where(col(Case.id).in_(case_ids))).all()
        }
        if case_ids
        else {}
    )
    sms_map = (
        {
            s.id: s
            for s in session.exec(select(SmsInbound).where(col(SmsInbound.id).in_(sms_ids))).all()
        }
        if sms_ids
        else {}
    )

    out: list[InboxTriageRead] = []
    for item in items:
        owner = users_map.get(item.owner_user_id)
        case = cases_map.get(item.matched_case_id) if item.matched_case_id else None
        sms = sms_map.get(item.sms_id) if item.sms_id else None
        out.append(
            InboxTriageRead(
                id=item.id,  # type: ignore[arg-type]
                sms_id=item.sms_id,
                owner_user_id=item.owner_user_id,
                owner_name=owner.full_name if owner else "未知用户",
                matched_case_id=item.matched_case_id,
                matched_case_title=case.case_title if case else None,
                matched_case_number=case.case_number if case else None,
                item_type=item.item_type,
                status=item.status,
                auto_archived=bool((item.extracted_payload or {}).get("auto_archived")),
                triage_reason=(item.extracted_payload or {}).get("triage_reason"),
                extracted_payload=item.extracted_payload or {},
                ai_enrichment=_filter_enrichment_for_viewer(
                    parse_ai_enrichment(item.extracted_payload),
                    accessible_case_ids,
                ),
                downloaded_files=list(item.downloaded_files or []),
                error_or_manual_reason=item.error_or_manual_reason,
                sms_content=sms.content if sms else None,
                sms_sender=sms.sender_number if sms else None,
                sms_platform=sms.client_platform if sms else None,
                sms_category=sms.sms_category if sms else None,
                confirmed_by=item.confirmed_by,
                confirmed_at=item.confirmed_at,
                created_at=item.created_at,
            )
        )
    return out


def _get_accessible_triage_or_404(
    session: Session, user: User, triage_id: int
) -> InboxTriageItem:
    return check_triage_access(session, user, session.get(InboxTriageItem, triage_id))


# --- Endpoints ---
@router.get("", response_model=list[InboxTriageRead])
def list_inbox_items(
    status_filter: Optional[TriageStatus] = Query(default=None, alias="status"),
    item_type: Optional[str] = Query(default=None),
    matched_case_id: Optional[int] = Query(default=None),
    auto_archived: Optional[bool] = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[InboxTriageRead]:
    stmt = select(InboxTriageItem).order_by(col(InboxTriageItem.created_at).desc(), col(InboxTriageItem.id).desc())
    if status_filter is not None:
        stmt = stmt.where(InboxTriageItem.status == status_filter)
    if item_type:
        stmt = stmt.where(InboxTriageItem.item_type == item_type)
    if matched_case_id is not None:
        stmt = stmt.where(InboxTriageItem.matched_case_id == matched_case_id)

    all_items = list(session.exec(stmt).all())
    if auto_archived is not None:
        all_items = [
            it for it in all_items
            if bool((it.extracted_payload or {}).get("auto_archived")) is auto_archived
        ]

    visible = filter_visible_triage_items(session, current_user, all_items)
    paged = visible[offset : offset + limit]
    return _serialize_triage_items(session, paged, viewer=current_user)


@router.get("/{triage_id}", response_model=InboxTriageRead)
def get_inbox_item(
    triage_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> InboxTriageRead:
    item = _get_accessible_triage_or_404(session, current_user, triage_id)
    return _serialize_triage_items(session, [item], viewer=current_user)[0]


@router.post("/simulate", response_model=InboxTriageRead, status_code=status.HTTP_201_CREATED)
async def simulate_sms_ingest(
    payload: InboxSimulateRequest,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> InboxTriageRead:
    """Dev/workbench helper simulating multi-domain SMS arrival and parsing/fetching."""
    assert current_user.id is not None
    now = datetime.now(timezone.utc)
    shanghai_date, content_hash, dedup_key = compute_sms_hashes(
        current_user.id, payload.content, now
    )
    normalized = NormalizedSmsPayload(
        client_platform=payload.client_platform,
        sender_number=payload.sender,
        content=payload.content.strip(),
        received_at=now,
        shanghai_date=shanghai_date,
        content_hash=content_hash,
        dedup_key=dedup_key,
    )
    dedup_override = f"sim_{secrets.token_hex(12)}" if payload.bypass_dedup else None
    _, triage, _ = ingest_sms_and_create_triage(
        session, current_user, normalized, dedup_override=dedup_override
    )
    assert triage.id is not None
    await enrich_and_fetch_triage_item(
        triage.id,
        phone_last4_override=payload.phone_last4,
        confirm_sign=payload.confirm_sign,
        run_fetch=payload.auto_fetch,
        session=session,
    )
    session.refresh(triage)
    return _serialize_triage_items(session, [triage])[0]


@router.post("/manual-upload", response_model=InboxTriageRead, status_code=status.HTTP_201_CREATED)
async def manual_upload_triage_files(
    files: list[UploadFile] = File(...),
    item_type: str = Form(default="judicial_stage_and_doc"),
    case_id: Optional[int] = Form(default=None),
    notes: Optional[str] = Form(default=None),
    auto_archive: bool = Form(default=True),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> InboxTriageRead:
    """Manually upload court PDFs or digital invoices; auto-archive when covered by rules."""
    assert current_user.id is not None
    if item_type not in ("judicial_stage_and_doc", "invoice_archive"):
        raise HTTPException(status_code=400, detail="Unsupported item_type")
    explicit_case: Optional[Case] = None
    if case_id is not None:
        explicit_case = check_case_access(session.get(Case, case_id), current_user, session)

    batch_key = f"manual_{secrets.token_hex(6)}"
    staged_rels: list[str] = []
    parsed_docs: list[dict[str, Any]] = []
    invoice_metas: list[dict[str, Any]] = []
    invoice_meta: Optional[dict[str, Any]] = None
    pending_docs_to_insert: list[Document] = []

    for upload in files:
        raw_bytes = await upload.read()
        orig_name = upload.filename or "uploaded_file.pdf"
        suffix = Path(orig_name).suffix.lower() or ".pdf"

        if item_type == "invoice_archive":
            inv_ext = (
                suffix
                if suffix in (".pdf", ".ofd", ".xml", ".jpg", ".jpeg", ".png", ".webp")
                else ".pdf"
            )
            meta = await parse_invoice_bytes_with_ocr(raw_bytes, ext=inv_ext, fallback_name=orig_name)
            fmt_name = format_invoice_filename(meta, fallback_name=orig_name, ext=inv_ext)
            _, rel_path = file_bridge.save_unclaimed_invoice(fmt_name, raw_bytes)
            staged_rels.append(rel_path)
            invoice_metas.append(meta)
            if invoice_meta is None:
                invoice_meta = meta
            pending_docs_to_insert.append(
                Document(
                    case_id=None,
                    folder_category=file_bridge.UNCLAIMED_INVOICES_DIR,
                    file_name=Path(rel_path).name,
                    rel_file_path=rel_path,
                    doc_subtype="电子发票",
                    invoice_meta=meta,
                    uploaded_by=current_user.id,
                )
            )
        else:
            _, rel_path = file_bridge.save_staged_triage_file(batch_key, orig_name, raw_bytes)
            staged_rels.append(rel_path)
            doc_info = await parse_court_document_bytes_with_ocr(raw_bytes, orig_name)
            if doc_info is not None:
                parsed_docs.append(doc_info)

    payload: dict[str, Any] = {
        "manual_upload": True,
        "notes": notes,
        "parsed_docs": parsed_docs,
    }
    if invoice_metas:
        payload["invoice_metas"] = invoice_metas
    if invoice_meta:
        payload["invoice_meta"] = invoice_meta
    if item_type == "invoice_archive":
        remark_sources = [notes or ""] + [str(m.get("remark") or "") for m in invoice_metas]
        for src in remark_sources:
            found_cn = extract_case_number_from_text(src)
            if found_cn:
                payload["case_number"] = found_cn
                inferred_cat = parse_sms_regex(found_cn).get("case_category_guess")
                if inferred_cat:
                    payload["case_category_guess"] = inferred_cat
                break
    if parsed_docs:
        team_lawyer_names = {
            str(n).strip()
            for n in session.exec(select(User.full_name).where(User.is_active == True)).all()  # noqa: E712
            if n
        }
        payload = merge_court_pdf_metadata(
            payload,
            parsed_docs,
            lawyer_names=team_lawyer_names,
        )

    if explicit_case is not None:
        match_res = CaseMatchResult(case=explicit_case, confidence="exact_case_number")
    else:
        extra_parts = [notes]
        for m in invoice_metas:
            extra_parts.append(m.get("remark"))
            extra_parts.append(m.get("buyer_name"))
        extra = " ".join(str(v) for v in extra_parts if v)
        match_res = match_case_with_confidence(session, current_user, payload, extra_text=extra)

    triage = InboxTriageItem(
        sms_id=None,
        owner_user_id=current_user.id,
        matched_case_id=match_res.case.id if match_res.case else None,
        item_type=item_type,
        status=TriageStatus.PENDING,
        extracted_payload=payload,
        downloaded_files=staged_rels,
    )
    session.add(triage)
    for d in pending_docs_to_insert:
        session.add(d)
    session.flush()

    evaluate_and_apply_auto_triage(
        session,
        owner=current_user,
        triage=triage,
        match_res=match_res,
        allow_auto_archive=auto_archive,
    )
    session.commit()
    session.refresh(triage)
    return _serialize_triage_items(session, [triage])[0]


@router.post("/{triage_id}/retry-fetch", response_model=InboxTriageRead)
async def retry_fetch_triage_item(
    triage_id: int,
    payload: RetryFetchRequest,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> InboxTriageRead:
    item = _get_accessible_triage_or_404(session, current_user, triage_id)
    if item.status in (TriageStatus.CONFIRMED, TriageStatus.IGNORED):
        raise HTTPException(status_code=409, detail="Triage item already finalized")

    if payload.extraction_code:
        locked = session.exec(
            select(InboxTriageItem)
            .where(InboxTriageItem.id == triage_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()
        item = check_triage_access(session, current_user, locked)
        if item.status in (TriageStatus.CONFIRMED, TriageStatus.IGNORED):
            raise HTTPException(status_code=409, detail="Triage item already finalized")
        updated_payload = dict(item.extracted_payload or {})
        updated_payload["extraction_code"] = payload.extraction_code.strip()
        item.extracted_payload = updated_payload
        session.add(item)
        session.commit()
    else:
        # Release request DB transaction before slow external fetch/OCR
        session.rollback()

    try:
        await enrich_and_fetch_triage_item(
            triage_id,
            phone_last4_override=payload.phone_last4,
            id_card_last4_override=payload.id_card_last4,
            confirm_sign=payload.confirm_sign,
            run_fetch=True,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Unexpected error in retry_fetch_triage_item(%s)", triage_id)
        session.rollback()
        locked_err = session.exec(
            select(InboxTriageItem)
            .where(InboxTriageItem.id == triage_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).first()
        if locked_err is not None and locked_err.status not in (
            TriageStatus.CONFIRMED,
            TriageStatus.IGNORED,
        ):
            locked_err.status = TriageStatus.MANUAL_FETCH_REQUIRED
            locked_err.error_or_manual_reason = f"自动抓取或解析异常：{str(exc)[:180]}"
            session.add(locked_err)
            session.commit()

    session.expire_all()
    refreshed = _get_accessible_triage_or_404(session, current_user, triage_id)
    return _serialize_triage_items(session, [refreshed])[0]


@router.get("/{triage_id}/files/download")
def download_staged_triage_file(
    triage_id: int,
    rel_path: str = Query(..., description="Relative path inside this triage item's downloaded_files"),
    inline: bool = Query(default=False),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> FileResponse:
    """Preview or download a staged/archived file attached to a triage item."""
    item = _get_accessible_triage_or_404(session, current_user, triage_id)
    normalized_rel = rel_path.lstrip("/")
    if normalized_rel not in list(item.downloaded_files or []):
        raise HTTPException(status_code=403, detail="Requested file does not belong to this triage item")
    try:
        resolved = file_bridge.resolve_safe_path(normalized_rel, must_exist=True)
    except (file_bridge.PathSecurityError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail="File not found") from exc
    if not resolved.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(
        path=Path(resolved),
        filename=resolved.name,
        content_disposition_type="inline" if inline else "attachment",
    )


@router.post("/{triage_id}/confirm", response_model=InboxConfirmResponse)
def confirm_triage_item(
    triage_id: int,
    payload: InboxConfirmRequest,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> InboxConfirmResponse:
    """Atomically confirm a triage item: create/link Case, move files, insert Event + Deadlines + Schedule."""
    assert current_user.id is not None
    locked = session.exec(
        select(InboxTriageItem)
        .where(InboxTriageItem.id == triage_id)
        .with_for_update()
    ).first()
    item = check_triage_access(session, current_user, locked)
    if item.status == TriageStatus.CONFIRMED:
        raise HTTPException(status_code=409, detail="Triage item already confirmed")

    if payload.file_subfolder and payload.file_subfolder not in file_bridge.STANDARD_CASE_SUBFOLDERS:
        raise HTTPException(status_code=400, detail=f"Invalid file_subfolder: {payload.file_subfolder}")
    ch = payload.create_hearing
    if ch is not None:
        st_chk = ch.start_time.replace(tzinfo=timezone.utc) if ch.start_time.tzinfo is None else ch.start_time
        en_chk = ch.end_time.replace(tzinfo=timezone.utc) if ch.end_time.tzinfo is None else ch.end_time
        if en_chk <= st_chk:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="create_hearing.end_time must be after start_time",
            )

    now = utcnow()
    created_case = False
    new_case_folder_to_create: Optional[str] = None

    try:
        if payload.case_id is not None:
            target_case = check_case_access(session.get(Case, payload.case_id), current_user, session)
            if (
                target_case.visibility == CaseVisibility.PRIVATE
                and item.owner_user_id != current_user.id
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Cannot move another user's triage item into a private case",
                )
        elif payload.create_case is not None:
            cc = payload.create_case
            if (
                cc.visibility == CaseVisibility.PRIVATE
                and item.owner_user_id != current_user.id
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Cannot move another user's triage item into a private case",
                )
            resolved_crime_type: Optional[str] = None
            if cc.case_category == CaseCategory.CRIMINAL:
                raw_crime_type = clean_optional_str(cc.crime_type) or ALLOWED_CRIME_TYPES[0]
                if raw_crime_type not in ALLOWED_CRIME_TYPES:
                    raise HTTPException(
                        status_code=400,
                        detail=f"crime_type must be one of: {', '.join(ALLOWED_CRIME_TYPES)}",
                    )
                resolved_crime_type = raw_crime_type
            resolved_charge_name = (cc.charge_name or "").strip() or None
            inferred_subtype = cc.procedure_subtype or infer_procedure_subtype_from_case_number(
                cc.case_category, cc.case_number
            )
            subtype, stage = resolve_default_subtype_and_stage(
                cc.case_category, inferred_subtype, cc.current_stage
            )
            existing_paths = {p for p in session.exec(select(Case.folder_rel_path)).all() if p}
            folder_rel_path = file_bridge.build_case_folder_rel_path(
                case_number=cc.case_number,
                client_name=cc.client_name,
                case_title=cc.case_title,
                existing_paths=existing_paths,
            )
            new_case_folder_to_create = folder_rel_path

            extracted_judge, extracted_phone = extract_judge_info_from_payload(
                item.extracted_payload
            )
            target_case = Case(
                case_title=cc.case_title.strip(),
                case_number=cc.case_number.strip() if cc.case_number else None,
                case_category=cc.case_category,
                procedure_subtype=subtype,
                current_stage=stage,
                stage_entered_at=now,
                visibility=cc.visibility,
                owner_id=current_user.id,
                client_name=cc.client_name.strip(),
                opponent_name=(
                    (cc.opponent_name or "").strip()
                    or str((item.extracted_payload or {}).get("opponent_name") or "").strip()
                    or None
                ),
                handling_agency=cc.handling_agency,
                judge_or_officer_name=extracted_judge,
                judge_or_officer_phone=extracted_phone,
                crime_type=resolved_crime_type,
                charge_name=resolved_charge_name,
                folder_rel_path=folder_rel_path,
                created_at=now,
                updated_at=now,
            )
            session.add(target_case)
            session.flush()
            session.add(
                CaseMember(
                    case_id=target_case.id,  # type: ignore[arg-type]
                    user_id=current_user.id,
                    role_in_case=CaseMemberRole.LEAD,
                )
            )
            created_case = True
        else:
            raise HTTPException(
                status_code=400,
                detail="Must specify either case_id or create_case when confirming triage item",
            )

        if ch is not None:
            try:
                res = apply_triage_to_case(
                    session,
                    item=item,
                    actor_user=current_user,
                    target_case=target_case,
                    file_subfolder=payload.file_subfolder,
                    event_type=payload.event_type,
                    event_date=payload.event_date,
                    service_method=payload.service_method,
                    authority_specified_days=payload.authority_specified_days,
                    event_notes=payload.event_notes,
                    new_stage=payload.new_stage,
                    auto_advance_stage=True,
                    hearing_category=ch.category,
                    hearing_title=ch.title,
                    hearing_start=ch.start_time,
                    hearing_end=ch.end_time,
                    hearing_location=ch.location,
                    hearing_risk_level=ch.risk_level,
                    auto_archived=False,
                    created_case=created_case,
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="create_hearing.end_time must be after start_time",
                ) from exc
        else:
            res = apply_triage_to_case(
                session,
                item=item,
                actor_user=current_user,
                target_case=target_case,
                file_subfolder=payload.file_subfolder,
                event_type=payload.event_type,
                event_date=payload.event_date,
                service_method=payload.service_method,
                authority_specified_days=payload.authority_specified_days,
                event_notes=payload.event_notes,
                new_stage=payload.new_stage,
                auto_advance_stage=True,
                auto_archived=False,
                created_case=created_case,
            )
        if new_case_folder_to_create:
            file_bridge.ensure_case_directories(new_case_folder_to_create)
        session.commit()
    except HTTPException:
        session.rollback()
        if new_case_folder_to_create and not file_bridge.release_empty_reserved_folder(
            new_case_folder_to_create
        ):
            file_bridge.remove_empty_case_directory(new_case_folder_to_create)
        raise
    except Exception as exc:
        session.rollback()
        if new_case_folder_to_create and not file_bridge.release_empty_reserved_folder(
            new_case_folder_to_create
        ):
            file_bridge.remove_empty_case_directory(new_case_folder_to_create)
        raise HTTPException(status_code=500, detail=f"Inbox confirmation failed: {exc}") from exc

    session.refresh(item)
    return InboxConfirmResponse(
        triage_item=_serialize_triage_items(session, [item])[0],
        case_id=res.case_id,
        created_case=created_case,
        created_event_id=res.created_event_id,
        generated_deadline_count=res.generated_deadline_count,
        created_schedule_id=res.created_schedule_id,
        archived_documents=res.archived_documents,
    )


@router.post("/{triage_id}/reopen", response_model=InboxTriageRead)
def reopen_triage_endpoint(
    triage_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> InboxTriageRead:
    """Undo an auto-archived or confirmed item back to PENDING so it can be re-assigned."""
    locked = session.exec(
        select(InboxTriageItem)
        .where(InboxTriageItem.id == triage_id)
        .with_for_update()
    ).first()
    item = check_triage_access(session, current_user, locked)
    if item.status == TriageStatus.IGNORED:
        extracted = dict(item.extracted_payload or {})
        extracted["action_epoch"] = int(extracted.get("action_epoch") or 0) + 1
        item.extracted_payload = extracted
        item.status = TriageStatus.PENDING
        item.error_or_manual_reason = None
        session.add(item)
        session.commit()
        session.refresh(item)
        return _serialize_triage_items(session, [item])[0]
    if item.status != TriageStatus.CONFIRMED:
        raise HTTPException(status_code=409, detail="Only confirmed, auto-archived, or ignored items can be reopened")
    if item.matched_case_id is not None:
        check_case_access(
            session.get(Case, item.matched_case_id),
            current_user,
            session,
            require_manage=True,
        )
    reopen_triage_item(session, item=item, actor_user=current_user)
    session.commit()
    session.refresh(item)
    return _serialize_triage_items(session, [item])[0]


def _cleanup_orphan_unclaimed_docs(session: Session, item: InboxTriageItem) -> None:
    if item.item_type != "invoice_archive":
        return
    for rel in list(item.downloaded_files or []):
        doc = session.exec(
            select(Document).where(
                Document.rel_file_path == rel,
                Document.case_id == None,  # noqa: E711
            )
        ).first()
        if doc is not None:
            session.delete(doc)


@router.post("/{triage_id}/ignore", response_model=InboxTriageRead)
def ignore_triage_item(
    triage_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> InboxTriageRead:
    assert current_user.id is not None
    locked = session.exec(
        select(InboxTriageItem)
        .where(InboxTriageItem.id == triage_id)
        .with_for_update()
    ).first()
    item = check_triage_access(session, current_user, locked)
    if item.status == TriageStatus.CONFIRMED:
        raise HTTPException(status_code=409, detail="Cannot ignore an already confirmed triage item")

    mark_triage_ignored(session, item=item, actor_user=current_user, source="inbox")
    session.commit()
    session.refresh(item)
    return _serialize_triage_items(session, [item])[0]


@router.post("/batch-ignore", response_model=BatchIgnoreResponse)
def batch_ignore_triage_items(
    payload: BatchIgnoreRequest,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> BatchIgnoreResponse:
    """Ignore multiple pending/manual triage items in one action."""
    assert current_user.id is not None
    ignored_ids: list[int] = []
    for tid in sorted(set(payload.triage_ids)):
        locked = session.exec(
            select(InboxTriageItem)
            .where(InboxTriageItem.id == tid)
            .with_for_update()
        ).first()
        try:
            item = check_triage_access(session, current_user, locked)
        except HTTPException:
            continue
        if item.status in (TriageStatus.CONFIRMED, TriageStatus.IGNORED):
            continue
        _cleanup_orphan_unclaimed_docs(session, item)
        item.status = TriageStatus.IGNORED
        session.add(item)
        record_audit_log(
            session,
            actor_user_id=current_user.id,
            action=AuditAction.INBOX_IGNORE,
            entity_type="inbox_triage_item",
            entity_id=item.id,
            case_id=item.matched_case_id,
            detail={"item_type": item.item_type, "batch": True},
        )
        if item.id is not None:
            ignored_ids.append(item.id)
    session.commit()
    return BatchIgnoreResponse(ignored_count=len(ignored_ids), ignored_ids=ignored_ids)


def _parse_adopt_datetime_utc(raw: str) -> datetime:
    text = (raw or "").strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.astimezone(timezone.utc)


def _db_dt_to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _mark_ai_action_adopted(
    item: InboxTriageItem,
    adopted_key: str,
) -> None:
    extracted = dict(item.extracted_payload or {})
    raw_ai = dict(extracted.get("ai_enrichment") or {})
    adopted = [str(x) for x in (raw_ai.get("adopted_actions") or []) if x]
    if adopted_key not in adopted:
        adopted.append(adopted_key)
    raw_ai["adopted_actions"] = adopted
    extracted["ai_enrichment"] = raw_ai
    item.extracted_payload = extracted
    return None


@router.post("/{triage_id}/adopt-ai", response_model=InboxAdoptAiResponse)
def adopt_inbox_ai_suggestion(
    triage_id: int,
    payload: InboxAdoptAiRequest,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> InboxAdoptAiResponse:
    """One-click adoption of proactive AI suggestions on an inbox triage item.

    Supported actions:
    - apply_fields: merge suggested_fields into extracted_payload without wiping existing fields
    - select_candidate_case: bind a candidate case (and optionally archive via apply_triage_to_case)
    - apply_reschedule: update matched ScheduleItem start/end/location (enforcing calendar RBAC)
    - create_custom_deadline: deterministically calculate & create rule_code='CUSTOM' Deadline
      without ever overwriting existing is_manual_override=True deadlines
    """
    assert current_user.id is not None
    locked = session.exec(
        select(InboxTriageItem)
        .where(InboxTriageItem.id == triage_id)
        .with_for_update()
    ).first()
    item = check_triage_access(session, current_user, locked)

    enrichment = parse_ai_enrichment(item.extracted_payload)
    if enrichment is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="该收件箱条目暂无可采纳的智能补全建议",
        )

    adopted_set = set(enrichment.adopted_actions or [])

    if payload.action == "apply_fields":
        adopted_key = "apply_fields"
        if adopted_key in adopted_set:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="补全字段已采纳，请勿重复操作")
        if item.status == TriageStatus.CONFIRMED:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该条目已确认归档，无法再合并补全字段")
        suggested = dict(enrichment.suggested_fields or {})
        if not suggested:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="暂无可采纳的补全字段")

        extracted = dict(item.extracted_payload or {})
        applied: dict[str, Any] = {}
        allowed_merge_keys = {
            "case_number",
            "doc_title_hint",
            "hearing_time",
            "hearing_location",
            "court_name",
            "client_hint",
            "opponent_name",
            "judge_name",
            "judge_phone",
        }
        for key, val in suggested.items():
            if key not in allowed_merge_keys or val in (None, "", []):
                continue
            if not extracted.get(key):
                extracted[key] = val
                applied[key] = val
            if key == "court_name" and not extracted.get("agency"):
                extracted["agency"] = val
                applied["agency"] = val

        item.extracted_payload = extracted
        _mark_ai_action_adopted(item, adopted_key)
        session.add(item)
        record_audit_log(
            session,
            actor_user_id=current_user.id,
            action="inbox.adopt_ai",
            entity_type="inbox_triage_item",
            entity_id=item.id,
            case_id=item.matched_case_id,
            detail={"action": "apply_fields", "applied_fields": applied},
        )
        session.commit()
        session.refresh(item)
        return InboxAdoptAiResponse(
            action="apply_fields",
            adopted_key=adopted_key,
            triage_item=_serialize_triage_items(session, [item], viewer=current_user)[0],
            message=f"已采纳 {len(applied)} 项补全字段" if applied else "相关字段已存在，已标记为已采纳",
            applied_fields=applied,
        )

    if payload.action == "select_candidate_case":
        if item.status == TriageStatus.CONFIRMED:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该条目已确认归档")
        candidate_id = payload.case_id
        if candidate_id is None:
            if not enrichment.candidate_cases:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="暂无推荐候选案件")
            candidate_id = enrichment.candidate_cases[0].case_id

        adopted_key = f"select_candidate_case:{candidate_id}"
        if adopted_key in adopted_set and (not payload.confirm_archive or item.status == TriageStatus.CONFIRMED):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="已采纳该候选案件，请勿重复操作")

        target_case = check_case_access(session.get(Case, candidate_id), current_user, session)
        assert target_case.id is not None
        if target_case.visibility == CaseVisibility.PRIVATE and item.owner_user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="禁止将他人的收件箱条目归入私密案件",
            )

        archived = False
        if payload.confirm_archive:
            kwargs = build_confirm_kwargs_from_triage(item, target_case)
            apply_triage_to_case(
                session,
                item=item,
                actor_user=current_user,
                target_case=target_case,
                auto_archived=False,
                **kwargs,
            )
            archived = True
        else:
            item.matched_case_id = target_case.id

        _mark_ai_action_adopted(item, adopted_key)
        session.add(item)
        record_audit_log(
            session,
            actor_user_id=current_user.id,
            action="inbox.adopt_ai",
            entity_type="inbox_triage_item",
            entity_id=item.id,
            case_id=target_case.id,
            detail={
                "action": "select_candidate_case",
                "case_id": target_case.id,
                "confirm_archive": payload.confirm_archive,
            },
        )
        session.commit()
        session.refresh(item)
        return InboxAdoptAiResponse(
            action="select_candidate_case",
            adopted_key=adopted_key,
            triage_item=_serialize_triage_items(session, [item], viewer=current_user)[0],
            message=(
                f"已归档至案件《{target_case.case_title}》"
                if archived
                else f"已关联候选案件《{target_case.case_title}》"
            ),
            case_id=target_case.id,
            archived=archived,
        )

    if payload.action == "apply_reschedule":
        hint = enrichment.reschedule_hint
        if hint is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="暂无可采纳的改期建议")
        sid = payload.schedule_id or hint.schedule_id
        if sid is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="未匹配到需要更新的具体日程，请指定日程")

        adopted_key = f"apply_reschedule:{sid}"
        if adopted_key in adopted_set:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该改期建议已采纳，请勿重复更新")

        sched = session.get(ScheduleItem, sid)
        if sched is None or sched.id is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="目标日程不存在")
        if sched.case_id is not None:
            check_case_access(session.get(Case, sched.case_id), current_user, session)
        elif sched.owner_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="无权修改他人的私人日程",
            )

        try:
            new_start_utc = _parse_adopt_datetime_utc(hint.new_start_time)
            if hint.new_end_time:
                new_end_utc = _parse_adopt_datetime_utc(hint.new_end_time)
            else:
                orig_dur = _db_dt_to_utc(sched.end_time) - _db_dt_to_utc(sched.start_time)
                new_end_utc = new_start_utc + max(orig_dur, timedelta(minutes=30))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"改期时间格式无效：{exc}") from exc

        if new_end_utc <= new_start_utc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="改期结束时间必须晚于开始时间")

        old_start_iso = _db_dt_to_utc(sched.start_time).isoformat()
        old_loc = sched.location
        sched.start_time = new_start_utc
        sched.end_time = new_end_utc
        if hint.new_location:
            sched.location = hint.new_location.strip()
        session.add(sched)

        _mark_ai_action_adopted(item, adopted_key)
        session.add(item)
        record_audit_log(
            session,
            actor_user_id=current_user.id,
            action=AuditAction.SCHEDULE_UPDATE,
            entity_type="schedule_item",
            entity_id=sched.id,
            case_id=sched.case_id,
            detail={
                "source": "inbox_adopt_ai",
                "triage_id": item.id,
                "old_start_time": old_start_iso,
                "new_start_time": new_start_utc.isoformat(),
                "old_location": old_loc,
                "new_location": sched.location,
            },
        )
        session.commit()
        session.refresh(item)
        return InboxAdoptAiResponse(
            action="apply_reschedule",
            adopted_key=adopted_key,
            triage_item=_serialize_triage_items(session, [item], viewer=current_user)[0],
            message=f"已更新日程《{sched.title}》的时间与地点",
            updated_schedule_id=sched.id,
        )

    # payload.action == "create_custom_deadline"
    hints = enrichment.custom_deadline_hints or []
    idx = int(payload.hint_index)
    if idx < 0 or idx >= len(hints):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="指定的自定义期限建议不存在")

    adopted_key = f"create_custom_deadline:{idx}"
    if adopted_key in adopted_set:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该期限建议已录入，请勿重复创建")

    dl_hint = hints[idx]
    target_cid = payload.target_case_id or item.matched_case_id
    if target_cid is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请先关联目标案件后再录入期限",
        )
    target_case = check_case_access(session.get(Case, target_cid), current_user, session)
    assert target_case.id is not None

    # Re-verify deterministically via deadline_engine (Iron Rule #1: zero LLM arithmetic)
    roll_mode = HolidayRollMode(dl_hint.holiday_roll_mode)
    risk_level = RiskLevel(dl_hint.risk_level)
    try:
        if dl_hint.duration_days is not None and dl_hint.duration_days >= 0:
            base_d = date.fromisoformat(dl_hint.base_date[:10])
            calc = calculate_due_date(
                event_date=base_d,
                duration_value=dl_hint.duration_days,
                duration_unit="days",
                holiday_roll_mode=roll_mode,
            )
        else:
            explicit_d = date.fromisoformat(dl_hint.due_date[:10])
            calc = calculate_due_date(
                event_date=explicit_d,
                duration_value=0,
                duration_unit="days",
                holiday_roll_mode=roll_mode,
            )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"期限基准日期格式无效：{exc}") from exc

    # Iron Rule: NEVER overwrite any existing is_manual_override=True deadline
    clean_title = dl_hint.title.strip() or "自定义期限"
    existing_manual = session.exec(
        select(Deadline).where(
            Deadline.case_id == target_case.id,
            Deadline.title == clean_title,
            Deadline.is_manual_override == True,  # noqa: E712
            Deadline.is_completed == False,  # noqa: E712
        )
    ).first()
    if existing_manual is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该案件已存在同名人工锁定未办结期限，禁止覆盖，请在案件详情中人工核对",
        )

    dl = Deadline(
        case_id=target_case.id,
        source_event_id=None,
        rule_code="CUSTOM",
        title=clean_title,
        legal_basis=dl_hint.evidence_quote[:300] if dl_hint.evidence_quote else None,
        base_date=calc.base_date,
        raw_due_date=calc.raw_due_date,
        due_date=calc.due_date,
        holiday_roll_mode=roll_mode,
        roll_reason=calc.roll_reason,
        risk_level=risk_level,
        is_manual_override=True,
        override_by=current_user.id,
        override_at=utcnow(),
        override_reason=dl_hint.evidence_quote[:300] if dl_hint.evidence_quote else "收件箱智能补全一键录入",
        is_completed=False,
        notify_target_type=NotifyTargetType.CASE_TEAM,
        custom_notify_user_ids=[],
        reminder_offsets_days=list(current_user.default_deadline_offsets_days or [7, 3, 1, 0]),
        reminder_rules=[],
        personal_custom_alerts=[],
    )
    session.add(dl)
    session.flush()

    _mark_ai_action_adopted(item, adopted_key)
    session.add(item)
    record_audit_log(
        session,
        actor_user_id=current_user.id,
        action=AuditAction.DEADLINE_CREATE,
        entity_type="deadline",
        entity_id=dl.id,
        case_id=target_case.id,
        detail={
            "source": "inbox_adopt_ai",
            "triage_id": item.id,
            "title": dl.title,
            "due_date": dl.due_date.isoformat(),
            "rule_code": "CUSTOM",
        },
    )
    session.commit()
    session.refresh(item)
    return InboxAdoptAiResponse(
        action="create_custom_deadline",
        adopted_key=adopted_key,
        triage_item=_serialize_triage_items(session, [item], viewer=current_user)[0],
        message=f"已录入自定义期限《{dl.title}》（到期日 {dl.due_date.isoformat()}）",
        case_id=target_case.id,
        created_deadline_id=dl.id,
    )
