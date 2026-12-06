"""Configuration service for AgentConfig (DB single-row + .env fallback + key encryption)."""

from __future__ import annotations

import ipaddress
import secrets
import socket
from typing import Any, Optional
from urllib.parse import urlparse

from sqlmodel import Session, select

from app.agent.crypto import (
    ApiKeyCryptoError,
    decrypt_api_key,
    encrypt_api_key,
    mask_api_key,
)
from app.agent.schemas import (
    ALLOWED_PROTOCOLS,
    ALLOWED_THINKING_LEVELS,
    THINKING_LEVEL_LABELS,
    AgentAdminConfigRead,
    AgentStatusRead,
    AvailableModelItem,
    ModelConfig,
    ProtocolType,
    ProviderConfig,
    ProviderConfigInput,
    ProviderConfigPublic,
    ResolvedModel,
    ThinkingLevel,
    ThinkingLevelOption,
    normalize_thinking_level,
)
from app.config import Settings, get_settings
from app.models.entities import AgentConfig, utcnow

DEFAULT_BASE_URLS: dict[ProtocolType, str] = {
    "openai_responses": "https://api.openai.com/v1",
    "openai_compatible": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
}

_CLOUD_METADATA_HOSTS = frozenset(
    {
        "169.254.169.254",
        "169.254.170.2",
        "100.100.100.200",
        "metadata.google.internal",
        "metadata.goog",
        "metadata.azure.internal",
    }
)


def _is_cloud_metadata_or_link_local(ip_str: str) -> bool:
    clean = ip_str.split("%", 1)[0].strip()
    if clean in _CLOUD_METADATA_HOSTS:
        return True
    try:
        ip_obj = ipaddress.ip_address(clean)
    except ValueError:
        return False
    return ip_obj.is_link_local or clean in _CLOUD_METADATA_HOSTS


def validate_provider_base_url(
    base_url: str,
    protocol: ProtocolType,
    *,
    resolve_dns: bool = False,
) -> str:
    """Validate and normalize an LLM provider base URL while blocking cloud metadata SSRF."""
    clean = (base_url or "").strip().rstrip("/")
    if not clean:
        return DEFAULT_BASE_URLS[protocol]

    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("接口地址必须以 http:// 或 https:// 开头")
    if parsed.username or parsed.password:
        raise ValueError("接口地址禁止包含内嵌认证信息")

    host = parsed.hostname.lower().strip("[]")
    if host in _CLOUD_METADATA_HOSTS or _is_cloud_metadata_or_link_local(host):
        raise ValueError("禁止将云元数据或链路本地地址设为模型接口地址")

    if resolve_dns:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError:
            infos = []
        for info in infos:
            if info[4] and _is_cloud_metadata_or_link_local(str(info[4][0])):
                raise ValueError("禁止访问云元数据或链路本地地址")

    return clean


def infer_model_capabilities(model_id: str, protocol: ProtocolType) -> tuple[bool, bool]:
    """Best-effort inference of (supports_thinking, supports_vision) from model ID."""
    mid = (model_id or "").lower()
    supports_thinking = any(
        token in mid
        for token in (
            "o1",
            "o3",
            "o4",
            "gpt-5",
            "reasoner",
            "r1",
            "deepseek-flash",
            "deepseek-v3.2",
            "deepseek-v4",
            "thinking",
            "qwq",
            "qwen3",
            "claude-3-7",
            "claude-3.7",
            "claude-4",
            "claude-sonnet-4",
            "claude-opus-4",
            "claude-haiku-4",
            "gemini-2.5",
            "gemini-3",
            "glm-4.5",
            "glm-4.6",
            "glm-5",
            "glm-z1",
        )
    )
    supports_vision = any(
        token in mid
        for token in (
            "gpt-4o",
            "gpt-4.1",
            "gpt-5",
            "o1",
            "o3",
            "o4",
            "claude-3",
            "claude-4",
            "claude-sonnet-4",
            "claude-opus-4",
            "claude-haiku-4",
            "gemini",
            "vl",
            "vision",
            "qwen2.5-vl",
            "qwen3-vl",
        )
    )
    if protocol == "gemini":
        supports_vision = True
    return supports_thinking, supports_vision


