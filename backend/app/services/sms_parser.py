"""Multi-agency SMS classification, regex extraction, optional LLM fallback, and case matching.

Supports Court (12368/zxfw), Procuratorate (12309), Public Security/Detention Center,
Arbitration Commission, and E-Invoice SMS without trusting sender numbers alone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from functools import lru_cache
from typing import Any, Mapping, Optional
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from sqlmodel import Session, col, select

from app.core.security import get_accessible_case_ids_filter
from app.core.seed import load_sms_patterns, load_stage_templates
from app.models.entities import Case, CaseCategory, User
from app.services.llm_client import UniversalLLMClient

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

_CASE_NO_NORMALIZE_TRANS = str.maketrans(
    {"(": "（", ")": "）", "[": "（", "]": "）", "〔": "（", "〕": "）", "【": "（", "】": "）"}
)
_TRAILING_PUNCT = "，。；！!）,.)）\"'、\r\n"

_COMPANY_LEGAL_SUFFIXES = (
    "有限责任公司",
    "股份有限公司",
    "集团有限公司",
    "控股有限公司",
    "合伙企业",
    "有限合伙",
    "普通合伙",
    "有限公司",
    "股份公司",
    "集团公司",
    "工作室",
    "事务所",
    "研究院",
    "中心",
    "集团",
    "公司",
)
_COMPANY_INDUSTRY_SUFFIXES = (
    "电子商务",
    "信息技术",
    "机电工程",
    "网络科技",
    "文化传播",
    "投资管理",
    "企业管理",
    "管理",
    "投资",
    "科技",
    "信息",
    "网络",
    "软件",
    "电子",
    "机电",
    "工程",
    "会展",
    "咨询",
    "服务",
    "实业",
    "商贸",
    "贸易",
    "物流",
    "建筑",
    "装饰",
    "医药",
    "能源",
    "汽车",
    "文化",
)
_REGION_PREFIXES = (
    "北京市",
    "上海市",
    "天津市",
    "重庆市",
    "深圳市",
    "广州市",
    "杭州市",
    "成都市",
    "武汉市",
    "南京市",
    "苏州市",
    "中国",
    "北京",
    "上海",
    "天津",
    "重庆",
    "深圳",
    "广州",
    "杭州",
    "成都",
    "武汉",
    "南京",
    "苏州",
    "宁波",
    "厦门",
    "青岛",
    "长沙",
    "郑州",
    "西安",
    "广东",
    "江苏",
    "浙江",
    "四川",
    "湖北",
    "山东",
    "福建",
)

_CASE_CATEGORY_ORDER = (
    "criminal",
    "administrative",
    "labor_arbitration",
    "commercial_arb",
    "enforcement",
    "civil",
)

_SUGGESTED_STAGE_BY_EVENT: dict[tuple[str, str], str] = {
    ("civil", "case_filed"): "已立案",
    ("civil", "pleading_served"): "举证答辩",
    ("civil", "evidence_notice_served"): "举证答辩",
    ("civil", "hearing_scheduled"): "待开庭/审理",
    ("civil", "judgment_served"): "裁判与上诉期",
    ("civil", "judgment_effective"): "结案归档",
    ("civil", "mediation_served"): "结案归档",
    ("civil", "ruling_served"): "裁判与上诉期",
    ("criminal", "detention_notified"): "侦查阶段(刑拘)",
    ("criminal", "case_transferred_arrest"): "审查批捕(黄金37天)",
    ("criminal", "arrest_executed"): "继续侦查(逮捕后)",
    ("criminal", "prosecution_review_started"): "审查起诉(阅卷/量刑)",
    ("criminal", "hearing_scheduled"): "刑事一审",
    ("criminal", "judgment_served"): "刑事一审",
    ("administrative", "case_filed"): "已立案",
    ("administrative", "pleading_served"): "被告举证与答辩(15日盯防)",
    ("administrative", "hearing_scheduled"): "开庭审理",
    ("administrative", "judgment_served"): "裁判与上诉期",
    ("administrative", "judgment_effective"): "结案归档",
    ("administrative", "mediation_served"): "结案归档",
    ("labor_arbitration", "case_filed"): "仲裁申请/立案",
    ("labor_arbitration", "pleading_served"): "举证与答辩",
    ("labor_arbitration", "hearing_scheduled"): "仲裁开庭",
    ("labor_arbitration", "arbitration_award_served"): "裁决与15日起诉期",
    ("labor_arbitration", "labor_final_award_served"): "裁决与15日起诉期",
    ("labor_arbitration", "mediation_served"): "结案归档",
    ("commercial_arb", "case_filed"): "仲裁申请/立案",
    ("commercial_arb", "pleading_served"): "组庭与答辩举证",
    ("commercial_arb", "hearing_scheduled"): "仲裁开庭",
    ("commercial_arb", "arbitration_award_served"): "裁决与3个月撤裁期",
    ("commercial_arb", "mediation_served"): "结案归档",
    ("enforcement", "case_filed"): "已立案",
    ("enforcement", "enforcement_notice_served"): "网络查控与财产调查",
    ("enforcement", "preservation_bank_done"): "查封处置/续封盯防",
    ("enforcement", "preservation_movable_done"): "查封处置/续封盯防",
    ("enforcement", "preservation_real_estate_done"): "查封处置/续封盯防",
    ("enforcement", "enforcement_settlement_signed"): "终本/执行完毕",
    ("enforcement", "enforcement_terminated"): "终本/执行完毕",
    ("non_litigation", "retainer_started"): "尽调/起草阶段",
    ("non_litigation", "project_milestone_started"): "谈判/交付",
    ("non_litigation", "payment_notice_issued"): "项目完结",
}


@lru_cache
def _patterns() -> dict[str, Any]:
    return load_sms_patterns()


@lru_cache
def _stage_templates() -> dict[str, Any]:
    return load_stage_templates()


def normalize_case_number(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = re.sub(r"\s+", "", raw.strip()).translate(_CASE_NO_NORMALIZE_TRANS)
    return cleaned or None


_JUDICIAL_CASE_PREFIX_ANCHOR_RE = re.compile(
    r"[仲检公拘捕刑民行执赔复法诉审调裁保侦查立受警看]"
)


def is_valid_case_number(raw: Optional[str]) -> bool:
    """Reject administrative policy numbers (e.g. 粤人社规〔2022〕11号) that lack judicial anchors."""
    norm = normalize_case_number(raw)
    if not norm:
        return False
    # Year-leading court/judicial format: （2026）沪0104民初25139号
    if re.match(r"^（\d{4}）", norm):
        return True
    # Prefix-leading format (arbitration/police/procuratorate): must contain a judicial/agency anchor
    m_pref = re.match(r"^(.+?)（\d{4}）", norm)
    if m_pref:
        return bool(_JUDICIAL_CASE_PREFIX_ANCHOR_RE.search(m_pref.group(1)))
    return False


def extract_case_number_from_text(text: str) -> Optional[str]:
    """Extract and normalize the first valid legal case number found in ``text``."""
    if not text:
        return None
    pat = _patterns().get("case_number_pattern")
    if not pat:
        return None
    for m in re.finditer(pat, text):
        cand = normalize_case_number(m.group(0))
        if cand and is_valid_case_number(cand):
            return cand
    return None


def _case_number_match_keys(raw: Optional[str]) -> set[str]:
    norm = normalize_case_number(raw)
    if not norm:
        return set()
    base_variants = {norm}
    # Normalize optional "第" and leading zeros in sequence numbers (e.g. 第00123号 -> 123号)
    no_di = re.sub(r"第(\d+(?:[-－—]\d+)?号?)$", r"\1", norm)
    base_variants.add(no_di)
    no_zero = re.sub(r"(?<!\d)0+(\d+(?:[-－—]\d+)?号?)$", r"\1", no_di)
    base_variants.add(no_zero)

    keys: set[str] = set()
    for v in list(base_variants):
        keys.add(v)
        # Optional "字" before or after year bracket (e.g. 劳仲字第100号 vs 劳仲100号)
        keys.add(re.sub(r"字(?=（\d{4}）|\d+(?:[-－—]\d+)?号?$)", "", v))
        m_pref = re.match(r"^([\u4e00-\u9fa5（）]+)(（\d{4}）)(.+)$", v)
        if m_pref:
            swapped = f"{m_pref.group(2)}{m_pref.group(1)}{m_pref.group(3)}"
            keys.add(swapped)
            keys.add(re.sub(r"字(?=\d+(?:[-－—]\d+)?号?$)", "", swapped))
    # Strip trailing "号" as tolerant key only if core remains unambiguous
    expanded = set(keys)
    for k in keys:
        if k.endswith("号") and len(k) >= 8:
            expanded.add(k[:-1])
    return {k for k in expanded if len(k) >= 6}


def _strip_company_suffixes(name: str) -> str:
    val = re.sub(r"[\s()（）]+", "", (name or "").strip())
    changed = True
    while changed and val:
        changed = False
        for sfx in _COMPANY_LEGAL_SUFFIXES:
            if val.endswith(sfx) and len(val) > len(sfx) + 1:
                val = val[: -len(sfx)]
                changed = True
                break
    return val


def _client_short_aliases(client_name: str) -> list[str]:
    """Generate distinct short corporate aliases (>=3 chars) for tolerant matching."""
    base = _strip_company_suffixes(client_name)
    if len(base) < 3:
        return []

    variants: list[str] = [base]
    cur = base
    for _ in range(2):
        trimmed = cur
        for ind in _COMPANY_INDUSTRY_SUFFIXES:
            if cur.endswith(ind) and len(cur) - len(ind) >= 3:
                trimmed = cur[: -len(ind)]
                break
        if trimmed != cur:
            variants.append(trimmed)
            cur = trimmed
        else:
            break

    expanded: list[str] = []
    seen: set[str] = set()
    for item in variants:
        if len(item) >= 3 and item not in seen:
            seen.add(item)
            expanded.append(item)
        for pref in _REGION_PREFIXES:
            if item.startswith(pref) and len(item) - len(pref) >= 3:
                no_reg = item[len(pref) :]
                if no_reg not in seen:
                    seen.add(no_reg)
                    expanded.append(no_reg)
    return expanded


def _extract_url_params(url: str) -> dict[str, str]:
    parsed = urlparse(url)
    query_str = (
        parsed.fragment.split("?", 1)[1]
        if "#" in url and "?" in parsed.fragment
        else parsed.query
    )
    qs = parse_qs(query_str)
    params: dict[str, str] = {}
    for k, vals in qs.items():
        if vals and vals[0]:
            params[k] = vals[0]
    return params


_HEARING_CONTEXT_RE = re.compile(
    r"(开庭|定于|将于|拟于|传唤|听证|庭审|谈话|调解|质证|庭前|出席)"
)
_FORWARDED_HEADER_TIMESTAMP_RE = re.compile(
    r"^\s*[^\n【\[]{0,24}?\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s*(?:上午|下午)?\s*\d{1,2}[:时点]\d{0,2}分?(?=\s*[【\[])"
)
_MONTH_DAY_HEARING_RE = re.compile(
    r"(?<!\d)(?<!\d年)(?<!\d-)(?<!\d/)"
    r"(\d{1,2}[ \t]*月[ \t]*\d{1,2}[ \t]*日"
    r"(?:[ \t]*[（(]?(?:星期|周)[一二三四五六日天][）)]?)?"
    r"[ \t]*(?:上午|下午|中午|晚上)?[ \t]*\d{1,2}[ \t]*[:：时点]"
    r"(?:[ \t]*\d{1,2}(?!\d*[号室楼层])(?:[ \t]*分)?|[ \t]*[半整])?)"
)


def parse_cn_clock_hm(raw: str, hour: int, minute_token: Optional[str] = None) -> tuple[int, int]:
    """Normalize Chinese clock expressions including 上午/下午/中午/晚上 and 半/整."""
    if minute_token is not None and minute_token.isdigit():
        minute = int(minute_token)
    elif "半" in raw:
        minute = 30
    else:
        minute = 0
    if ("下午" in raw or "晚上" in raw) and hour < 12:
        hour += 12
    elif "中午" in raw and hour < 11:
        hour += 12
    return hour, minute


def _extract_hearing_time_iso(
    content: str,
    patterns: dict[str, Any],
    *,
    event_type_guess: Optional[str] = None,
    received_at: Optional[datetime] = None,
) -> Optional[str]:
    body = _FORWARDED_HEADER_TIMESTAMP_RE.sub("", content)
    for pat in patterns.get("hearing_time_patterns", []):
        for m in re.finditer(pat, body):
            if event_type_guess != "hearing_scheduled":
                ctx_before = body[max(0, m.start() - 32) : m.start()]
                ctx_after = body[m.end() : min(len(body), m.end() + 16)]
                if not (_HEARING_CONTEXT_RE.search(ctx_before) or _HEARING_CONTEXT_RE.search(ctx_after)):
                    continue
            raw = m.group(1)
            nums = re.findall(r"\d+", raw)
            if len(nums) >= 4:
                year, month, day, hour = (int(nums[0]), int(nums[1]), int(nums[2]), int(nums[3]))
                min_tok = nums[4] if len(nums) >= 5 else None
                hour, minute = parse_cn_clock_hm(raw, hour, min_tok)
                try:
                    dt = datetime(year, month, day, hour, minute, tzinfo=SHANGHAI_TZ)
                    return dt.isoformat()
                except ValueError:
                    continue

    # Fallback: year-omitted hearing date/time (only when received_at anchors the reference year deterministically)
    if received_at is None:
        return None
    ref_dt = received_at
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=timezone.utc)
    ref_local = ref_dt.astimezone(SHANGHAI_TZ).date()
    for m in _MONTH_DAY_HEARING_RE.finditer(body):
        ctx_before = body[max(0, m.start() - 32) : m.start()]
        ctx_after = body[m.end() : min(len(body), m.end() + 20)]
        if event_type_guess != "hearing_scheduled" and not (
            _HEARING_CONTEXT_RE.search(ctx_before) or _HEARING_CONTEXT_RE.search(ctx_after)
        ):
            continue
        raw = m.group(1)
        nums = re.findall(r"\d+", raw)
        if len(nums) >= 3:
            month, day, hour = int(nums[0]), int(nums[1]), int(nums[2])
            min_tok = nums[3] if len(nums) >= 4 else None
            hour, minute = parse_cn_clock_hm(raw, hour, min_tok)
            year = ref_local.year
            try:
                cand_date = date(year, month, day)
            except ValueError:
                continue
            if (ref_local - cand_date).days > 60:
                year += 1
            try:
                dt = datetime(year, month, day, hour, minute, tzinfo=SHANGHAI_TZ)
                return dt.isoformat()
            except ValueError:
                continue
    return None


def _extract_event_date_iso(content: str, fallback_dt: Optional[datetime] = None) -> str:
    # 1. Explicit service/detention/header receipt date (never match future hearing dates or issuance dates)
    explicit_patterns = (
        # Leading receipt timestamp header e.g. "张晨律师 2026年06月12日 17:03 【上海市..."
        r"^\s*[^\n【\[]{0,24}?(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?(?=\s+\d{1,2}:\d{2}|\s*[【\[])",
        # Explicit labeled service/receipt/detention date
        r"(?:送达日期|签收日期|收到日期|刑拘日期|拘留日期|逮捕日期|执行日期)[：:\s]*(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?",
        # Explicit past action e.g. "已于2026-11-10被刑事拘留 / 2026年5月1日14时因涉嫌诈骗罪被刑事拘留"
        r"(?:(?:已于|于|自)\s*)?(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?"
        r"(?:[ \t]*(?:上午|下午|晚上|凌晨)?[ \t]*\d{1,2}[时点:：]\d{0,2}分?)?"
        r"(?:[ \t]*(?:因[^，。；\n]{1,20}|向[^，。；\n]{1,10}|由[^，。；\n]{1,14}|被[^，。；\n]{1,14}?(?=(?:刑事)?拘留|刑拘|逮捕|取保)))?"
        r"[ \t]*(?:被?(?:依法)?(?:刑事拘留|刑拘|拘留|逮捕|取保候审|取保|送达|签收|收到|冻结|查封|移送|立案执行|立案受理|立案|受理))",
    )
    for pat in explicit_patterns:
        for m in re.finditer(pat, content):
            prefix = content[max(0, m.start() - 12) : m.start()]
            if re.search(r"(?:定于|将于|拟于|开庭|传唤|听证)", prefix):
                continue
            try:
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                return d.isoformat()
            except ValueError:
                continue

    base_dt = fallback_dt or datetime.now(timezone.utc)
    if base_dt.tzinfo is None:
        base_dt = base_dt.replace(tzinfo=timezone.utc)
    return base_dt.astimezone(SHANGHAI_TZ).date().isoformat()


def _extract_doc_title_hint(content: str) -> Optional[str]:
    # e.g. 送达文书（上诉缴费单） or 送达调查令 (specific document names before generic 送达...)
    m_paren = re.search(r"送达文书[（(]([^）)]+)[）)]", content)
    if m_paren:
        return m_paren.group(1).strip()
    for title_kw in (
        "民事判决书",
        "刑事判决书",
        "行政判决书",
        "民事调解书",
        "行政调解书",
        "仲裁调解书",
        "执行异议裁定书",
        "执行裁定书",
        "民事裁定书",
        "刑事裁定书",
        "行政裁定书",
        "裁定书",
        "仲裁裁决书",
        "行政复议决定书",
        "执行通知书",
        "报告财产令",
        "限期履行通知书",
        "举证通知书",
        "应诉通知书",
        "立案通知书",
        "受理案件通知书",
        "起诉状副本",
        "上诉状副本",
        "开庭传票",
        "开庭通知书",
        "传票",
        "支付令",
        "调查令",
        "上诉缴费单",
        "缴费通知书",
        "拘留通知书",
        "逮捕通知书",
        "取保候审决定书",
        "起诉意见书",
        "审查起诉告知书",
        "不起诉决定书",
        "不予起诉决定书",
        "变更起诉决定书",
        "起诉书副本",
        "起诉书",
        "逮捕决定书",
        "立案受理通知书",
        "受理通知书",
        "合议庭组成人员通知书",
        "诉讼费缴纳通知书",
        "诉讼费催缴通知书",
        "限期补正通知书",
        "财产保全裁定书",
        "查封裁定书",
        "冻结存款通知书",
        "送达回证",
    ):
        if title_kw in content:
            return title_kw
    m_sub = re.search(r"送达([\u4e00-\u9fa5]{2,14})", content)
    if m_sub:
        sub_val = m_sub.group(1).strip()
        if (
            sub_val != "文书"
            and sub_val.endswith(("书", "令", "票", "单", "函", "证", "状", "表", "录", "稿"))
            and not sub_val.startswith(("平台", "方式", "详情", "回证", "地址", "时间", "系统"))
        ):
            return sub_val
    if "送达文书" in content:
        return "送达文书"
    return None


_GENERIC_PLATFORM_SIG_RE = re.compile(
    r"(12368|12309|送达平台|在线服务|司法送达|微法院|中国检察网|短信平台|政务服务|法院送达|电子送达)"
)
_CRIMINAL_PARTY_ROLE_RE = re.compile(
    r"(?:犯罪嫌疑人|嫌疑人|被告人|被拘留人|被逮捕人|被取保候审人)[：:\s]*"
    r"([\u4e00-\u9fa5·]{2,16}?)(?=(?:涉嫌|因|已|于|现|被|男|女|系|，|,|。|；|;|\s|$))"
)
_EXPLICIT_CLIENT_LABEL_RE = re.compile(
    r"(?:委托人|当事人)[：:]\s*([\u4e00-\u9fa5A-Za-z0-9()（）·]{2,40}?)(?=[，,。；;\s]|$)"
)
_CHARGE_NAME_RE = re.compile(r"(?:因?涉嫌|犯)([\u4e00-\u9fa5、]{2,24}罪)")
_GENERIC_CHARGE_EXCLUSIONS = frozenset(
    {
        "前款罪",
        "本罪",
        "此罪",
        "数罪",
        "重罪",
        "轻罪",
        "同罪",
        "一罪",
        "该罪",
        "另罪",
        "新罪",
        "漏罪",
        "余罪",
        "各罪",
        "以上各罪",
        "上述各罪",
        "下列各罪",
        "本条之罪",
    }
)
_CAUSE_IN_SMS_RE = re.compile(r"([\u4e00-\u9fa5]{2,20}纠纷)(?:一案|案件)?")
_SMS_HEARING_LOC_RE = re.compile(
    r"(?:(?:(?:应到处所|开庭处所|(?:开庭|听证|庭审|谈话|调解|应到|审理)地点)[：:\s]*|(?<!工作)(?<!居住)(?<!住所)(?<!履行)(?<!发货)(?<!交货)(?<!办公)地点[：:]\s*)([^\r\n，,。；;]{2,48})"
    r"|在(?:本院|我院)?[ \t]*([\u4e00-\u9fa5A-Za-z0-9第\-（）()]{2,36}(?:法庭|审判庭|调解室|仲裁庭|谈话室|听证室|会议室|仲裁室)))"
)
_ONLINE_HEARING_LOC_RE = re.compile(
    r"(案沪通[-—]?异步微法庭|异步微法庭|互联网法庭|云间法庭|微法庭|在线庭审)"
)
_ORG_CLIENT_SUFFIX_RE = re.compile(
    r"(?:有限责任公司|股份有限公司|集团有限公司|控股有限公司|有限公司|股份公司|集团公司|"
    r"合伙企业|事务所|研究院|合作社|工作室|分公司|支公司|委员会|公司|集团|银行|医院|学校|中心|厂)$"
)
_SMS_GREETING_RECIPIENT_RE = re.compile(
    r"(?:^|[】\]])\s*([\u4e00-\u9fa5A-Za-z0-9()（）·]{2,40}?)\s*(?:你好|您好)[，,：:\s]"
)
_SMS_COLON_RECIPIENT_RE = re.compile(
    r"(?:^|[】\]])\s*([\u4e00-\u9fa5·]{2,4})[：:]\s*"
)
_SMS_AGENT_ROLE_CTX_RE = re.compile(r"作为(?:本案)?(?:委托)?(?:诉讼)?代理人|作为(?:本案)?辩护人|代理律师")
_SMS_HELLO_APPLY_RE = re.compile(
    r"(?:你好|您好)[，,]\s*([\u4e00-\u9fa5A-Za-z0-9()（）·]{2,40}?)[，,]\s*你(?:申请|起诉|诉)"
)
_SMS_OPPONENT_APPLY_RE = re.compile(
    r"你(?:申请执行|申请保全|申请财产保全|起诉|诉)\s*"
    r"([\u4e00-\u9fa5A-Za-z0-9()（）·]{2,40}?)"
    r"(?:财产保全|行为保全|证据保全|强制执行|一案|案件|合同纠纷|纠纷)"
)
_SMS_JUDGE_NAME_RE = re.compile(
    r"(?:承办法官|承办人|审判员|审判长|执行员)(?:已确定为|确定为|现确定为|为|[：:]\s*)"
    r"([\u4e00-\u9fa5]{2,4})(?=[，,。；;、\s]|$)"
)
_SMS_JUDGE_PHONE_RE = re.compile(
    r"(?<!企业)(?<!公司)(?<!单位)(?<!客户)(?<!本人)(?<!个人)"
    r"(?:联系电话|法官电话|书记员电话|办案电话|咨询电话)[：:\s]*"
    r"(1[3-9]\d{9}|(?:[（(]\d{3,4}[）)][ \t]*|\d{3,4}[-－— \t])?\d{7,8}(?:(?:转|[-－—])\d{1,6})?)"
)
_NON_DELIVERY_LINK_CTX_RE = re.compile(
    r"(?:操作指引|使用指引|查看指引|操作指南|使用指南|使用说明|帮助说明|操作手册|指引)[：:\s]*$"
)
_NON_DELIVERY_LINK_PATH_RE = re.compile(
    r"(?:/zhiyin/|/guide/|/help/|/manual/|messageStatic)", re.IGNORECASE
)
_BARE_PORTAL_URL_RE = re.compile(
    r"(?<![/:A-Za-z0-9])"
    r"((?:zxfw\.court\.gov\.cn|sd\.gdems\.com|jysd\.10102368\.com|dzsd\.hbfy\.gov\.cn|"
    r"sfpt\.cdfy12368\.gov\.cn|nnfp\.jss\.com\.cn|inv\.jss\.com\.cn|fp\.nuonuo\.com|s\.nuonuo\.com)"
    r"/[^\s<>'\"\u4e00-\u9fa5，。；：！？（）【】《》、]+)"
)


def _is_excluded_party_name(name: str, exclude_kws: list[str]) -> bool:
    clean = name.strip()
    if len(clean) < 2 or clean.endswith(("律师", "同志", "先生", "女士")):
        return True
    return any(kw in clean for kw in exclude_kws)


def _extract_client_hint(content: str, patterns: Optional[dict[str, Any]] = None) -> Optional[str]:
    exclude_kws = list((patterns or _patterns()).get("party_exclude_keywords", []))
    # 1. Explicit counsel/agent header: e.g. 上海馨成达会展科技有限公司代理人：
    m_agent = re.search(r"[】\]\s]([\u4e00-\u9fa5A-Za-z0-9()（）]{2,40})代理人[：:]", content)
    if m_agent:
        cand = m_agent.group(1).strip()
        if not _is_excluded_party_name(cand, exclude_kws):
            return cand
    # 2. Criminal / detention role anchor: e.g. 嫌疑人李某涉嫌职务侵占罪...
    m_crim = _CRIMINAL_PARTY_ROLE_RE.search(content)
    if m_crim:
        cand = m_crim.group(1).strip()
        if not _is_excluded_party_name(cand, exclude_kws):
            return cand
    # 3. Explicit labeled client/party
    m_lbl = _EXPLICIT_CLIENT_LABEL_RE.search(content)
    if m_lbl:
        cand = m_lbl.group(1).strip()
        if not _is_excluded_party_name(cand, exclude_kws):
            return cand
    # 4. Direct applicant greeting: e.g. 【上海市徐汇区人民法院】你好，王佩慧，你申请执行...
    m_apply = _SMS_HELLO_APPLY_RE.search(content)
    if m_apply:
        cand = m_apply.group(1).strip()
        if not _is_excluded_party_name(cand, exclude_kws):
            return cand
    # 5. Corporate/organization addressee greeting: e.g. 【xxx法院】淮安佰来物联网科技有限公司你好，请查收...
    m_greet = _SMS_GREETING_RECIPIENT_RE.search(content)
    if m_greet:
        cand = m_greet.group(1).strip()
        if _ORG_CLIENT_SUFFIX_RE.search(cand) and not _is_excluded_party_name(cand, exclude_kws):
            return cand
    return None


def _extract_sms_recipient_name(
    content: str, patterns: Optional[dict[str, Any]] = None
) -> Optional[str]:
    """Extract personal addressee name (e.g. 王佩慧你好 / 张晨：) for disambiguation against lawyers."""
    exclude_kws = list((patterns or _patterns()).get("party_exclude_keywords", []))
    m_greet = _SMS_GREETING_RECIPIENT_RE.search(content) or _SMS_COLON_RECIPIENT_RE.search(content)
    if not m_greet:
        return None
    cand = m_greet.group(1).strip()
    if _ORG_CLIENT_SUFFIX_RE.search(cand):
        return None
    if re.fullmatch(r"[\u4e00-\u9fa5·]{2,4}", cand) and not _is_excluded_party_name(cand, exclude_kws):
        return cand
    return None


def _extract_opponent_name_sms(
    content: str, patterns: Optional[dict[str, Any]] = None
) -> Optional[str]:
    """Extract counterparty (利益相对方) from explicit SMS phrasing like '你申请执行XX公司财产保全一案'."""
    exclude_kws = list((patterns or _patterns()).get("party_exclude_keywords", []))
    m_opp = _SMS_OPPONENT_APPLY_RE.search(content)
    if not m_opp:
        return None
    cand = m_opp.group(1).strip("，,。；;：:的")
    if len(cand) >= 2 and not _is_excluded_party_name(cand, exclude_kws):
        return cand
    return None


def _extract_judge_info_sms(content: str) -> tuple[Optional[str], Optional[str]]:
    judge_name: Optional[str] = None
    judge_phone: Optional[str] = None
    m_judge = _SMS_JUDGE_NAME_RE.search(content)
    if m_judge:
        cand = m_judge.group(1).strip()
        if 2 <= len(cand) <= 4 and not any(
            k in cand for k in ("告知", "通知", "确定", "安排", "法院", "法庭", "法官")
        ):
            judge_name = cand
    m_phone = _SMS_JUDGE_PHONE_RE.search(content)
    if m_phone:
        raw_phone = m_phone.group(1).strip()
        raw_phone = re.sub(r"^[（(](\d{3,4})[）)][ \t]*", r"\1-", raw_phone)
        raw_phone = re.sub(r"[ \t]+", "-", raw_phone)
        judge_phone = raw_phone.replace("－", "-").replace("—", "-")
    return judge_name, judge_phone


def _is_bare_portal_homepage(url: str) -> bool:
    parsed = urlparse(url)
    path = (parsed.path or "").strip()
    has_payload = bool((parsed.query or "").strip() or (parsed.fragment or "").strip())
    if has_payload:
        return False
    if path in ("", "/"):
        return True
    if (parsed.hostname or "").lower().endswith("zxfw.court.gov.cn") and path.rstrip("/") == "/zxfw":
        return True
    return False


def _extract_charge_name(content: str) -> Optional[str]:
    for m in _CHARGE_NAME_RE.finditer(content):
        cand = m.group(1).strip()
        if cand not in _GENERIC_CHARGE_EXCLUSIONS:
            return cand
    return None


def _extract_cause_of_action_sms(content: str) -> Optional[str]:
    m = _CAUSE_IN_SMS_RE.search(content)
    if not m:
        return None
    cand = m.group(1).strip()
    for sep in ("公司", "分公司", "支公司", "被告", "原告", "与", "、", "的", "一案"):
        if sep in cand:
            tail = cand.rsplit(sep, 1)[-1]
            if len(tail) >= 4:
                cand = tail
    return cand if len(cand) >= 4 else None


def _extract_hearing_location_sms(content: str) -> Optional[str]:
    m = _SMS_HEARING_LOC_RE.search(content)
    if m:
        raw = (m.group(1) or m.group(2) or "").strip()
        cleaned = re.sub(r"[ \t]+", "", raw)
        if cleaned:
            return cleaned
    m_online = _ONLINE_HEARING_LOC_RE.search(content)
    if m_online:
        return m_online.group(1).strip()
    return None


def _extract_agency(content: str, patterns: dict[str, Any]) -> Optional[str]:
    sig_val: Optional[str] = None
    m_sig = re.match(r"^\s*【([^】]{2,30})】", content)
    if m_sig:
        sig_val = m_sig.group(1).strip()
    body = content[m_sig.end() :] if m_sig else content
    # If signature is a generic portal/hotline (e.g. 【12309中国检察网】【12368】), prefer concrete agency in body
    if sig_val and not _GENERIC_PLATFORM_SIG_RE.search(sig_val):
        return sig_val
    for pat in patterns.get("agency_patterns", []):
        m_ag = re.search(pat, body)
        if m_ag:
            return m_ag.group(1).strip()
    if sig_val:
        return sig_val
    for pat in patterns.get("agency_patterns", []):
        m_ag = re.search(pat, content)
        if m_ag:
            return m_ag.group(1).strip()
    return None


def _extract_sms_invoice_preview(content: str) -> Optional[dict[str, Any]]:
    """Lightweight pre-extraction of invoice facts from SMS body before PDF/OFD download."""
    meta: dict[str, Any] = {
        "invoice_number": None,
        "issue_date": None,
        "buyer_name": None,
        "seller_name": None,
        "item_name": None,
        "total_amount": None,
        "remark": None,
        "raw_extracted": False,
        "source": "sms",
    }
    m_amt = re.search(
        r"(?:价税合计|开票金额|发票金额|金额|共计)[：:\s为]*[¥￥]?\s*(-?\d[\d,]*(?:\.\d{1,2})?)\s*元?",
        content,
    )
    if m_amt:
        meta["total_amount"] = m_amt.group(1).replace(",", "").strip()
    m_no = re.search(r"(?:发票号码|票号)[：:\s]*([0-9]{8,22})", content)
    if m_no:
        meta["invoice_number"] = m_no.group(1).strip()
    m_date = re.search(r"开票日期[：:\s]*(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?", content)
    if m_date:
        meta["issue_date"] = f"{int(m_date.group(1)):04d}-{int(m_date.group(2)):02d}-{int(m_date.group(3)):02d}"
    m_buyer = re.search(
        r"(?:购买方|购方|抬头)[：:\s]*([^\r\n，,。；;）)]{2,50})",
        content,
    )
    if m_buyer:
        meta["buyer_name"] = m_buyer.group(1).strip()
    m_seller = re.search(
        r"(?:销售方|销方|开票方)[：:\s]*([^\r\n，,。；;）)]{2,50})",
        content,
    )
    if m_seller:
        meta["seller_name"] = m_seller.group(1).strip()
    m_remark = re.search(r"备\s*注[：:\s]*([^\r\n，,。；;]{2,80})", content)
    if m_remark:
        rem = m_remark.group(1).strip()
        if rem not in ("无", "-"):
            meta["remark"] = rem
    for item_kw in ("法律服务费", "律师代理费", "律师费", "法律顾问费", "咨询费", "诉讼费", "保全费", "仲裁费", "公证费"):
        if item_kw in content:
            meta["item_name"] = item_kw
            break
    if any(meta[k] for k in ("total_amount", "invoice_number", "buyer_name", "seller_name", "remark", "item_name")):
        return meta
    return None


_PRESERVATION_LIFT_RE = re.compile(
    r"(?:民事裁定书[（(][^）)]*解保[^）)]*[）)]|"
    r"解除(?:财产|行为|证据)?保全(?:裁定书?|通知书?|措施)?|"
    r"解除对[^，。；\n]{1,30}(?:查封|冻结|扣押)|"
    r"(?:裁定|决定|依法)解除(?:查封|冻结|扣押|保全))"
)
_ENFORCEMENT_TERMINATED_RE = re.compile(
    r"(?:终结本次执行程序|终结本次执行|终本裁定|"
    r"终结(?:本案|案件)?执行(?:程序|裁定)?|"
    r"(?:本案|执行)已(?:经)?执行完毕|执结通知书?)"
)
_MEDIATION_DOC_RE = re.compile(
    r"(?:民事调解书|行政调解书|仲裁调解书|司法确认调解协议裁定书|调解书)"
)
_APPEALABLE_JUDGMENT_NOTICE_RE = re.compile(
    r"(?:如不服本判决[^。；\n]{0,36}(?:提起上诉|上诉于|递交上诉状)|"
    r"可在判决书送达之日起(?:十五|15|十|10|三十|30)日内[^。；\n]{0,24}上诉)"
)
_SMALL_CLAIMS_FINAL_JUDGMENT_RE = re.compile(
    r"(?:本判决为终审判决|系终审判决|实行一审终审|一审终审判决|"
    r"本判决一经作出即发生法律效力|小额诉讼[^。\n]{0,40}终审|"
    r"(?:适用|按照)小额诉讼程序[^。\n]{0,120}(?:判决如下|判决书|终审|不得上诉))"
)
_LABOR_NON_FINAL_AWARD_RE = re.compile(r"非终局裁决|不是终局裁决|不属(?:于)?终局裁决")
_LABOR_FINAL_AWARD_RE = re.compile(
    r"(?:一裁终局|本裁决为终局裁决|系终局裁决|属于终局裁决|终局裁决书?|"
    r"第四十七条[^。\n]{0,40}终局|"
    r"用人单位[^。\n]{0,40}(?:三十|30)日内[^。\n]{0,30}撤销)"
)
_COMMERCIAL_ARB_MARKER_RE = re.compile(r"(?:商事仲裁|贸仲|国际经济贸易仲裁|海事仲裁)")


def is_small_claims_final_judgment(text: str) -> bool:
    """Return True when judgment text clearly indicates small-claims/final first-instance judgment (no appeal)."""
    if not text:
        return False
    compact = re.sub(r"[ \t\r\n]+", "", text)
    if _APPEALABLE_JUDGMENT_NOTICE_RE.search(compact):
        return False
    if _SMALL_CLAIMS_FINAL_JUDGMENT_RE.search(compact):
        return True
    return "小额诉讼" in compact and any(
        k in compact for k in ("判决书", "判决如下", "不得上诉", "一审终审")
    )


def is_labor_final_award_text(text: str) -> bool:
    """Return True when a labor arbitration award is clearly 一裁终局 (final award under Art. 47)."""
    if not text:
        return False
    compact = re.sub(r"[ \t\r\n]+", "", text)
    if _COMMERCIAL_ARB_MARKER_RE.search(compact):
        return False
    if _LABOR_NON_FINAL_AWARD_RE.search(compact) and not re.search(
        r"(?:本裁决为终局裁决|一裁终局|用人单位[^。\n]{0,40}(?:三十|30)日内[^。\n]{0,30}撤销)",
        compact,
    ):
        return False
    return bool(_LABOR_FINAL_AWARD_RE.search(compact))
_CIVIL_APPEALABLE_RULING_RE = re.compile(
    r"(不予受理|管辖权?.{0,6}异议|驳回起诉|驳回.{0,16}的起诉|递交上诉状|提起上诉|可以上诉|如不服本裁定.{0,24}上诉)"
)
_NON_APPEALABLE_RULING_RE = re.compile(
    r"(终审裁定|简易程序转为普通程序|转为普通程序|独任审理|一经作出即生效|送达后立即生效|立即开始执行|不得上诉|准许.{0,12}撤回起诉|准许撤诉|按撤诉处理|中止诉讼|终结诉讼|财产保全|行为保全|证据保全|补正裁定)"
)
_FINAL_STAGE_CASE_NO_RE = re.compile(
    r"[（(〔\[【]\d{4}[）)\]〕】][\u4e00-\u9fa5A-Za-z0-9]{1,8}(?:民终|刑终|行终|民再|刑再|行再)"
)
_CRIM_ADMIN_FIRST_INSTANCE_CASE_NO_RE = re.compile(
    r"[（(〔\[【]\d{4}[）)\]〕】][\u4e00-\u9fa5A-Za-z0-9]{1,8}(?:刑初|行初|刑|行)(?!终|再)"
)
_AWAITING_LINK_HINT_RE = re.compile(
    r"(点击链接|链接查阅|链接查收|请查收|提取码|验证码|查收码|下载文书|[：:]\s*$)"
)
_URL_STRIP_RE = re.compile(r"https?://[^\s<>'\"\u4e00-\u9fa5，。；：！？（）【】《》、]+")
_SIG_PREFIX_RE = re.compile(r"^\s*【[^】]{1,24}】\s*")
_JUDICIAL_STRONG_KW = (
    "人民法院",
    "法院",
    "12368",
    "12309",
    "检察院",
    "仲裁委",
    "传票",
    "判决书",
    "裁定书",
    "调解书",
    "应诉通知书",
    "举证通知书",
    "执行通知书",
)
_COURT_CASE_NO_MARKER_RE = re.compile(r"(?:民初|民终|民再|民申|民特|民督|民辖终|民撤|行初|行终|行再|执[保异恢复裁监协\d])")


def classify_ruling_event_type(text: str) -> Optional[str]:
    """Distinguish appealable rulings (Art. 157 CPL) from non-appealable procedural civil rulings."""
    if not text:
        return None
    compact = re.sub(r"[ \t]+", "", text)
    if any(k in compact for k in ("执行异议裁定书", "驳回执行异议", "执行异议审查")):
        return "enforcement_objection_served"
    if _PRESERVATION_LIFT_RE.search(compact):
        return "preservation_lifted"
    if _ENFORCEMENT_TERMINATED_RE.search(compact):
        return "enforcement_terminated"
    # Second-instance / retrial final rulings are non-appealable regardless of first-instance summary
    if "终审裁定" in compact or _FINAL_STAGE_CASE_NO_RE.search(compact):
        return "document_served"
    if any(k in compact for k in ("刑事裁定书", "行政裁定书")):
        return "ruling_served"
    # Civil or generic ruling: only appealable for the 3 statutory categories or explicit appeal notice
    if _CIVIL_APPEALABLE_RULING_RE.search(compact):
        return "ruling_served"
    if _NON_APPEALABLE_RULING_RE.search(compact):
        return "document_served"
    # Criminal / administrative first-instance case numbers inside generic "裁定书"
    if _CRIM_ADMIN_FIRST_INSTANCE_CASE_NO_RE.search(compact):
        return "ruling_served"
    # Ambiguous generic civil ruling (e.g. scanned PDF or brief SMS without ruling subtype) -> manual confirm
    return None


@lru_cache
def build_sms_forward_filter_regex() -> str:
    """Derive a compact, deduplicated mobile-side filter regex from ``sms_patterns.json``.

    Includes official court/judicial delivery domains so split bare-link SMS are captured,
    while omitting invoice domains (invoice portals do not split links).
    """
    patterns = _patterns()
    rules: dict[str, list[str]] = patterns.get("sms_category_rules", {})
    raw_terms: list[str] = []
    for cat in (
        "court_service",
        "procuratorate_12309",
        "detention_police",
        "arbitration",
        "invoice",
    ):
        for kw in rules.get(cat, []):
            cleaned = str(kw).strip()
            if cleaned and cleaned not in raw_terms:
                raw_terms.append(cleaned)

    for link_rule in patterns.get("download_link_patterns", []):
        for key in ("canonical_domain", "domain"):
            dom = str(link_rule.get(key) or "").strip()
            if dom and "." in dom and dom not in raw_terms:
                raw_terms.append(dom)

    # Remove redundant longer phrases already covered by a shorter keyword (e.g. 人民法院 covered by 法院)
    compact: list[str] = []
    for term in raw_terms:
        if any(other != term and other in term for other in raw_terms):
            continue
        compact.append(re.escape(term))
    return "|".join(compact)


def is_sms_awaiting_link_part(content: str, parsed: Mapping[str, Any]) -> bool:
    """Detect Part 1 of a split court SMS: standard notice body expecting a follow-up link SMS."""
    if parsed.get("court_links") or parsed.get("invoice_links"):
        return False
    cat = parsed.get("sms_category")
    if cat not in ("court_service", "procuratorate_12309", "arbitration") and not parsed.get("case_number"):
        return False
    return bool(_AWAITING_LINK_HINT_RE.search(content.strip()))


def is_sms_bare_link_part(content: str, parsed: Mapping[str, Any]) -> bool:
    """Detect Part 2 of a split court SMS: bare official delivery URL (with or without short signature)."""
    if not parsed.get("court_links"):
        return False
    if parsed.get("case_number") or parsed.get("hearing_time") or parsed.get("doc_title_hint"):
        return False
    stripped = _SIG_PREFIX_RE.sub("", content.strip())
    stripped = _URL_STRIP_RE.sub("", stripped)
    residual = re.sub(r"[\s，。；：:！!？?、（）()\[\]【】<>\"']+", "", stripped)
    return len(residual) <= 12


def is_relevant_business_sms(parsed: Mapping[str, Any]) -> bool:
    """Single source of truth for deciding whether an SMS is legal/invoice-relevant."""
    if parsed.get("item_type") == "invoice_archive":
        return True
    cat = parsed.get("sms_category")
    if cat and cat != "other":
        return True
    return bool(
        parsed.get("court_links")
        or parsed.get("invoice_links")
        or parsed.get("case_number")
        or parsed.get("event_type_guess")
        or parsed.get("hearing_time")
    )


def _classify_sms_category(
    content: str,
    patterns: dict[str, Any],
    *,
    sender_number: Optional[str] = None,
    case_number: Optional[str] = None,
) -> str:
    rules: dict[str, list[str]] = patterns.get("sms_category_rules", {})
    # Judicial portals (court/12309/arbitration links) take precedence over incidental invoice mentions
    for link_rule in patterns.get("download_link_patterns", []):
        pat = link_rule.get("pattern")
        if pat and re.search(pat, content):
            domain = str(link_rule.get("canonical_domain") or "")
            if domain == "12309.gov.cn":
                return "procuratorate_12309"
            if domain == "arbitration_portal":
                return "arbitration"
            return "court_service"

    # Explicit e-invoice links take precedence over incidental mentions
    for inv_rule in patterns.get("invoice_link_patterns", []):
        pat = inv_rule.get("pattern")
        if pat and re.search(pat, content):
            return "invoice"

    # Civil/admin/enforcement court case numbers take precedence over incidental "看守所/发票" mentions
    if case_number and _COURT_CASE_NO_MARKER_RE.search(case_number):
        return "court_service"

    has_judicial_signal = bool(case_number) or any(kw in content for kw in _JUDICIAL_STRONG_KW)
    priority = (
        ("procuratorate_12309", "detention_police", "arbitration", "court_service", "invoice")
        if has_judicial_signal
        else ("invoice", "procuratorate_12309", "detention_police", "arbitration", "court_service")
    )
    for category in priority:
        for kw in rules.get(category, []):
            if kw in content:
                return category

    # Weak sender-number hint ONLY for official judicial hotlines (never generic 1069 gateways)
    if sender_number:
        digits = re.sub(r"\D+", "", sender_number)
        if digits.startswith("12368") or (digits.startswith("106") and "12368" in digits):
            return "court_service"
        if digits.startswith("12309") or (digits.startswith("106") and "12309" in digits):
            return "procuratorate_12309"
    return "other"


def _match_case_category_in_text(text: str, cat_keywords: dict[str, list[str]]) -> Optional[str]:
    if not text:
        return None
    for cat in _CASE_CATEGORY_ORDER:
        for pat in cat_keywords.get(cat, []):
            try:
                if re.search(pat, text):
                    return cat
            except re.error:
                if pat in text:
                    return cat
    return None


def _guess_case_category(content: str, case_number: Optional[str], patterns: dict[str, Any]) -> Optional[str]:
    cat_keywords: dict[str, list[str]] = patterns.get("case_category_keywords", {})
    # 1. Case number markers (e.g. 民初/刑初/行初/执/劳仲) are authoritative over prose mentions
    if case_number:
        by_no = _match_case_category_in_text(case_number, cat_keywords)
        if by_no:
            return by_no
    return _match_case_category_in_text(content, cat_keywords)


_SEMANTIC_EVENT_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "judgment_effective": (
        re.compile(r"(?:判决|裁判|调解书)[^，。；\n]{0,8}(?:生效|发生法律效力)"),
        re.compile(r"生效证明"),
    ),
    "evidence_notice_served": (
        re.compile(r"举证(?:期限|期间)?通知书?"),
        re.compile(r"举证期限(?:为|自|至|截至|不少于|[：:])"),
        re.compile(r"限期举证"),
    ),
    "pleading_served": (
        re.compile(r"(?:起诉状|上诉状|仲裁申请书|反诉状)副本"),
        re.compile(r"(?:应诉|答辩)通知书?"),
    ),
    "detention_notified": (
        re.compile(r"拘留通知书|拘通字"),
        re.compile(r"(?:刑事拘留|刑拘)"),
        re.compile(r"(?:涉嫌[^，。；\n]{1,20}罪|公安局|看守所)[^。\n]{0,30}被(?:依法)?拘留"),
    ),
    "case_transferred_arrest": (
        re.compile(r"(?:提请|移送|报请)[^，。；\n]{0,12}(?:批准逮捕|审查逮捕|批捕)"),
        re.compile(r"审查批捕"),
    ),
    "arrest_executed": (
        re.compile(r"逮捕(?:通知书|决定书)"),
        re.compile(r"(?:批准|执行|宣布|依法)[^，。；\n]{0,8}逮捕"),
    ),
    "bail_granted": (
        re.compile(r"取保候审(?:决定书|通知书)"),
        re.compile(r"(?:决定|批准|变更为|依法)[^，。；\n]{0,10}取保候审"),
    ),
    "residential_surveillance_granted": (
        re.compile(r"监视居住(?:决定书|通知书)"),
        re.compile(r"(?:决定|变更为|指定居所|依法)[^，。；\n]{0,10}监视居住"),
    ),
    "pre_litigation_preservation_done": (
        re.compile(r"诉前(?:财产|行为)?保全(?:裁定书?|措施|完毕|完成)"),
    ),
    "preservation_bank_done": (
        re.compile(r"(?:已|完成|依法)?(?:冻结|续冻)[^，。；\n]{0,14}(?:银行)?(?:存款|账户|资金)"),
    ),
    "preservation_movable_done": (
        re.compile(r"(?:已|完成|依法)?(?:查封|扣押|续封)[^，。；\n]{0,14}(?:动产|车辆|机器|设备|货物)"),
    ),
    "preservation_real_estate_done": (
        re.compile(r"(?:已|完成|依法)?(?:查封|冻结|续封|续冻)[^，。；\n]{0,14}(?:不动产|房产|房屋|土地|股权|股份)"),
    ),
    "preservation_lifted": (_PRESERVATION_LIFT_RE,),
    "enforcement_terminated": (_ENFORCEMENT_TERMINATED_RE,),
    "prosecution_review_started": (
        re.compile(r"(?:移送|转送|进入|受理|报送)[^，。；\n]{0,14}审查起诉"),
        re.compile(r"审查起诉(?:阶段|环节|期限|告知书|通知书)"),
        re.compile(r"起诉意见书"),
    ),
    "hearing_scheduled": (
        re.compile(r"(?:定于|将于|拟于|兹定于)[^，。；\n]{0,64}(?:公开)?(?:开庭|庭审|听证|质证|谈话|调解)"),
        re.compile(r"(?:开庭|庭审|听证|谈话)(?:时间|日期)[：:\s]"),
        re.compile(r"(?:进入|参与|参加)(?:异步微法庭|微法庭|互联网法庭|在线)?庭审"),
    ),
    "case_filed": (
        re.compile(r"(?:本院|我院|本委|已于?)[^，。；\n]{0,20}(?:正式)?(?:立案执行|立案受理|立案审查|立案)"),
        re.compile(r"(?:立案受理通知书|受理案件通知书|立案通知书|受理通知书|予以立案|已受理(?:你|您|贵))"),
    ),
    "case_progress_notified": (
        re.compile(r"(?:承办法官|承办人|主审法官|审判员|执行员|书记员|合议庭)(?:组成人员)?(?:已确定|确定为|已分配|变更为|为|[：:])"),
        re.compile(r"(?:财产查控|网络查控|已移送|移送至|转为普通程序|转入普通程序|独任审理|已分案|已结案|诉讼费|保全费|退费|案件进程|合议庭组成人员通知书)"),
    ),
}

_VALID_EVENT_TYPES = frozenset(
    {
        "judgment_served",
        "judgment_effective",
        "enforcement_objection_served",
        "enforcement_notice_served",
        "ruling_served",
        "evidence_notice_served",
        "pleading_served",
        "arbitration_award_served",
        "labor_final_award_served",
        "reconsideration_decision_served",
        "mediation_served",
        "enforcement_terminated",
        "detention_notified",
        "case_transferred_arrest",
        "arrest_executed",
        "bail_granted",
        "residential_surveillance_granted",
        "pre_litigation_preservation_done",
        "prosecution_review_started",
        "hearing_scheduled",
        "case_filed",
        "case_progress_notified",
        "document_served",
        "preservation_bank_done",
        "preservation_movable_done",
        "preservation_real_estate_done",
        "preservation_lifted",
        "enforcement_settlement_signed",
        "performance_expired",
        "admin_act_known",
    }
)


def _guess_event_type(content: str, doc_title_hint: Optional[str], patterns: dict[str, Any]) -> Optional[str]:
    search_space = f"{doc_title_hint or ''} {content}"
    ev_keywords: dict[str, list[str]] = patterns.get("event_type_keywords", {})
    # Check specific procedural docs before generic hearing/service/progress notices
    priority = (
        "judgment_served",
        "judgment_effective",
        "enforcement_objection_served",
        "ruling_served",
        "arbitration_award_served",
        "reconsideration_decision_served",
        "evidence_notice_served",
        "pleading_served",
        "enforcement_notice_served",
        "detention_notified",
        "case_transferred_arrest",
        "arrest_executed",
        "bail_granted",
        "residential_surveillance_granted",
        "pre_litigation_preservation_done",
        "preservation_bank_done",
        "preservation_movable_done",
        "preservation_real_estate_done",
        "preservation_lifted",
        "enforcement_terminated",
        "prosecution_review_started",
        "hearing_scheduled",
    )
    for ev in priority:
        if ev == "ruling_served":
            if any(kw in search_space for kw in ev_keywords.get(ev, [])):
                ruling_ev = classify_ruling_event_type(search_space)
                if ruling_ev:
                    return ruling_ev
                return None
            continue
        if any(kw in search_space for kw in ev_keywords.get(ev, [])):
            if ev == "judgment_served" and is_small_claims_final_judgment(search_space):
                return "judgment_effective"
            if ev == "arbitration_award_served" and is_labor_final_award_text(search_space):
                return "labor_final_award_served"
            return ev
        sem_pats = _SEMANTIC_EVENT_PATTERNS.get(ev)
        if sem_pats and any(p.search(search_space) for p in sem_pats):
            return ev
    if _MEDIATION_DOC_RE.search(search_space):
        return "mediation_served"
    if "执行" in search_space and any(k in search_space for k in ("调查令", "执行通知书", "限期履行")):
        return "enforcement_notice_served"
    if "送达文书" in content or (
        "查收" in content
        and any(
            k in content
            for k in ("法院", "检察", "仲裁", "司法", "文书", "传票", "裁定", "判决", "调解书", "通知书", "调查令", "zxfw")
        )
    ):
        return "document_served"
    for progress_ev in ("case_filed", "case_progress_notified"):
        sem_pats = _SEMANTIC_EVENT_PATTERNS.get(progress_ev)
        if sem_pats and any(p.search(search_space) for p in sem_pats):
            return progress_ev
    return None


def parse_sms_regex(
    content: str,
    *,
    received_at: Optional[datetime] = None,
    sender_number: Optional[str] = None,
) -> dict[str, Any]:
    """Deterministically parse SMS text using ``sms_patterns.json``."""
    patterns = _patterns()
    clean_text = content.strip()
    # Normalize scheme-less known official portal URLs (e.g. "zxfw.court.gov.cn/...") before link extraction
    link_search_text = _BARE_PORTAL_URL_RE.sub(r"https://\1", clean_text)

    # 1. Case number
    case_no_raw = extract_case_number_from_text(clean_text)

    # 2. SMS category & triage item_type
    sms_category = _classify_sms_category(
        link_search_text, patterns, sender_number=sender_number, case_number=case_no_raw
    )
    item_type = "invoice_archive" if sms_category == "invoice" else "judicial_stage_and_doc"

    # 3. Court & invoice links
    court_links: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for link_rule in patterns.get("download_link_patterns", []):
        pat = link_rule.get("pattern")
        if not pat:
            continue
        for m in re.finditer(pat, link_search_text):
            url = m.group(0).rstrip(_TRAILING_PUNCT)
            if url in seen_urls or _is_bare_portal_homepage(url):
                continue
            seen_urls.add(url)
            court_links.append(
                {
                    "domain": link_rule.get("canonical_domain") or link_rule.get("domain"),
                    "description": link_rule.get("description"),
                    "tier": link_rule.get("tier", 2),
                    "download_strategy": link_rule.get("download_strategy", "playwright"),
                    "url": url,
                    "params": _extract_url_params(url),
                }
            )

    # Generic http link fallback for 12309 / arbitration / court notices not matching fixed portals
    if sms_category in ("court_service", "procuratorate_12309", "arbitration") and not court_links:
        for m in re.finditer(r"https?://[^\s<>'\"\u4e00-\u9fa5，。；：！？（）【】《》、]+", link_search_text):
            url = m.group(0).rstrip(_TRAILING_PUNCT)
            if url in seen_urls or _is_bare_portal_homepage(url):
                continue
            ctx_before = link_search_text[max(0, m.start() - 24) : m.start()]
            if _NON_DELIVERY_LINK_CTX_RE.search(ctx_before) or _NON_DELIVERY_LINK_PATH_RE.search(url):
                continue
            seen_urls.add(url)
            domain = urlparse(url).netloc.lower() or "generic_portal"
            court_links.append(
                {
                    "domain": domain,
                    "description": "电子送达直链" if sms_category != "arbitration" else "仲裁电子送达链接",
                    "tier": 1,
                    "download_strategy": "direct_or_playwright",
                    "url": url,
                    "params": _extract_url_params(url),
                }
            )

    invoice_links: list[dict[str, Any]] = []
    for inv_rule in patterns.get("invoice_link_patterns", []):
        pat = inv_rule.get("pattern")
        if not pat:
            continue
        for m in re.finditer(pat, link_search_text):
            url = m.group(0).rstrip(_TRAILING_PUNCT)
            if url in seen_urls:
                continue
            seen_urls.add(url)
            invoice_links.append(
                {
                    "provider": inv_rule.get("provider"),
                    "description": inv_rule.get("description"),
                    "url": url,
                }
            )

    # Generic http link fallback if invoice SMS has a link not matching known patterns
    if sms_category == "invoice" and not invoice_links:
        for m in re.finditer(r"https?://[^\s<>'\"\u4e00-\u9fa5，。；：！？（）【】《》、]+", link_search_text):
            url = m.group(0).rstrip(_TRAILING_PUNCT)
            if url not in seen_urls:
                seen_urls.add(url)
                invoice_links.append({"provider": "generic", "description": "电子发票链接", "url": url})

    # 4. Extraction code / account credentials
    extraction_code: Optional[str] = None
    for pat in patterns.get("extraction_code_patterns", []):
        m_code = re.search(pat, clean_text)
        if m_code:
            extraction_code = m_code.group(1).strip()
            break

    account: Optional[str] = None
    password: Optional[str] = None
    m_acct = re.search(r"账号\s*(\d{12,20})", clean_text)
    if m_acct:
        account = m_acct.group(1)
    m_pwd = re.search(r"(?:默认密码|密码)[：:]\s*([0-9A-Za-z]+)", clean_text)
    if m_pwd:
        password = m_pwd.group(1)

    # 5. Agency & semantic entities
    agency = _extract_agency(clean_text, patterns)
    doc_title_hint = _extract_doc_title_hint(clean_text)
    client_hint = _extract_client_hint(clean_text, patterns)
    opponent_name = None if sms_category == "invoice" else _extract_opponent_name_sms(clean_text, patterns)
    if opponent_name and client_hint and opponent_name == client_hint:
        opponent_name = None
    sms_recipient_name = (
        None if (sms_category == "invoice" or client_hint) else _extract_sms_recipient_name(clean_text, patterns)
    )
    sms_recipient_is_agent = bool(sms_recipient_name and _SMS_AGENT_ROLE_CTX_RE.search(clean_text))
    judge_name, judge_phone = (
        (None, None) if sms_category == "invoice" else _extract_judge_info_sms(clean_text)
    )
    charge_name = _extract_charge_name(clean_text)
    cause_of_action = _extract_cause_of_action_sms(clean_text)
    case_category_guess = _guess_case_category(clean_text, case_no_raw, patterns)
    if case_category_guess and case_category_guess != "criminal":
        charge_name = None
    event_type_guess = (
        None
        if sms_category == "invoice"
        else _guess_event_type(clean_text, doc_title_hint, patterns)
    )
    hearing_time = (
        None
        if sms_category == "invoice"
        else _extract_hearing_time_iso(
            clean_text,
            patterns,
            event_type_guess=event_type_guess,
            received_at=received_at,
        )
    )
    hearing_location = (
        None
        if sms_category == "invoice"
        else _extract_hearing_location_sms(clean_text)
    )
    event_date = _extract_event_date_iso(clean_text, fallback_dt=received_at)
    invoice_meta = _extract_sms_invoice_preview(clean_text) if sms_category == "invoice" else None

    suggested_stage = None
    if case_category_guess and event_type_guess:
        suggested_stage = _SUGGESTED_STAGE_BY_EVENT.get((case_category_guess, event_type_guess))

    result: dict[str, Any] = {
        "sms_category": sms_category,
        "item_type": item_type,
        "case_number": case_no_raw,
        "case_category_guess": case_category_guess,
        "agency": agency,
        "event_type_guess": event_type_guess,
        "event_date": event_date,
        "hearing_time": hearing_time,
        "hearing_location": hearing_location,
        "doc_title_hint": doc_title_hint,
        "client_hint": client_hint,
        "charge_name": charge_name,
        "cause_of_action": cause_of_action,
        "suggested_stage": suggested_stage,
        "court_links": court_links,
        "invoice_links": invoice_links,
        "extraction_code": extraction_code,
        "account": account,
        "password": password,
        "llm_assisted": False,
    }
    if sms_recipient_name:
        result["sms_recipient_name"] = sms_recipient_name
    if sms_recipient_is_agent:
        result["sms_recipient_is_agent"] = True
    if opponent_name:
        result["opponent_name"] = opponent_name
    if judge_name:
        result["judge_name"] = judge_name
    if judge_phone:
        result["judge_phone"] = judge_phone
    if invoice_meta is not None:
        result["invoice_meta"] = invoice_meta
    return result


async def parse_sms_with_optional_llm(
    content: str,
    *,
    received_at: Optional[datetime] = None,
    llm_client: Optional[UniversalLLMClient] = None,
    pre_parsed: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Run deterministic regex extraction first (or reuse ``pre_parsed``), falling back to LLM only for missing facts."""
    parsed = dict(pre_parsed) if pre_parsed is not None else parse_sms_regex(content, received_at=received_at)

    needs_llm = parsed["sms_category"] != "invoice" and (
        parsed["event_type_guess"] is None or parsed["case_number"] is None
    )
    if not needs_llm:
        return parsed

    client = llm_client or UniversalLLMClient()
    if not client.is_enabled:
        return parsed

    system_prompt = (
        "你是中国律所案件分拣助手。只做客观事实抽取，禁止推算任何法定截止日。"
        "严格输出单个 JSON 对象，可包含字段："
        "case_number, case_category_guess (civil|criminal|administrative|labor_arbitration|commercial_arb|enforcement|non_litigation), "
        "agency, event_type_guess, hearing_time (ISO8601 或 null), client_hint, doc_title_hint, suggested_stage。"
        "无法确认的字段填 null。"
    )
    llm_data = await client.extract_json(system_prompt=system_prompt, user_prompt=content)
    if not llm_data:
        return parsed

    if not parsed["case_number"] and llm_data.get("case_number"):
        parsed["case_number"] = normalize_case_number(str(llm_data["case_number"]))
    for key in (
        "case_category_guess",
        "agency",
        "event_type_guess",
        "hearing_time",
        "hearing_location",
        "client_hint",
        "charge_name",
        "doc_title_hint",
        "suggested_stage",
    ):
        if not parsed.get(key) and llm_data.get(key):
            val = llm_data[key]
            if isinstance(val, (str, int, float)):
                s_val = str(val).strip()
                if key == "event_type_guess" and s_val not in _VALID_EVENT_TYPES:
                    continue
                if key == "hearing_time":
                    try:
                        dt = datetime.fromisoformat(s_val.replace("Z", "+00:00").replace(" ", "T"))
                        s_val = (
                            dt.replace(tzinfo=SHANGHAI_TZ)
                            if dt.tzinfo is None
                            else dt.astimezone(SHANGHAI_TZ)
                        ).isoformat()
                    except ValueError:
                        continue
                parsed[key] = s_val
    if parsed.get("case_category_guess") not in {c.value for c in CaseCategory}:
        parsed["case_category_guess"] = None
    if not parsed.get("suggested_stage") and parsed.get("case_category_guess") and parsed.get("event_type_guess"):
        parsed["suggested_stage"] = _SUGGESTED_STAGE_BY_EVENT.get(
            (str(parsed["case_category_guess"]), str(parsed["event_type_guess"]))
        )
    parsed["llm_assisted"] = True
    return parsed


