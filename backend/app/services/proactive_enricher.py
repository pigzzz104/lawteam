"""Single-shot proactive LLM enrichment for InboxTriageItem.

Runs strictly outside DB transactions (invoked from triage_pipeline._run_enrich_io),
gated by `is_proactive_enabled(session)` and an active configured default model.

Iron Rules enforced here:
- Zero LLM deadline arithmetic: every custom deadline's final due_date and holiday roll
  explanation is computed deterministically by `deadline_engine.calculate_due_date`.
- Strict PRIVATE isolation: candidate cases and schedules are pre-filtered AND post-validated
  against the triggering user's accessible cases (`get_accessible_case_ids_filter`).
- Never overwrites high-confidence regex fields in `extracted_payload`; suggestions are
  stored exclusively under `extracted_payload["ai_enrichment"]` for user review / adoption.
- Never auto-archives without an exact deterministic case number.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlmodel import Session, col, select

from app.agent.config_service import is_proactive_enabled, resolve_model
from app.agent.gateway import AgentLLMGateway
from app.agent.schemas import ResolvedModel, UnifiedMessage
from app.core.security import get_accessible_case_ids_filter
from app.models.entities import (
    Case,
    HolidayRollMode,
    RiskLevel,
    ScheduleItem,
    User,
    utcnow,
)
from app.services.deadline_engine import calculate_due_date
from app.services.file_bridge import STANDARD_CASE_SUBFOLDERS

logger = logging.getLogger(__name__)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_PROACTIVE_TIMEOUT_SECONDS: float = 25.0

_VALID_FOLDERS = frozenset(STANDARD_CASE_SUBFOLDERS)
_SUGGESTED_FIELD_KEYS = (
    "case_number",
    "doc_title_hint",
    "hearing_time",
    "hearing_location",
    "court_name",
    "client_hint",
    "opponent_name",
    "judge_name",
    "judge_phone",
)


# ---------------------------------------------------------------------------
# Public Structured Contract for extracted_payload["ai_enrichment"]
# ---------------------------------------------------------------------------
class MultiDocHint(BaseModel):
    doc_title: str
    doc_type: str = ""
    suggested_folder: str = "01_司法与程序文书"
    summary: str = ""


class CandidateCaseHint(BaseModel):
    case_id: int
    case_title: str
    case_number: Optional[str] = None
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str = ""


class RescheduleHint(BaseModel):
    schedule_id: Optional[int] = None
    case_id: Optional[int] = None
    title: str = "开庭/会议日程"
    old_start_time: Optional[str] = None
    old_end_time: Optional[str] = None
    old_location: Optional[str] = None
    new_start_time: str
    new_end_time: Optional[str] = None
    new_location: Optional[str] = None
    reason: str = ""
    evidence_quote: Optional[str] = None


class CustomDeadlineHint(BaseModel):
    title: str
    base_date: str
    duration_days: Optional[int] = None
    holiday_roll_mode: Literal["roll_workday", "no_roll_custody", "calendar_exact"] = "roll_workday"
    raw_due_date: str
    due_date: str
    roll_reason: Optional[str] = None
    risk_level: Literal["critical", "high", "normal", "low"] = "high"
    evidence_quote: str = ""


class InboxAiEnrichment(BaseModel):
    status: Literal["completed"] = "completed"
    model_id: str = ""
    enriched_at: str = ""
    summary: str = ""
    suggested_fields: dict[str, Any] = Field(default_factory=dict)
    multi_doc_hints: list[MultiDocHint] = Field(default_factory=list)
    candidate_cases: list[CandidateCaseHint] = Field(default_factory=list)
    reschedule_hint: Optional[RescheduleHint] = None
    custom_deadline_hints: list[CustomDeadlineHint] = Field(default_factory=list)
    adopted_actions: list[str] = Field(default_factory=list)


def parse_ai_enrichment(payload: Optional[dict[str, Any]]) -> Optional[InboxAiEnrichment]:
    """Safely parse `extracted_payload['ai_enrichment']` into a typed model."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("ai_enrichment")
    if not isinstance(raw, dict):
        return None
    try:
        parsed = InboxAiEnrichment.model_validate(raw)
        if "parties" in parsed.suggested_fields:
            parsed.suggested_fields = {
                k: v for k, v in parsed.suggested_fields.items() if k != "parties"
            }
        return parsed
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Pre-loaded Read-Only Context (loaded before releasing DB connection)
# ---------------------------------------------------------------------------
@dataclass
class ProactiveEnrichContext:
    enabled: bool = False
    resolved_model: Optional[ResolvedModel] = None
    visible_cases: list[dict[str, Any]] = field(default_factory=list)
    visible_schedules: list[dict[str, Any]] = field(default_factory=list)
    team_lawyer_names: list[str] = field(default_factory=list)