def infer_model_thinking_levels(
    model_id: str,
    protocol: ProtocolType,
    supports_thinking: bool,
) -> list[ThinkingLevel]:
    """Dynamically infer supported thinking levels based on model family and protocol."""
    if not supports_thinking:
        return []

    mid = (model_id or "").strip().lower()
    tail = mid.rsplit("/", 1)[-1]

    # 1. Fixed always-on reasoning models without multi-level effort knobs
    if any(
        token in tail
        for token in (
            "deepseek-reasoner",
            "deepseek-r1",
            "qwq",
            "glm-z1",
            "o1-mini",
            "o1-preview",
        )
    ):
        return ["auto"]

    # 2. Hybrid thinking-toggle models (DeepSeek chat/v3/v4/flash, Qwen3 hybrid, GLM-4.5/4.6/5)
    if (
        "deepseek" in tail
        or ("qwen3" in tail and "thinking" not in tail)
        or any(token in tail for token in ("glm-4.5", "glm-4.6", "glm-5"))
    ):
        return ["auto", "off", "high"]

    # 3. Anthropic Claude family
    if protocol == "anthropic" or "claude" in tail:
        if "opus" in tail and ("4-6" in tail or "4.6" in tail):
            return ["auto", "off", "low", "medium", "high", "max"]
        return ["auto", "off", "low", "medium", "high"]

    # 4. Google Gemini family
    if protocol == "gemini" or "gemini" in tail:
        if "flash" in tail:
            return ["auto", "off", "minimal", "low", "medium", "high"]
        return ["auto", "low", "medium", "high"]

    # 5. OpenAI GPT-5 / o-series family
    if any(token in tail for token in ("gpt-5.2", "gpt-5.3", "gpt-5.4")):
        return ["auto", "low", "medium", "high", "max"]
    if "gpt-5" in tail:
        return ["auto", "minimal", "low", "medium", "high"]
    if any(token in tail for token in ("o3", "o4", "o1")):
        return ["auto", "low", "medium", "high"]

    # 6. Default fallback for other thinking-enabled models
    return ["auto", "low", "medium", "high"]


def resolve_model_thinking_levels(
    model: ModelConfig,
    protocol: ProtocolType,
) -> list[ThinkingLevel]:
    """Return effective thinking levels for a configured model (custom override or inferred)."""
    if not model.supports_thinking:
        return []
    if model.thinking_levels:
        normalized: list[ThinkingLevel] = []
        for raw in model.thinking_levels:
            lvl = normalize_thinking_level(raw)
            if lvl not in normalized:
                normalized.append(lvl)
        if normalized:
            return normalized
    return infer_model_thinking_levels(model.id, protocol, True)


def build_thinking_level_options(
    levels: list[ThinkingLevel],
) -> list[ThinkingLevelOption]:
    """Convert canonical thinking level codes to frontend-ready Chinese option objects."""
    return [
        ThinkingLevelOption(value=lvl, label=THINKING_LEVEL_LABELS[lvl])
        for lvl in levels
        if lvl in ALLOWED_THINKING_LEVELS
    ]


def coerce_thinking_level_for_model(
    requested: Optional[str],
    supported_levels: list[ThinkingLevel],
) -> ThinkingLevel:
    """Normalize a requested thinking level and gracefully fall back if unsupported by model."""
    normalized = normalize_thinking_level(requested)
    if not supported_levels:
        return "auto"
    if normalized in supported_levels:
        return normalized
    if "auto" in supported_levels:
        return "auto"
    return supported_levels[0]