@dataclass(frozen=True)
class CaseMatchResult:
    """Outcome of matching a triage payload against accessible cases."""

    case: Optional[Case] = None
    confidence: str = "none"  # exact_case_number | unique_client | ambiguous | none
    candidate_case_ids: list[int] = field(default_factory=list)
    reason: Optional[str] = None


_SUGGESTED_STAGE_BY_SUBTYPE_EVENT: dict[tuple[str, str, str], str] = {
    ("civil", "二审", "pleading_served"): "举证质证",
    ("civil", "二审", "evidence_notice_served"): "举证质证",
    ("civil", "二审", "hearing_scheduled"): "开庭审理",
    ("civil", "二审", "judgment_served"): "裁判生效",
    ("civil", "二审", "judgment_effective"): "裁判生效",
    ("civil", "二审", "mediation_served"): "结案归档",
    ("civil", "二审", "ruling_served"): "裁判生效",
    ("civil", "再审", "case_filed"): "已受理",
    ("civil", "再审", "hearing_scheduled"): "审查听证",
    ("civil", "再审", "judgment_served"): "待裁判",
    ("civil", "再审", "judgment_effective"): "结案归档",
    ("civil", "再审", "mediation_served"): "结案归档",
    ("civil", "再审", "ruling_served"): "待裁判",
    ("criminal", "侦查", "detention_notified"): "侦查阶段(刑拘)",
    ("criminal", "侦查", "case_transferred_arrest"): "审查批捕(黄金37天)",
    ("criminal", "侦查", "arrest_executed"): "继续侦查(逮捕后)",
    ("criminal", "审查起诉", "prosecution_review_started"): "移送审查起诉",
    ("criminal", "刑事一审", "pleading_served"): "收到起诉书",
    ("criminal", "刑事一审", "hearing_scheduled"): "开庭审理",
    ("criminal", "刑事一审", "judgment_served"): "宣判与10日上诉期",
    ("criminal", "刑事一审", "ruling_served"): "宣判与10日上诉期",
    ("criminal", "刑事二审", "hearing_scheduled"): "二审开庭",
    ("criminal", "刑事二审", "judgment_served"): "终审生效归档",
    ("criminal", "刑事二审", "ruling_served"): "终审生效归档",
    ("administrative", "行政复议", "case_filed"): "已受理",
    ("administrative", "行政复议", "reconsideration_decision_served"): "复议决定(15日起诉期)",
    ("administrative", "行政二审", "case_filed"): "已立案",
    ("administrative", "行政二审", "hearing_scheduled"): "开庭审理",
    ("administrative", "行政二审", "judgment_served"): "终审归档",
    ("administrative", "行政二审", "judgment_effective"): "终审归档",
    ("administrative", "行政二审", "mediation_served"): "终审归档",
    ("enforcement", "执行", "enforcement_terminated"): "终本/执行完毕",
    ("enforcement", "财产保全", "case_filed"): "已立案查控",
    ("enforcement", "财产保全", "preservation_bank_done"): "已采取保全/续封盯防",
    ("enforcement", "财产保全", "preservation_movable_done"): "已采取保全/续封盯防",
    ("enforcement", "财产保全", "preservation_real_estate_done"): "已采取保全/续封盯防",
    ("enforcement", "财产保全", "preservation_lifted"): "续保/解保处理",
    ("enforcement", "财产保全", "enforcement_terminated"): "结案归档",
}