def _db_dt_to_shanghai_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(SHANGHAI_TZ).isoformat()


def load_proactive_context(session: Session, owner: User) -> ProactiveEnrichContext:
    """Load switch state, default model, and owner-visible cases/schedules with zero PRIVATE leaks."""
    if not is_proactive_enabled(session):
        return ProactiveEnrichContext(enabled=False)

    resolved = resolve_model(session)
    if resolved is None or not resolved.api_key:
        return ProactiveEnrichContext(enabled=False)

    accessible_ids = get_accessible_case_ids_filter(owner, session)
    visible_cases: list[dict[str, Any]] = []
    visible_schedules: list[dict[str, Any]] = []

    if accessible_ids:
        cases = list(
            session.exec(
                select(Case)
                .where(col(Case.id).in_(accessible_ids))
                .where(Case.is_archived == False)  # noqa: E712
                .order_by(col(Case.updated_at).desc(), col(Case.id).desc())
                .limit(40)
            ).all()
        )
        active_case_ids: list[int] = []
        for c in cases:
            if c.id is None:
                continue
            active_case_ids.append(c.id)
            visible_cases.append(
                {
                    "case_id": c.id,
                    "case_title": c.case_title,
                    "case_number": c.case_number,
                    "client_name": c.client_name,
                    "opponent_name": c.opponent_name,
                    "handling_agency": c.handling_agency,
                    "current_stage": c.current_stage,
                }
            )

        if active_case_ids:
            cutoff = utcnow() - timedelta(days=30)
            scheds = list(
                session.exec(
                    select(ScheduleItem)
                    .where(col(ScheduleItem.case_id).in_(active_case_ids))
                    .where(ScheduleItem.is_completed == False)  # noqa: E712
                    .where(ScheduleItem.end_time >= cutoff)
                    .order_by(col(ScheduleItem.start_time))
                    .limit(40)
                ).all()
            )
            for s in scheds:
                if s.id is None:
                    continue
                visible_schedules.append(
                    {
                        "schedule_id": s.id,
                        "case_id": s.case_id,
                        "title": s.title,
                        "start_time": _db_dt_to_shanghai_iso(s.start_time),
                        "end_time": _db_dt_to_shanghai_iso(s.end_time),
                        "location": s.location,
                    }
                )

    team_lawyer_names = [
        str(n).strip()
        for n in session.exec(select(User.full_name).where(User.is_active == True)).all()  # noqa: E712
        if n and len(str(n).strip()) >= 2
    ]

    return ProactiveEnrichContext(
        enabled=True,
        resolved_model=resolved,
        visible_cases=visible_cases,
        visible_schedules=visible_schedules,
        team_lawyer_names=team_lawyer_names,
    )


# ---------------------------------------------------------------------------
# Deterministic Normalization & Validation Helpers
# ---------------------------------------------------------------------------
def _strip_json_object(raw_text: str) -> Optional[dict[str, Any]]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                return None
        return None


def _normalize_iso_shanghai_datetime(raw: Any) -> Optional[str]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00").replace(" ", "T")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    else:
        dt = dt.astimezone(SHANGHAI_TZ)
    return dt.isoformat()


def _parse_iso_date(raw: Any) -> Optional[date]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


_AGENT_ROLE_TOKEN_RE = re.compile(
    r"(?:律师|诉讼代理人|委托代理人|法定代理人|代理人|辩护人|法官|审判员|审判长|书记员|执行员)"
)
_AGENT_SMS_CONTEXT_RE = re.compile(r"作为(?:本案)?(?:委托)?(?:诉讼)?代理人|作为(?:本案)?辩护人|代理律师")