def build_env_fallback_provider(
    *, settings: Optional[Settings] = None
) -> Optional[ProviderConfig]:
    """Build a virtual ProviderConfig from .env settings when DB has no configured providers."""
    cfg = settings or get_settings()
    if cfg.llm_provider == "none":
        return None
    api_key = (cfg.llm_api_key or "").strip()
    model_id = (cfg.llm_model or "").strip()
    if not api_key or not model_id:
        return None

    protocol: ProtocolType = (
        "anthropic" if cfg.llm_provider == "anthropic" else "openai_compatible"
    )
    base_url = validate_provider_base_url(cfg.llm_base_url, protocol, resolve_dns=False)
    supports_thinking, supports_vision = infer_model_capabilities(model_id, protocol)
    return ProviderConfig(
        id="env-default",
        label="环境变量默认模型",
        protocol=protocol,
        base_url=base_url,
        api_key_encrypted=encrypt_api_key(api_key, settings=cfg),
        models=[
            ModelConfig(
                id=model_id,
                label=model_id,
                supports_thinking=supports_thinking,
                supports_vision=supports_vision,
            )
        ],
    )


def _parse_providers(raw: Any) -> list[ProviderConfig]:
    if not isinstance(raw, list):
        return []
    result: list[ProviderConfig] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        protocol = item.get("protocol")
        if protocol not in ALLOWED_PROTOCOLS:
            continue
        try:
            result.append(ProviderConfig.model_validate(item))
        except Exception:  # noqa: BLE001
            continue
    return result


def get_agent_config(
    session: Session,
    *,
    settings: Optional[Settings] = None,
) -> AgentConfig:
    """Fetch the single-row AgentConfig, or return an unsaved default with .env fallback."""
    row = session.exec(select(AgentConfig).order_by(AgentConfig.id)).first()  # type: ignore[arg-type]
    if row is not None:
        return row

    fallback_provider = build_env_fallback_provider(settings=settings)
    providers_json = [fallback_provider.model_dump()] if fallback_provider else []
    default_model_id = (
        fallback_provider.models[0].id
        if fallback_provider and fallback_provider.models
        else None
    )
    return AgentConfig(
        assistant_enabled=False,
        proactive_enabled=False,
        default_model_id=default_model_id,
        providers_json=providers_json,
    )


def get_or_create_agent_config(
    session: Session,
    *,
    settings: Optional[Settings] = None,
) -> AgentConfig:
    """Ensure the single-row AgentConfig exists in DB and return it."""
    row = session.exec(select(AgentConfig).order_by(AgentConfig.id)).first()  # type: ignore[arg-type]
    if row is not None:
        return row
    created = get_agent_config(session, settings=settings)
    session.add(created)
    session.flush()
    return created


def list_providers(
    config: AgentConfig,
    *,
    settings: Optional[Settings] = None,
    use_env_fallback: bool = True,
) -> list[ProviderConfig]:
    """Return parsed ProviderConfig list from AgentConfig (optionally falling back to .env)."""
    providers = _parse_providers(config.providers_json)
    if not providers and use_env_fallback and config.id is None:
        fallback = build_env_fallback_provider(settings=settings)
        if fallback:
            return [fallback]
    return providers


def serialize_admin_config(
    config: AgentConfig,
    *,
    settings: Optional[Settings] = None,
) -> AgentAdminConfigRead:
    """Return a masked admin view of AgentConfig (never exposes raw or encrypted API keys)."""
    providers = list_providers(config, settings=settings)
    public_providers: list[ProviderConfigPublic] = []
    for p in providers:
        has_key = bool((p.api_key_encrypted or "").strip())
        masked = ""
        if has_key:
            try:
                masked = mask_api_key(decrypt_api_key(p.api_key_encrypted, settings=settings))
            except ApiKeyCryptoError:
                masked = "****"
        public_providers.append(
            ProviderConfigPublic(
                id=p.id,
                label=p.label,
                protocol=p.protocol,
                base_url=p.base_url or DEFAULT_BASE_URLS[p.protocol],
                has_api_key=has_key,
                api_key_masked=masked,
                models=p.models,
            )
        )
    return AgentAdminConfigRead(
        assistant_enabled=bool(config.assistant_enabled),
        proactive_enabled=bool(config.proactive_enabled),
        default_model_id=config.default_model_id,
        providers=public_providers,
        updated_by=config.updated_by,
        updated_at=config.updated_at if config.id is not None else None,
    )