def suggest_stage_for_event(
    case_category: Optional[str],
    event_type: Optional[str],
    *,
    procedure_subtype: Optional[str] = None,
    current_stage: Optional[str] = None,
) -> Optional[str]:
    """Return suggested procedural stage for `(case_category, procedure_subtype, event_type)` without regressing."""
    if not case_category or not event_type:
        return None
    templates = _stage_templates().get("categories", {})
    cat_cfg = templates.get(case_category, {})
    subtypes_map = cat_cfg.get("subtypes", {}) if isinstance(cat_cfg, dict) else {}
    stages: list[str] = list(
        (subtypes_map.get(procedure_subtype) if procedure_subtype else None)
        or cat_cfg.get("stages", [])
    )

    candidate: Optional[str] = None
    if procedure_subtype:
        candidate = _SUGGESTED_STAGE_BY_SUBTYPE_EVENT.get(
            (case_category, procedure_subtype, event_type)
        )
    if candidate is None:
        fallback = _SUGGESTED_STAGE_BY_EVENT.get((case_category, event_type))
        if fallback and (not stages or fallback in stages):
            candidate = fallback

    if not candidate:
        return None
    if stages and current_stage in stages and candidate in stages:
        if stages.index(candidate) <= stages.index(current_stage):
            return None
    return candidate