def _collect_excluded_agent_names(
    existing_payload: dict[str, Any],
    parsed_docs: list[dict[str, Any]],
    team_lawyer_names: list[str],
    sms_content: str,
) -> set[str]:
    excluded: set[str] = set()
    for name in team_lawyer_names:
        norm = re.sub(r"\s+", "", str(name)).strip()
        if len(norm) >= 2:
            excluded.add(norm)
    for doc in parsed_docs:
        if not isinstance(doc, dict):
            continue
        for party in doc.get("party_agents") or []:
            if not isinstance(party, dict):
                continue
            for agent in party.get("agents") or []:
                norm = re.sub(r"\s+", "", str(agent)).strip()
                if len(norm) >= 2:
                    excluded.add(norm)
    recipient = str(existing_payload.get("sms_recipient_name") or "").strip()
    if recipient and (
        existing_payload.get("sms_recipient_is_agent")
        or _AGENT_SMS_CONTEXT_RE.search(sms_content or "")
    ):
        excluded.add(re.sub(r"\s+", "", recipient))
    return excluded


def _sanitize_party_suggestion(
    raw_value: str,
    *,
    excluded_agents: set[str],
    other_side_norm: str = "",
) -> Optional[str]:
    """Strip lawyers/agents/role annotations so only real client or counterparty names remain."""
    kept: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[;；、,，/\n]+", raw_value):
        token = part.strip()
        if not token:
            continue
        if _AGENT_ROLE_TOKEN_RE.search(token):
            continue
        cleaned = re.sub(r"[（(][^）)]*(?:代理|律师|辩护)[^）)]*[）)]", "", token).strip()
        norm = re.sub(r"\s+", "", cleaned)
        if len(norm) < 2 or norm in excluded_agents:
            continue
        if other_side_norm and (norm == other_side_norm or norm in other_side_norm or other_side_norm in norm):
            continue
        if norm not in seen:
            seen.add(norm)
            kept.append(cleaned)
    if not kept:
        return None
    return "、".join(kept[:2])[:120]


def _sanitize_suggested_fields(
    raw_fields: Any,
    existing_payload: dict[str, Any],
    *,
    excluded_agents: Optional[set[str]] = None,
) -> dict[str, Any]:
    """Keep ONLY fields missing from existing_payload; never overwrite regex facts or admit lawyers as parties."""
    if not isinstance(raw_fields, dict):
        return {}

    agent_blocklist = excluded_agents or set()
    existing_client = str(
        existing_payload.get("client_hint") or existing_payload.get("client_name_guess") or ""
    ).strip()
    existing_opponent = str(existing_payload.get("opponent_name") or "").strip()
    existing_client_norm = re.sub(r"\s+", "", existing_client)
    existing_opponent_norm = re.sub(r"\s+", "", existing_opponent)

    cleaned: dict[str, Any] = {}
    for key in _SUGGESTED_FIELD_KEYS:
        if existing_payload.get(key):
            continue
        if key == "client_hint" and existing_client:
            continue
        if key == "court_name" and existing_payload.get("agency"):
            continue
        val = raw_fields.get(key)
        if val is None:
            continue
        if key == "hearing_time":
            iso_val = _normalize_iso_shanghai_datetime(val)
            if iso_val:
                cleaned[key] = iso_val
        elif key == "client_hint":
            sanitized = _sanitize_party_suggestion(
                str(val).strip(),
                excluded_agents=agent_blocklist,
                other_side_norm=existing_opponent_norm,
            )
            if sanitized:
                cleaned[key] = sanitized
        elif key == "opponent_name":
            sanitized = _sanitize_party_suggestion(
                str(val).strip(),
                excluded_agents=agent_blocklist,
                other_side_norm=existing_client_norm or re.sub(r"\s+", "", str(cleaned.get("client_hint") or "")),
            )
            if sanitized:
                cleaned[key] = sanitized
        else:
            s = str(val).strip()
            if s:
                cleaned[key] = s[:200]

    return cleaned