def serialize_public_status(
    config: AgentConfig,
    *,
    settings: Optional[Settings] = None,
) -> AgentStatusRead:
    """Return non-sensitive feature switches and available model list for any logged-in user."""
    providers = list_providers(config, settings=settings)
    models: list[AvailableModelItem] = []
    seen_ids: set[str] = set()
    for p in providers:
        for m in p.models:
            # Disambiguate if two providers declare the same raw model ID
            entry_id = m.id if m.id not in seen_ids else f"{p.id}::{m.id}"
            seen_ids.add(entry_id)
            eff_levels = resolve_model_thinking_levels(m, p.protocol)
            models.append(
                AvailableModelItem(
                    id=entry_id,
                    label=m.label,
                    provider_id=p.id,
                    provider_label=p.label,
                    protocol=p.protocol,
                    supports_thinking=m.supports_thinking,
                    supports_vision=m.supports_vision,
                    thinking_levels=build_thinking_level_options(eff_levels),
                )
            )

    default_model_id = config.default_model_id
    valid_ids = {m.id for m in models}
    if default_model_id not in valid_ids:
        default_model_id = models[0].id if models else None

    return AgentStatusRead(
        assistant_enabled=bool(config.assistant_enabled),
        proactive_enabled=bool(config.proactive_enabled),
        default_model_id=default_model_id,
        models=models,
    )