def _case_key_matches_text(key: str, norm_text: str) -> bool:
    if not key or not norm_text:
        return False
    if key.endswith("号"):
        return key in norm_text
    return bool(re.search(rf"{re.escape(key)}(?!\d)", norm_text))


def match_case_with_confidence(
    session: Session,
    user: User,
    parsed: dict[str, Any],
    extra_text: str = "",
) -> CaseMatchResult:
    """Find matching accessible ``Case``(s) and return match confidence for auto-archiving."""
    accessible_ids = get_accessible_case_ids_filter(user, session)
    if not accessible_ids:
        return CaseMatchResult(confidence="none", reason="当前无可用在办案件")

    candidates = list(session.exec(select(Case).where(col(Case.id).in_(accessible_ids))).all())
    if not candidates:
        return CaseMatchResult(confidence="none", reason="当前无可用在办案件")

    active_candidates = [c for c in candidates if not c.is_archived]
    pool = active_candidates or candidates

    target_case_no = normalize_case_number(parsed.get("case_number"))
    inv_meta = parsed.get("invoice_meta") if isinstance(parsed.get("invoice_meta"), dict) else {}
    combined_parts = [
        str(parsed.get("client_hint") or "").strip(),
        str(parsed.get("client_name_guess") or "").strip(),
        str(inv_meta.get("buyer_name") or "").strip(),
        str(inv_meta.get("remark") or "").strip(),
        (extra_text or "").strip(),
    ]
    combined = " ".join(p for p in combined_parts if p).strip()
    norm_combined = normalize_case_number(combined) or ""

    # 1. Exact & prefix/bracket-normalized case_number match (prefer active cases)
    exact_matches: list[Case] = []
    if target_case_no:
        target_keys = _case_number_match_keys(target_case_no)
        exact_matches = [
            c for c in active_candidates if normalize_case_number(c.case_number) == target_case_no
        ]
        if not exact_matches:
            exact_matches = [
                c for c in active_candidates if bool(_case_number_match_keys(c.case_number) & target_keys)
            ]
        if not exact_matches:
            exact_matches = [
                c
                for c in candidates
                if normalize_case_number(c.case_number) == target_case_no
                or bool(_case_number_match_keys(c.case_number) & target_keys)
            ]
    elif norm_combined:
        exact_matches = [
            c
            for c in pool
            if c.case_number
            and any(_case_key_matches_text(k, norm_combined) for k in _case_number_match_keys(c.case_number))
        ]

    if len(exact_matches) == 1:
        return CaseMatchResult(case=exact_matches[0], confidence="exact_case_number")
    if len(exact_matches) > 1:
        return CaseMatchResult(
            case=None,
            confidence="ambiguous",
            candidate_case_ids=[c.id for c in exact_matches if c.id is not None],
            reason="案号命中多个案件，请人工确认归属案件",
        )

    # 2. Client name & corporate short-alias match among active cases
    if combined:
        compact_combined = re.sub(r"[\s()（）]+", "", combined)
        client_matches = [
            c
            for c in active_candidates
            if c.client_name
            and len(c.client_name.strip()) >= 2
            and (
                c.client_name.strip() in combined
                or re.sub(r"[\s()（）]+", "", c.client_name) in compact_combined
            )
        ]
        if len(client_matches) == 1:
            return CaseMatchResult(case=client_matches[0], confidence="unique_client")
        if len(client_matches) > 1:
            return CaseMatchResult(
                case=None,
                confidence="ambiguous",
                candidate_case_ids=[c.id for c in client_matches if c.id is not None],
                reason=f"委托人「{client_matches[0].client_name}」名下有 {len(client_matches)} 个在办案件，请人工指定归属",
            )

        buyer_name = str(inv_meta.get("buyer_name") or "").strip()
        buyer_stripped = _strip_company_suffixes(buyer_name) if buyer_name else ""
        alias_matches: list[Case] = []
        for c in active_candidates:
            if not c.client_name:
                continue
            aliases = _client_short_aliases(c.client_name)
            hit = any(alias in compact_combined for alias in aliases)
            if not hit and len(buyer_stripped) >= 3:
                hit = buyer_stripped in _strip_company_suffixes(c.client_name)
            if hit:
                alias_matches.append(c)
        if len(alias_matches) == 1:
            return CaseMatchResult(
                case=alias_matches[0],
                confidence="unique_client_alias",
                reason="按委托人企业简称唯一匹配",
            )
        if len(alias_matches) > 1:
            return CaseMatchResult(
                case=None,
                confidence="ambiguous",
                candidate_case_ids=[c.id for c in alias_matches if c.id is not None],
                reason=f"简称命中 {len(alias_matches)} 个在办案件，请人工确认归属",
            )

        opponent_matches = [
            c
            for c in active_candidates
            if c.opponent_name
            and len(c.opponent_name.strip()) >= 2
            and (
                c.opponent_name.strip() in combined
                or re.sub(r"[\s()（）]+", "", c.opponent_name) in compact_combined
            )
        ]
        if len(opponent_matches) == 1:
            return CaseMatchResult(
                case=opponent_matches[0],
                confidence="unique_opponent",
                reason="仅匹配到对方当事人名称，建议人工核对案件归属",
            )
        if len(opponent_matches) > 1:
            return CaseMatchResult(
                case=None,
                confidence="ambiguous",
                candidate_case_ids=[c.id for c in opponent_matches if c.id is not None],
                reason="对方当事人命中多个在办案件，请人工指定归属",
            )

    return CaseMatchResult(confidence="none", reason="未匹配到在办案件，请人工选择或新建案件")


def match_case_for_user(
    session: Session,
    user: User,
    parsed: dict[str, Any],
    extra_text: str = "",
) -> Optional[Case]:
    """Find the best matching accessible ``Case`` for a triage item."""
    return match_case_with_confidence(session, user, parsed, extra_text=extra_text).case


def suggest_stage_options(category: Optional[str]) -> list[str]:
    """Return ordered stage list for a category from ``stage_templates.json``."""
    templates = _stage_templates()
    cats = templates.get("categories", {})
    if category and category in cats:
        return list(cats[category].get("stages", []))
    return []