def _sanitize_multi_doc_hints(raw_docs: Any, *, item_type: str) -> list[MultiDocHint]:
    if not isinstance(raw_docs, list):
        return []
    default_folder = (
        "05_财务与发票" if item_type == "invoice_archive" else "01_司法与程序文书"
    )
    hints: list[MultiDocHint] = []
    for item in raw_docs[:10]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("doc_title") or "").strip()[:120]
        if not title:
            continue
        folder = str(item.get("suggested_folder") or "").strip()
        if folder not in _VALID_FOLDERS:
            folder = default_folder
        hints.append(
            MultiDocHint(
                doc_title=title,
                doc_type=str(item.get("doc_type") or "").strip()[:60],
                suggested_folder=folder,
                summary=str(item.get("summary") or "").strip()[:160],
            )
        )
    return hints


def _sanitize_candidate_cases(
    raw_candidates: Any,
    visible_cases: list[dict[str, Any]],
) -> list[CandidateCaseHint]:
    """Post-validate candidates strictly against owner-visible cases (zero PRIVATE leakage)."""
    if not isinstance(raw_candidates, list) or not visible_cases:
        return []
    visible_map = {int(c["case_id"]): c for c in visible_cases}
    seen_ids: set[int] = set()
    hints: list[CandidateCaseHint] = []

    for item in raw_candidates:
        if not isinstance(item, dict):
            continue
        try:
            cid = int(item.get("case_id"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if cid not in visible_map or cid in seen_ids:
            continue
        seen_ids.add(cid)
        try:
            conf = float(item.get("confidence", 0.5))
        except (TypeError, ValueError):
            conf = 0.5
        conf = max(0.0, min(1.0, round(conf, 2)))
        case_meta = visible_map[cid]
        hints.append(
            CandidateCaseHint(
                case_id=cid,
                case_title=str(case_meta["case_title"]),
                case_number=case_meta.get("case_number"),
                confidence=conf,
                reason=str(item.get("reason") or "当事人信息相近").strip()[:140],
            )
        )

    hints.sort(key=lambda h: h.confidence, reverse=True)
    return hints[:3]


def _sanitize_reschedule_hint(
    raw_hint: Any,
    visible_schedules: list[dict[str, Any]],
    visible_cases: list[dict[str, Any]],
) -> Optional[RescheduleHint]:
    if not isinstance(raw_hint, dict):
        return None
    new_start = _normalize_iso_shanghai_datetime(raw_hint.get("new_start_time"))
    if not new_start:
        return None

    new_end = _normalize_iso_shanghai_datetime(raw_hint.get("new_end_time"))
    if not new_end:
        st_dt = datetime.fromisoformat(new_start)
        new_end = (st_dt + timedelta(minutes=90)).isoformat()

    sched_map = {int(s["schedule_id"]): s for s in visible_schedules}
    visible_case_ids = {int(c["case_id"]) for c in visible_cases}

    matched_sched: Optional[dict[str, Any]] = None
    raw_sid = raw_hint.get("schedule_id")
    if raw_sid is not None:
        try:
            sid_int = int(raw_sid)
            if sid_int in sched_map:
                matched_sched = sched_map[sid_int]
        except (TypeError, ValueError):
            pass

    case_id: Optional[int] = None
    if matched_sched is not None and matched_sched.get("case_id") is not None:
        case_id = int(matched_sched["case_id"])
    elif raw_hint.get("case_id") is not None:
        try:
            cid_int = int(raw_hint["case_id"])
            if cid_int in visible_case_ids:
                case_id = cid_int
        except (TypeError, ValueError):
            pass

    new_loc_raw = raw_hint.get("new_location")
    new_location = str(new_loc_raw).strip()[:200] if new_loc_raw else None
    reason = str(raw_hint.get("reason") or "时间或地点变更").strip()[:160]
    quote_raw = raw_hint.get("evidence_quote")
    evidence_quote = str(quote_raw).strip()[:240] if quote_raw else None

    return RescheduleHint(
        schedule_id=int(matched_sched["schedule_id"]) if matched_sched else None,
        case_id=case_id,
        title=(
            str(matched_sched["title"])
            if matched_sched
            else str(raw_hint.get("title") or "待调整日程").strip()[:120]
        ),
        old_start_time=str(matched_sched["start_time"]) if matched_sched else None,
        old_end_time=str(matched_sched["end_time"]) if matched_sched else None,
        old_location=matched_sched.get("location") if matched_sched else None,
        new_start_time=new_start,
        new_end_time=new_end,
        new_location=new_location,
        reason=reason,
        evidence_quote=evidence_quote,
    )


def _sanitize_custom_deadline_hints(
    raw_deadlines: Any,
    *,
    default_base_date: date,
) -> list[CustomDeadlineHint]:
    """Compute final due_date & roll_reason deterministically via deadline_engine (ZERO LLM math)."""
    if not isinstance(raw_deadlines, list):
        return []

    hints: list[CustomDeadlineHint] = []
    for item in raw_deadlines[:5]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:120]
        if not title:
            continue

        raw_mode = str(item.get("holiday_roll_mode") or "roll_workday").strip()
        try:
            roll_mode = HolidayRollMode(raw_mode)
        except ValueError:
            roll_mode = HolidayRollMode.ROLL_FORWARD_WORKDAY

        raw_risk = str(item.get("risk_level") or "high").strip().lower()
        try:
            risk_level = RiskLevel(raw_risk)
        except ValueError:
            risk_level = RiskLevel.HIGH

        base_d = _parse_iso_date(item.get("base_date"))
        explicit_d = _parse_iso_date(item.get("explicit_due_date"))
        raw_days = item.get("duration_days")
        duration_days: Optional[int] = None
        if raw_days is not None:
            try:
                parsed_days = int(raw_days)
                if 0 < parsed_days <= 3650:
                    duration_days = parsed_days
            except (TypeError, ValueError):
                duration_days = None

        if duration_days is not None:
            eff_base = base_d or default_base_date
            calc = calculate_due_date(
                event_date=eff_base,
                duration_value=duration_days,
                duration_unit="days",
                holiday_roll_mode=roll_mode,
            )
        elif explicit_d is not None:
            calc = calculate_due_date(
                event_date=explicit_d,
                duration_value=0,
                duration_unit="days",
                holiday_roll_mode=roll_mode,
            )
        else:
            # Skip any hint without valid deterministic calculation parameters
            continue

        hints.append(
            CustomDeadlineHint(
                title=title,
                base_date=calc.base_date.isoformat(),
                duration_days=duration_days,
                holiday_roll_mode=roll_mode.value,  # type: ignore[arg-type]
                raw_due_date=calc.raw_due_date.isoformat(),
                due_date=calc.due_date.isoformat(),
                roll_reason=calc.roll_reason,
                risk_level=risk_level.value,  # type: ignore[arg-type]
                evidence_quote=str(item.get("evidence_quote") or "").strip()[:240],
            )
        )

    return hints


# ---------------------------------------------------------------------------
# Prompt Builder & Single-Shot Execution
# ---------------------------------------------------------------------------
def _build_proactive_prompts(
    *,
    item_type: str,
    sms_content: str,
    payload: dict[str, Any],
    parsed_docs: list[dict[str, Any]],
    invoice_meta: Optional[dict[str, Any]],
    visible_cases: list[dict[str, Any]],
    visible_schedules: list[dict[str, Any]],
    known_lawyers_and_agents: list[str],
    today_shanghai: date,
) -> tuple[str, str]:
    folder_list = "、".join(STANDARD_CASE_SUBFOLDERS)
    system_prompt = (
        "你是中国律师团队办案系统的收件箱结构化信息抽取助手。"
        "你只能基于给定的短信、文书信息、发票信息和可见案件/日程列表做单次客观事实抽取，"
        "严禁编造不存在的案号、日期或案件 ID，也绝不要自行推算节假日顺延后的到期日。\n"
        "请严格返回一个合法 JSON 对象（不要包含多余解释），结构如下：\n"
        "{\n"
        '  "summary": "一句简洁自然的中文摘要，不用中圆点拼接（如无补充价值可留空）",\n'
        '  "suggested_fields": {\n'
        '    "case_number": "仅在原提取缺漏时补充",\n'
        '    "doc_title_hint": "文书名称提示",\n'
        '    "hearing_time": "ISO格式如 2026-06-15T09:30:00+08:00",\n'
        '    "hearing_location": "法庭/会议地点",\n'
        '    "court_name": "办案机关名称",\n'
        '    "client_hint": "我方委托人（仅填委托人本人或委托单位，严禁填律师或诉讼代理人）",\n'
        '    "opponent_name": "利益相对方（对方当事人/被申请人/被告等，严禁填律师或代理人）",\n'
        '    "judge_name": "法官/承办法官",\n'
        '    "judge_phone": "联系电话"\n'
        "  },\n"
        '  "multi_doc_hints": [\n'
        f'    {{"doc_title": "子文书标题", "doc_type": "文书类型", "suggested_folder": "仅限:{folder_list}", "summary": "简述"}}\n'
        "  ],\n"
        '  "candidate_cases": [\n'
        '    {"case_id": 123, "confidence": 0.85, "reason": "简短匹配理由"}\n'
        "  ],\n"
        '  "reschedule_hint": null 或 {\n'
        '    "schedule_id": 456,\n'
        '    "case_id": 123,\n'
        '    "title": "开庭日程名称",\n'
        '    "new_start_time": "ISO格式+08:00",\n'
        '    "new_end_time": "ISO格式+08:00或null",\n'
        '    "new_location": "新法庭地点或null",\n'
        '    "reason": "改期说明",\n'
        '    "evidence_quote": "原文依据"\n'
        "  },\n"
        '  "custom_deadline_hints": [\n'
        "    {\n"
        '      "title": "规则外期限名称（如：补充提交质证意见、补交诉讼费、提交书面代理词）",\n'
        '      "base_date": "起算基准日 YYYY-MM-DD（相对天数时必填）",\n'
        '      "duration_days": 5,\n'
        '      "explicit_due_date": "若原文直接指定了某年某月某日前提交则填 YYYY-MM-DD，否则为 null",\n'
        '      "holiday_roll_mode": "roll_workday | no_roll_custody | calendar_exact",\n'
        '      "risk_level": "critical | high | normal | low",\n'
        '      "evidence_quote": "原文摘录"\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "注意：\n"
        "1. 系统只存储和展示「委托人 (client_hint)」和「利益相对方 (opponent_name)」。严禁将任何律师、委托诉讼代理人、辩护人、短信代收律师（如 known_lawyers_and_agents 中的姓名或原文标明“作为本案诉讼代理人”的收件人）填入 client_hint 或 opponent_name；若原文仅出现代理律师而未出现真实委托人，client_hint 必须留空。\n"
        "2. 若 parsed_docs.party_agents 中列出了各方当事人及代理律师，可依据已知代理律师或委托人反推委托人（client_hint）与利益相对方（opponent_name）。\n"
        "3. 仅当存在多份打包文书时填充 multi_doc_hints，否则返回 []。\n"
        "4. candidate_cases 只能从给定可见案件列表中选取 case_id；若已有精确案号已匹配无需盲目推荐。\n"
        "5. 仅当原文明确涉及开庭/谈话/会议改期时填充 reschedule_hint，否则为 null。\n"
        "6. custom_deadline_hints 仅用于常规法定上诉期/答辩期之外的特别期限（如法院要求限期补交材料、缴费、提交代理词/质证意见等），务必保留原文 evidence_quote。"
    )

    # Compact document previews so single-shot prompt stays lean & fast
    doc_snippets: list[dict[str, Any]] = []
    for doc in parsed_docs[:6]:
        if not isinstance(doc, dict):
            continue
        raw_text = str(doc.get("text_preview") or doc.get("text") or doc.get("raw_text") or "")
        doc_snippets.append(
            {
                "file_name": doc.get("file_name") or doc.get("filename"),
                "document_type": doc.get("document_type"),
                "case_number": doc.get("case_number") or doc.get("case_no"),
                "hearing_time": doc.get("hearing_time"),
                "hearing_location": doc.get("hearing_location"),
                "cause_of_action": doc.get("cause_of_action"),
                "summoned_party": doc.get("summoned_party"),
                "party_agents": doc.get("party_agents") or [],
                "judge_name": doc.get("judge_name"),
                "judge_phone": doc.get("judge_phone"),
                "text_excerpt": raw_text[:1200],
            }
        )

    existing_summary = {
        k: payload.get(k)
        for k in (
            *_SUGGESTED_FIELD_KEYS,
            "agency",
            "client_name_guess",
            "event_type_guess",
            "case_category_guess",
        )
        if payload.get(k)
    }

    user_context = {
        "today_shanghai": today_shanghai.isoformat(),
        "item_type": item_type,
        "sms_content": (sms_content or "")[:2000],
        "already_extracted_by_regex": existing_summary,
        "known_lawyers_and_agents": known_lawyers_and_agents,
        "parsed_docs": doc_snippets,
        "invoice_meta": invoice_meta or payload.get("invoice_meta"),
        "visible_cases": visible_cases[:30],
        "visible_schedules": visible_schedules[:30],
    }
    user_prompt = json.dumps(user_context, ensure_ascii=False)
    return system_prompt, user_prompt


async def run_proactive_enrichment(
    *,
    context: ProactiveEnrichContext,
    item_type: str,
    sms_content: str,
    payload: dict[str, Any],
    parsed_docs: Optional[list[dict[str, Any]]] = None,
    invoice_meta: Optional[dict[str, Any]] = None,
    gateway: Optional[AgentLLMGateway] = None,
    timeout_seconds: float = DEFAULT_PROACTIVE_TIMEOUT_SECONDS,
) -> Optional[dict[str, Any]]:
    """Run a single structured LLM enrichment call outside DB transactions.

    Returns a validated dict for `extracted_payload["ai_enrichment"]`, or `None` if
    disabled, unconfigured, empty, timed out, or failed.
    """
    if not context.enabled or context.resolved_model is None:
        return None

    docs = parsed_docs or []
    if not (sms_content or "").strip() and not docs and not invoice_meta:
        return None

    today_shanghai = utcnow().astimezone(SHANGHAI_TZ).date()
    excluded_agents = _collect_excluded_agent_names(
        payload, docs, context.team_lawyer_names, sms_content
    )
    system_prompt, user_prompt = _build_proactive_prompts(
        item_type=item_type,
        sms_content=sms_content,
        payload=payload,
        parsed_docs=docs,
        invoice_meta=invoice_meta,
        visible_cases=context.visible_cases,
        visible_schedules=context.visible_schedules,
        known_lawyers_and_agents=sorted(excluded_agents),
        today_shanghai=today_shanghai,
    )

    gw = gateway or AgentLLMGateway()
    try:
        turn = await asyncio.wait_for(
            gw.complete_turn(
                context.resolved_model,
                [UnifiedMessage(role="user", content=user_prompt)],
                system_prompt=system_prompt,
                thinking_level="fast" if context.resolved_model.supports_thinking else "auto",
                temperature=0.0,
                max_tokens=1600,
            ),
            timeout=timeout_seconds,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Proactive inbox enrichment skipped due to LLM error/timeout: %s", exc)
        return None

    raw_json = _strip_json_object(turn.text)
    if not raw_json:
        return None

    suggested_fields = _sanitize_suggested_fields(
        raw_json.get("suggested_fields"),
        payload,
        excluded_agents=excluded_agents,
    )
    multi_doc_hints = _sanitize_multi_doc_hints(
        raw_json.get("multi_doc_hints"), item_type=item_type
    )
    candidate_cases = _sanitize_candidate_cases(
        raw_json.get("candidate_cases"), context.visible_cases
    )
    reschedule_hint = _sanitize_reschedule_hint(
        raw_json.get("reschedule_hint"),
        context.visible_schedules,
        context.visible_cases,
    )
    custom_deadline_hints = _sanitize_custom_deadline_hints(
        raw_json.get("custom_deadline_hints"),
        default_base_date=today_shanghai,
    )
    summary = str(raw_json.get("summary") or "").strip()[:240]

    has_actionable = bool(
        suggested_fields
        or multi_doc_hints
        or candidate_cases
        or reschedule_hint
        or custom_deadline_hints
    )
    if not has_actionable:
        return None

    enrichment = InboxAiEnrichment(
        status="completed",
        model_id=context.resolved_model.model_id,
        enriched_at=utcnow().isoformat(),
        summary=summary,
        suggested_fields=suggested_fields,
        multi_doc_hints=multi_doc_hints,
        candidate_cases=candidate_cases,
        reschedule_hint=reschedule_hint,
        custom_deadline_hints=custom_deadline_hints,
        adopted_actions=[],
    )
    return enrichment.model_dump()
