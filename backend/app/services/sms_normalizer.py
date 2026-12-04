"""Cross-platform SMS webhook payload normalizer, signature verifier, and deduplication.

Protocol-only layer (does NOT perform legal semantic classification or noise filtering):
- iOS Shortcuts: raw ``text/plain`` / ``application/octet-stream`` ("Shortcut Input" as File body),
  ``multipart/form-data`` / ``x-www-form-urlencoded`` (Form body), or JSON (including malformed JSON rescue)
- Android ``SMS to URL Forwarder`` (MIT, ``bogkonstantin/android_income_sms_gateway_webhook``):
  default JSON ``{from, text, sentStamp, receivedStamp, sim}``
- Android ``SMS2Webhook`` (MIT) & legacy ``SmsForwarder`` (JSON or form-urlencoded)
- macOS ``MacSMSForwarder`` & generic HTTP webhooks
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default as email_default_policy
from typing import Any, Mapping, Optional
from urllib.parse import parse_qs, unquote_plus
from zoneinfo import ZoneInfo

from app.models.entities import User

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

_CONTENT_KEYS = (
    "content",
    "text",
    "msg",
    "message",
    "body",
    "sms",
    "sms_body",
    "message_content",
)
_SENDER_KEYS = (
    "sender",
    "from",
    "from_number",
    "handle",
    "phone",
    "phone_number",
    "sender_number",
    "address",
    "author",
)
_TIMESTAMP_KEYS = (
    "receivedStamp",
    "received_stamp",
    "receive_time",
    "received_at",
    "timestamp",
    "sentStamp",
    "sent_stamp",
    "date",
    "time",
)
_NESTED_CONTAINER_KEYS = ("data", "payload", "message", "sms", "body")

_PLAIN_SENDER_LINE_RE = re.compile(
    r"^\s*(?:发件人|来自|来源号码|From|Sender)\s*[：:]\s*([^\r\n]{1,64})\r?\n+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_CN_DATETIME_RE = re.compile(
    r"^(\d{4})年(\d{1,2})月(\d{1,2})日\s*(?:(上午|中午|下午|晚上|凌晨)\s*)?(\d{1,2})[:：时](\d{1,2})分?(?:[:：]?(\d{1,2})秒?)?$"
)
_RESCUE_FIELD_RE = re.compile(
    r'"(?P<key>[A-Za-z0-9_]+)"\s*:\s*(?:"(?P<str_val>.*?)"|(?P<num_val>-?\d+(?:\.\d+)?))(?=\s*,\s*"[A-Za-z0-9_]+"\s*:|\s*\})',
    re.DOTALL,
)


@dataclass
class NormalizedSmsPayload:
    client_platform: str
    sender_number: str
    content: str
    received_at: datetime
    shanghai_date: str
    content_hash: str
    dedup_key: str
    timestamp_raw: Optional[str] = None
    signature: Optional[str] = None
    secret_header: Optional[str] = None
    raw_body: bytes = b""
    payload_format: str = "unknown"


def _header_ci(headers: Mapping[str, str], target: str) -> Optional[str]:
    low = target.lower()
    for k, v in headers.items():
        if k.lower() == low:
            cleaned = str(v).strip()
            if cleaned:
                return cleaned
    return None


def _pick_first(data: Mapping[str, Any], keys: tuple[str, ...]) -> Optional[str]:
    for key in keys:
        val = data.get(key)
        if val is None or isinstance(val, (dict, list)):
            continue
        text = str(val).strip()
        if text:
            return text
    return None


def _parse_received_at(raw_ts: Optional[str]) -> datetime:
    if not raw_ts:
        return datetime.now(timezone.utc)
    ts_str = raw_ts.strip()

    # Epoch seconds or milliseconds (int or float string)
    if re.fullmatch(r"\d+(?:\.\d+)?", ts_str):
        num = float(ts_str)
        if num > 10_000_000_000:
            return datetime.fromtimestamp(num / 1000.0, tz=timezone.utc)
        return datetime.fromtimestamp(num, tz=timezone.utc)

    # ISO-8601
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=SHANGHAI_TZ)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass

    # Common slash / hyphen formats
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M",
    ):
        try:
            dt = datetime.strptime(ts_str, fmt).replace(tzinfo=SHANGHAI_TZ)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue

    # Chinese localized datetime (e.g. iOS Shortcuts "Current Date": 2026年12月3日 下午3:30)
    m_cn = _CN_DATETIME_RE.match(ts_str)
    if m_cn:
        year, month, day = int(m_cn.group(1)), int(m_cn.group(2)), int(m_cn.group(3))
        period = m_cn.group(4) or ""
        hour, minute = int(m_cn.group(5)), int(m_cn.group(6))
        second = int(m_cn.group(7) or 0)
        if period in ("下午", "晚上") and hour < 12:
            hour += 12
        elif period == "中午" and hour < 11:
            hour += 12
        elif period == "凌晨" and hour == 12:
            hour = 0
        try:
            dt = datetime(year, month, day, hour, minute, second, tzinfo=SHANGHAI_TZ)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass

    return datetime.now(timezone.utc)


def _escape_unescaped_json_controls(text: str) -> str:
    """Escape raw newline/carriage-return/tab characters inside JSON string literals."""
    out: list[str] = []
    in_string = False
    escaped = False
    for ch in text:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if ch == "\\":
            out.append(ch)
            if in_string:
                escaped = True
            continue
        if ch == '"':
            in_string = not in_string
            out.append(ch)
            continue
        if in_string:
            if ch == "\n":
                out.append("\\n")
                continue
            if ch == "\r":
                out.append("\\r")
                continue
            if ch == "\t":
                out.append("\\t")
                continue
        out.append(ch)
    return "".join(out)


def _flatten_nested_payload(parsed: Any) -> dict[str, Any]:
    if isinstance(parsed, list):
        if not parsed:
            return {}
        if isinstance(parsed[0], dict):
            parsed = parsed[0]
        else:
            joined = "\n".join(str(x).strip() for x in parsed if str(x).strip())
            return {"content": joined} if joined else {}
    if not isinstance(parsed, dict):
        text = str(parsed).strip()
        return {"content": text} if text else {}

    out = dict(parsed)
    has_direct_content = _pick_first(out, _CONTENT_KEYS) is not None
    if not has_direct_content:
        for container_key in _NESTED_CONTAINER_KEYS:
            nested = out.get(container_key)
            if isinstance(nested, dict):
                merged = dict(nested)
                for k, v in out.items():
                    if k != container_key and k not in merged:
                        merged[k] = v
                out = merged
                if _pick_first(out, _CONTENT_KEYS) is not None:
                    break
    return out


def _decode_json_tolerant(text: str) -> tuple[dict[str, Any], str]:
    try:
        return _flatten_nested_payload(json.loads(text)), "json"
    except json.JSONDecodeError:
        pass

    repaired = _escape_unescaped_json_controls(text)
    if repaired != text:
        try:
            return _flatten_nested_payload(json.loads(repaired)), "json_repaired"
        except json.JSONDecodeError:
            pass

    # Rescue key-value pairs from malformed JSON (e.g. unescaped quotes inside iOS Text template)
    rescued: dict[str, Any] = {}
    for m in _RESCUE_FIELD_RE.finditer(text):
        key = m.group("key")
        val = m.group("str_val") if m.group("str_val") is not None else m.group("num_val")
        if val is not None:
            rescued[key] = val.replace('\\"', '"').replace("\\n", "\n").strip()
    if _pick_first(rescued, _CONTENT_KEYS):
        return rescued, "malformed_json_rescued"

    # Last-resort fallback: if non-trivial text was sent with JSON header, preserve raw text instead of losing SMS
    stripped = text.strip()
    if stripped and stripped not in ("{}", "[]", "null", '""'):
        return {"content": stripped}, "malformed_json_fallback"
    return {}, "json_empty"


def _decode_multipart(raw_body: bytes, content_type: str) -> dict[str, Any]:
    header_bytes = (
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode(
            "latin-1", errors="ignore"
        )
    )
    msg = BytesParser(policy=email_default_policy).parsebytes(header_bytes + raw_body)
    if not msg.is_multipart():
        return {}

    fields: dict[str, Any] = {}
    unnamed_parts: list[str] = []
    for part in msg.iter_parts():
        raw_part = part.get_payload(decode=True)
        if raw_part is None:
            val_text = str(part.get_payload() or "").strip()
        elif isinstance(raw_part, bytes):
            charset = part.get_content_charset() or "utf-8"
            val_text = raw_part.decode(charset, errors="replace").strip()
        else:
            val_text = str(raw_part).strip()
        if not val_text:
            continue
        name = part.get_param("name", header="content-disposition")
        if isinstance(name, str) and name.strip():
            fields[name.strip()] = val_text
        else:
            unnamed_parts.append(val_text)

    if unnamed_parts and not _pick_first(fields, _CONTENT_KEYS):
        fields["content"] = "\n".join(unnamed_parts)
    return fields


def _parse_plain_text_envelope(text: str) -> dict[str, Any]:
    m_sender = _PLAIN_SENDER_LINE_RE.match(text)
    if m_sender:
        sender = m_sender.group(1).strip()
        body = m_sender.group(2).strip()
        if body:
            return {"sender": sender, "content": body}
    return {"content": text}


def _decode_raw_body(raw_body: bytes, content_type: str) -> tuple[dict[str, Any], str]:
    ct = (content_type or "").lower()
    if not raw_body:
        return {}, "empty"

    if "multipart/form-data" in ct:
        parsed_mp = _decode_multipart(raw_body, content_type)
        if parsed_mp:
            return parsed_mp, "multipart"

    text = raw_body.decode("utf-8", errors="replace").strip()
    if not text:
        return {}, "empty"

    if "application/json" in ct or text.startswith("{") or text.startswith("["):
        return _decode_json_tolerant(text)

    if "application/x-www-form-urlencoded" in ct:
        qs = parse_qs(text, keep_blank_values=False)
        parsed_form = {k: v[0] for k, v in qs.items() if v}
        if parsed_form:
            return parsed_form, "form_urlencoded"

    # Untyped form-urlencoded fallback: only when an explicit SMS key is present (never break court URLs)
    if "=" in text and "&" in text and "{" not in text and not text.startswith(("【", "[")):
        qs = parse_qs(text, keep_blank_values=False)
        parsed_form = {k: v[0] for k, v in qs.items() if v}
        if any(k in parsed_form for k in _CONTENT_KEYS):
            return parsed_form, "form_urlencoded_inferred"

    return _parse_plain_text_envelope(text), "plain_text"


def _infer_platform(
    explicit_platform: Optional[str],
    payload: Mapping[str, Any],
    headers: Mapping[str, str],
    payload_format: str,
) -> str:
    if explicit_platform:
        norm = explicit_platform.strip().lower()
        aliases = {
            "ios": "ios_shortcuts",
            "ios_shortcuts": "ios_shortcuts",
            "shortcuts": "ios_shortcuts",
            "mac": "mac_relay",
            "mac_relay": "mac_relay",
            "macsmsforwarder": "mac_relay",
            "android": "android_sms_webhook",
            "android_sms_webhook": "android_sms_webhook",
            "sms_to_url": "android_sms_webhook",
            "sms2webhook": "android_sms_webhook",
            "android_smsforwarder": "android_smsforwarder",
            "smsforwarder": "android_smsforwarder",
        }
        return aliases.get(norm, norm)

    if any(k in payload for k in ("receivedStamp", "sentStamp", "received_stamp", "sent_stamp")):
        return "android_sms_webhook"
    if any(k in payload for k in ("sign", "sim_slot", "receive_time")):
        return "android_smsforwarder"
    if "handle" in payload:
        return "mac_relay"

    ua = (_header_ci(headers, "user-agent") or "").lower()
    if any(tok in ua for tok in ("shortcuts", "backgroundshortcutrunner", "cfnetwork")):
        return "ios_shortcuts"
    if "okhttp" in ua or "android" in ua:
        return "android_sms_webhook"

    if payload_format in ("plain_text", "multipart") or any(k in payload for k in _CONTENT_KEYS):
        return "ios_shortcuts"
    return "unknown"


def compute_sms_hashes(
    receiver_user_id: int,
    content: str,
    received_at: datetime,
) -> tuple[str, str, str]:
    """Compute ``(shanghai_date, content_hash, dedup_key)`` using Asia/Shanghai date boundary."""
    clean_content = content.strip()
    dt_utc = received_at if received_at.tzinfo else received_at.replace(tzinfo=timezone.utc)
    shanghai_date = dt_utc.astimezone(SHANGHAI_TZ).date().isoformat()
    content_hash = hashlib.sha256(
        f"{receiver_user_id}:{clean_content}".encode("utf-8")
    ).hexdigest()
    dedup_key = hashlib.sha256(
        f"{receiver_user_id}:{clean_content}:{shanghai_date}".encode("utf-8")
    ).hexdigest()
    return shanghai_date, content_hash, dedup_key


def normalize_sms_request(
    *,
    raw_body: bytes,
    content_type: str,
    query_params: Mapping[str, str],
    headers: Mapping[str, str],
    user: User,
) -> NormalizedSmsPayload:
    """Parse multi-platform SMS forwarding payloads into a canonical protocol structure."""
    assert user.id is not None
    payload, payload_format = _decode_raw_body(raw_body, content_type)

    # Allow query params to fill missing fields (or act as body fallback)
    content = _pick_first(payload, _CONTENT_KEYS) or _pick_first(query_params, _CONTENT_KEYS)
    if not content:
        raise ValueError("SMS payload missing non-empty content field")

    sender_number = (
        _pick_first(payload, _SENDER_KEYS)
        or _pick_first(query_params, _SENDER_KEYS)
        or _header_ci(headers, "x-sms-sender")
        or "unknown"
    )
    platform_raw = (
        query_params.get("platform")
        or _pick_first(payload, ("platform", "client_platform"))
        or _header_ci(headers, "x-sms-platform")
    )
    client_platform = _infer_platform(platform_raw, payload, headers, payload_format)

    ts_raw = _pick_first(payload, _TIMESTAMP_KEYS) or _pick_first(query_params, _TIMESTAMP_KEYS)
    received_at = _parse_received_at(ts_raw)
    shanghai_date, content_hash, dedup_key = compute_sms_hashes(
        user.id, content, received_at
    )

    sig = (
        _pick_first(payload, ("sign", "signature"))
        or query_params.get("sign")
        or _header_ci(headers, "x-webhook-signature")
        or _header_ci(headers, "x-sms-sign")
        or _header_ci(headers, "x-signature")
    )
    secret_header = _header_ci(headers, "x-webhook-secret")

    return NormalizedSmsPayload(
        client_platform=client_platform,
        sender_number=sender_number,
        content=content.strip(),
        received_at=received_at,
        shanghai_date=shanghai_date,
        content_hash=content_hash,
        dedup_key=dedup_key,
        timestamp_raw=ts_raw,
        signature=sig,
        secret_header=secret_header,
        raw_body=raw_body,
        payload_format=payload_format,
    )


def verify_hmac_signature(user: User, normalized: NormalizedSmsPayload) -> bool:
    """Validate optional webhook secret when ``user.sms_webhook_secret`` is configured.

    Accepts either:
    1. Direct shared secret via ``X-Webhook-Secret`` header (easy for iOS Shortcuts & Android)
    2. HMAC-SHA256 signatures (SmsForwarder ``{timestamp}\\n{secret}``, content HMAC, or raw body HMAC)
    """
    secret = (user.sms_webhook_secret or "").strip()
    if not secret:
        return True

    secret_bytes = secret.encode("utf-8")

    # 1. Direct header secret (constant-time UTF-8 bytes compare)
    if normalized.secret_header:
        if hmac.compare_digest(normalized.secret_header.encode("utf-8"), secret_bytes):
            return True

    sig = (normalized.signature or "").strip()
    if not sig:
        return False

    candidates: list[str] = []

    # 2a. Legacy Android SmsForwarder v3 style: Base64/hex(HMAC_SHA256(secret, "{timestamp}\n{secret}"))
    if normalized.timestamp_raw:
        ts = normalized.timestamp_raw.strip()
        msg_bytes = f"{ts}\n{secret}".encode("utf-8")
        digest = hmac.new(secret_bytes, msg_bytes, hashlib.sha256).digest()
        candidates.append(base64.b64encode(digest).decode("ascii"))
        candidates.append(digest.hex())

    # 2b. Content HMAC (hex / sha256=hex / base64)
    content_digest = hmac.new(
        secret_bytes, normalized.content.encode("utf-8"), hashlib.sha256
    ).digest()
    candidates.append(content_digest.hex())
    candidates.append(f"sha256={content_digest.hex()}")
    candidates.append(base64.b64encode(content_digest).decode("ascii"))

    # 2c. Raw HTTP body HMAC (compatible with generic webhook signers)
    if normalized.raw_body:
        raw_digest = hmac.new(secret_bytes, normalized.raw_body, hashlib.sha256).digest()
        candidates.append(raw_digest.hex())
        candidates.append(f"sha256={raw_digest.hex()}")
        candidates.append(base64.b64encode(raw_digest).decode("ascii"))

    sig_clean = unquote_plus(sig)
    sig_bytes = sig.encode("utf-8")
    sig_clean_bytes = sig_clean.encode("utf-8")
    return any(
        hmac.compare_digest(sig_bytes, c.encode("utf-8"))
        or hmac.compare_digest(sig_clean_bytes, c.encode("utf-8"))
        for c in candidates
    )