def update_agent_config(
    session: Session,
    *,
    assistant_enabled: Optional[bool] = None,
    proactive_enabled: Optional[bool] = None,
    default_model_id: Optional[str] = None,
    default_model_id_provided: bool = False,
    providers: Optional[list[ProviderConfigInput]] = None,
    updated_by: Optional[int] = None,
    settings: Optional[Settings] = None,
) -> AgentConfig:
    """Update and persist the single-row AgentConfig, preserving omitted API keys."""
    row = get_or_create_agent_config(session, settings=settings)
    existing_map = {p.id: p for p in _parse_providers(row.providers_json)}

    if assistant_enabled is not None:
        row.assistant_enabled = bool(assistant_enabled)
    if proactive_enabled is not None:
        row.proactive_enabled = bool(proactive_enabled)

    if providers is not None:
        stored: list[dict[str, Any]] = []
        used_provider_ids: set[str] = set()
        for item in providers:
            pid = (item.id or "").strip() or f"prov-{secrets.token_hex(4)}"
            if pid in used_provider_ids:
                pid = f"{pid}-{secrets.token_hex(2)}"
            used_provider_ids.add(pid)

            normalized_url = validate_provider_base_url(
                item.base_url, item.protocol, resolve_dns=False
            )
            incoming_key = (item.api_key or "").strip()
            if incoming_key:
                encrypted_key = encrypt_api_key(incoming_key, settings=settings)
            elif pid in existing_map:
                encrypted_key = existing_map[pid].api_key_encrypted
            else:
                encrypted_key = ""

            clean_models: list[ModelConfig] = []
            seen_model_ids: set[str] = set()
            for m in item.models:
                mid = m.id.strip()
                if not mid or mid in seen_model_ids:
                    continue
                seen_model_ids.add(mid)
                custom_levels: Optional[list[ThinkingLevel]] = None
                if m.supports_thinking and m.thinking_levels:
                    deduped: list[ThinkingLevel] = []
                    for raw_lvl in m.thinking_levels:
                        norm_lvl = normalize_thinking_level(raw_lvl)
                        if norm_lvl not in deduped:
                            deduped.append(norm_lvl)
                    if deduped:
                        custom_levels = deduped
                clean_models.append(
                    ModelConfig(
                        id=mid,
                        label=(m.label or mid).strip(),
                        supports_thinking=bool(m.supports_thinking),
                        supports_vision=bool(m.supports_vision),
                        thinking_levels=custom_levels,
                    )
                )

            stored.append(
                ProviderConfig(
                    id=pid,
                    label=item.label.strip(),
                    protocol=item.protocol,
                    base_url=normalized_url,
                    api_key_encrypted=encrypted_key,
                    models=clean_models,
                ).model_dump()
            )
        row.providers_json = stored

    if default_model_id_provided or default_model_id is not None:
        row.default_model_id = (default_model_id or "").strip() or None

    # Validate default_model_id still points to a configured model; fallback to first available
    all_providers = _parse_providers(row.providers_json)
    available_keys: list[str] = []
    seen_keys: set[str] = set()
    for p in all_providers:
        for m in p.models:
            key = m.id if m.id not in seen_keys else f"{p.id}::{m.id}"
            seen_keys.add(key)
            available_keys.append(key)
            available_keys.append(f"{p.id}::{m.id}")
    if row.default_model_id and row.default_model_id not in set(available_keys):
        row.default_model_id = available_keys[0] if available_keys else None
    elif not row.default_model_id and available_keys:
        row.default_model_id = available_keys[0]

    row.updated_by = updated_by
    row.updated_at = utcnow()
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def resolve_model(
    session: Session,
    model_id: Optional[str] = None,
    *,
    settings: Optional[Settings] = None,
) -> Optional[ResolvedModel]:
    """Resolve a requested (or default) model_id into decrypted provider+model credentials."""
    cfg = settings or get_settings()
    config = get_agent_config(session, settings=cfg)
    providers = list_providers(config, settings=cfg)
    if not providers:
        # Also allow .env fallback if DB row exists with empty providers
        fallback = build_env_fallback_provider(settings=cfg)
        if fallback:
            providers = [fallback]
        else:
            return None

    target_id = (model_id or "").strip() or (config.default_model_id or "").strip()

    matched_provider: Optional[ProviderConfig] = None
    matched_model: Optional[ModelConfig] = None

    if target_id:
        if "::" in target_id:
            req_pid, req_mid = target_id.split("::", 1)
            for p in providers:
                if p.id != req_pid:
                    continue
                for m in p.models:
                    if m.id == req_mid:
                        matched_provider = p
                        matched_model = m
                        break
                if matched_model:
                    break
        if matched_model is None:
            for p in providers:
                for m in p.models:
                    if m.id == target_id:
                        matched_provider = p
                        matched_model = m
                        break
                if matched_model:
                    break

    if matched_model is None and not (model_id or "").strip():
        # Fall back to first available model only when caller didn't explicitly ask for an unknown ID
        for p in providers:
            if p.models:
                matched_provider = p
                matched_model = p.models[0]
                break

    if matched_provider is None or matched_model is None:
        return None

    api_key = decrypt_api_key(matched_provider.api_key_encrypted, settings=cfg)
    base_url = validate_provider_base_url(
        matched_provider.base_url, matched_provider.protocol, resolve_dns=False
    )
    timeout_seconds = max(float(cfg.llm_timeout_seconds), 60.0)
    eff_levels = resolve_model_thinking_levels(matched_model, matched_provider.protocol)
    return ResolvedModel(
        provider_id=matched_provider.id,
        provider_label=matched_provider.label,
        protocol=matched_provider.protocol,
        base_url=base_url,
        api_key=api_key,
        model_id=matched_model.id,
        model_label=matched_model.label,
        supports_thinking=matched_model.supports_thinking,
        supports_vision=matched_model.supports_vision,
        thinking_levels=eff_levels,
        timeout_seconds=timeout_seconds,
    )


def resolve_vision_model(
    session: Session,
    *,
    preferred_model_id: Optional[str] = None,
    require_ai_enabled: bool = True,
    settings: Optional[Settings] = None,
) -> Optional[ResolvedModel]:
    """Resolve a vision-capable model (supports_vision=True) for OCR fallback.

    When `require_ai_enabled=True` and both `assistant_enabled` and `proactive_enabled`
    are False, returns None so external LLMs are never invoked while AI switches are off.
    Never returns a model whose `supports_vision` is False.
    """
    cfg = settings or get_settings()
    config = get_agent_config(session, settings=cfg)
    if require_ai_enabled and not config.assistant_enabled and not config.proactive_enabled:
        return None

    providers = list_providers(config, settings=cfg)
    if not providers:
        fallback = build_env_fallback_provider(settings=cfg)
        if fallback:
            providers = [fallback]
        else:
            return None

    timeout_seconds = max(float(cfg.llm_timeout_seconds), 60.0)

    def _build_if_vision(p: ProviderConfig, m: ModelConfig) -> Optional[ResolvedModel]:
        if not m.supports_vision or not (p.api_key_encrypted or "").strip():
            return None
        try:
            api_key = decrypt_api_key(p.api_key_encrypted, settings=cfg)
        except ApiKeyCryptoError:
            return None
        if not api_key:
            return None
        base_url = validate_provider_base_url(p.base_url, p.protocol, resolve_dns=False)
        return ResolvedModel(
            provider_id=p.id,
            provider_label=p.label,
            protocol=p.protocol,
            base_url=base_url,
            api_key=api_key,
            model_id=m.id,
            model_label=m.label,
            supports_thinking=m.supports_thinking,
            supports_vision=True,
            thinking_levels=resolve_model_thinking_levels(m, p.protocol),
            timeout_seconds=timeout_seconds,
        )

    def _find_by_id(target_id: Optional[str]) -> Optional[ResolvedModel]:
        clean = (target_id or "").strip()
        if not clean:
            return None
        if "::" in clean:
            req_pid, req_mid = clean.split("::", 1)
            for p in providers:
                if p.id != req_pid:
                    continue
                for m in p.models:
                    if m.id == req_mid:
                        return _build_if_vision(p, m)
        for p in providers:
            for m in p.models:
                if m.id == clean:
                    resolved = _build_if_vision(p, m)
                    if resolved is not None:
                        return resolved
        return None

    for candidate_id in (preferred_model_id, config.default_model_id):
        found = _find_by_id(candidate_id)
        if found is not None:
            return found

    for p in providers:
        for m in p.models:
            found = _build_if_vision(p, m)
            if found is not None:
                return found

    return None


def resolve_provider_credentials(
    session: Session,
    *,
    provider_id: Optional[str],
    protocol: ProtocolType,
    base_url: str,
    api_key: Optional[str],
    settings: Optional[Settings] = None,
) -> tuple[str, str]:
    """Resolve (normalized_base_url, plaintext_api_key) for admin fetch-models/test actions.

    If api_key is omitted and provider_id refers to an existing stored provider, decrypts
    the persisted key so admins can test or fetch models without re-entering credentials.
    """
    cfg = settings or get_settings()
    normalized_url = validate_provider_base_url(base_url, protocol, resolve_dns=False)
    clean_key = (api_key or "").strip()
    if clean_key:
        return normalized_url, clean_key

    pid = (provider_id or "").strip()
    if pid:
        config = get_agent_config(session, settings=cfg)
        for p in list_providers(config, settings=cfg):
            if p.id == pid and p.api_key_encrypted:
                return normalized_url, decrypt_api_key(p.api_key_encrypted, settings=cfg)
    return normalized_url, ""


def is_assistant_enabled(session: Session) -> bool:
    """Return True if the AI Assistant global master switch is enabled."""
    return bool(get_agent_config(session).assistant_enabled)


def is_proactive_enabled(session: Session) -> bool:
    """Return True if the proactive inbox enrichment master switch is enabled."""
    return bool(get_agent_config(session).proactive_enabled)
