from __future__ import annotations

import logging
import secrets
from datetime import date, datetime
from pathlib import Path
from typing import Any

from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlmodel import Session, select

from app.api import cases as cases_api
from app.config import get_settings
from app.core.seed import seed_initial_admin
from app.database import engine
from app.models.entities import (
    AuditLog,
    Case,
    CaseCategory,
    CaseEvent,
    CaseMember,
    Deadline,
    DeadlineRule,
    HolidayRollMode,
    RiskLevel,
    User,
)
from app.services import file_bridge
from app.services.deadline_engine import (
    calculate_due_date,
    derive_deadlines_for_event,
    recalculate_rule_deadlines,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _login(client: TestClient, username: str, password: str = "LawTeam@2026") -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _cleanup_case(case_id: int) -> None:
    with Session(engine) as session:
        for dl in session.exec(select(Deadline).where(Deadline.case_id == case_id)).all():
            session.delete(dl)
        for ev in session.exec(select(CaseEvent).where(CaseEvent.case_id == case_id)).all():
            session.delete(ev)
        for m in session.exec(select(CaseMember).where(CaseMember.case_id == case_id)).all():
            session.delete(m)
        for log in session.exec(select(AuditLog).where(AuditLog.case_id == case_id)).all():
            session.delete(log)
        case_obj = session.get(Case, case_id)
        if case_obj is not None:
            session.delete(case_obj)
        session.commit()


def test_dockerignore_and_dockerfile_baseline() -> None:
    backend_ignore = (REPO_ROOT / "backend" / ".dockerignore").read_text(encoding="utf-8")
    for pattern in (".venv", "__pycache__", "*.pyc", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".env", "tests"):
        assert pattern in backend_ignore.splitlines()

    frontend_ignore = (REPO_ROOT / "frontend" / ".dockerignore").read_text(encoding="utf-8")
    for pattern in ("node_modules", "dist", ".vite", "*.log"):
        assert pattern in frontend_ignore.splitlines()

    dockerfile = (REPO_ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim-bookworm" in dockerfile
    assert "libasound2" not in dockerfile
    assert "tesseract-ocr" in dockerfile
    assert "tesseract-ocr-chi-sim" in dockerfile
    assert "playwright install chromium --with-deps" in dockerfile

    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "CASES_ROOT: /app/data/cases" in compose
    assert compose.count("TZ: Asia/Shanghai") >= 2


def test_alembic_config_url_percent_escaping_and_env_example() -> None:
    raw_url = "postgresql+psycopg://lawteam:p%40ss%23word%251@localhost:5432/lawteam"
    cfg = Config()
    cfg.set_main_option("sqlalchemy.url", raw_url.replace("%", "%%"))
    assert cfg.get_main_option("sqlalchemy.url") == raw_url

    alembic_env = (REPO_ROOT / "backend" / "alembic" / "env.py").read_text(encoding="utf-8")
    assert '.replace("%", "%%")' in alembic_env

    conftest_src = (REPO_ROOT / "backend" / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert '.replace("%", "%%")' in conftest_src

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for key in (
        "INITIAL_ADMIN_USERNAME",
        "INITIAL_ADMIN_PASSWORD",
        "INITIAL_ADMIN_FULL_NAME",
        "ALLOW_INTERNAL_WEBHOOK_HOSTS",
        "%40",
    ):
        assert key in env_example


class _EmptyUsersSessionStub:
    """Minimal Session stub whose `exec(...).first()` returns None (empty users table)."""

    class _ExecResult:
        def first(self) -> None:
            return None

    def exec(self, *_args: Any, **_kwargs: Any) -> _ExecResult:
        return self._ExecResult()


def test_seed_initial_admin_warns_on_prod_empty_db_without_env(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("INITIAL_ADMIN_USERNAME", "")
    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", "")
    get_settings.cache_clear()
    try:
        with caplog.at_level(logging.WARNING, logger="app.core.seed"):
            created = seed_initial_admin(_EmptyUsersSessionStub())  # type: ignore[arg-type]
        assert created is None
        assert any(
            "INITIAL_ADMIN_USERNAME" in rec.message and "INITIAL_ADMIN_PASSWORD" in rec.message
            for rec in caplog.records
        )
    finally:
        get_settings.cache_clear()


def test_seed_initial_admin_rejects_password_over_72_utf8_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("INITIAL_ADMIN_USERNAME", "prod_admin")
    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", "密" * 25)  # 75 UTF-8 bytes
    get_settings.cache_clear()
    try:
        with pytest.raises(ValueError, match="INITIAL_ADMIN_PASSWORD"):
            seed_initial_admin(_EmptyUsersSessionStub())  # type: ignore[arg-type]
    finally:
        get_settings.cache_clear()


def test_build_case_folder_rel_path_reserves_and_avoids_existing_paths(
    isolated_cases_root: Path,
) -> None:
    p1 = file_bridge.build_case_folder_rel_path(
        case_number="(2026)京0105民初100号",
        client_name="张三",
        case_title="合同纠纷",
        year=2026,
    )
    assert (isolated_cases_root / p1).is_dir()

    # Second call atomically avoids disk collision and creates _2
    p2 = file_bridge.build_case_folder_rel_path(
        case_number="(2026)京0105民初100号",
        client_name="张三",
        case_title="合同纠纷",
        year=2026,
    )
    assert p2 != p1
    assert p2.endswith("_2")
    assert (isolated_cases_root / p2).is_dir()

    # Third call avoids existing_paths even if _3 is not present on disk
    p3_candidate = f"{p1}_3"
    p4 = file_bridge.build_case_folder_rel_path(
        case_number="(2026)京0105民初100号",
        client_name="张三",
        case_title="合同纠纷",
        year=2026,
        existing_paths={p1, p2, p3_candidate},
    )
    assert p4 == f"{p1}_4"
    assert (isolated_cases_root / p4).is_dir()

    # release_empty_reserved_folder removes empty dir safely
    assert file_bridge.release_empty_reserved_folder(p4) is True
    assert not (isolated_cases_root / p4).exists()

    # release_empty_reserved_folder refuses to remove non-empty dir
    marker = isolated_cases_root / p1 / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    assert file_bridge.release_empty_reserved_folder(p1) is False
    assert marker.exists()

    # reserve_on_disk=False skips mkdir
    p_no_reserve = file_bridge.build_case_folder_rel_path(
        case_number="(2026)京0105民初100号",
        client_name="张三",
        case_title="合同纠纷",
        year=2026,
        existing_paths={p1, p2},
        reserve_on_disk=False,
    )
    assert p_no_reserve == p3_candidate
    assert not (isolated_cases_root / p_no_reserve).exists()


def test_create_case_avoids_db_folder_collision_and_cleans_up_on_error(
    client: TestClient, isolated_cases_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = _login(client, "partner_admin")
    tag = secrets.token_hex(3)
    case_payload = {
        "case_title": f"目录唯一测试_{tag}",
        "case_number": f"(2026)沪0101民初{tag}号",
        "case_category": "civil",
        "client_name": "测试客户",
    }
    created_ids: list[int] = []
    try:
        r1 = client.post("/api/cases", json=case_payload, headers=headers)
        assert r1.status_code == 201, r1.text
        c1 = r1.json()["case"]
        created_ids.append(c1["id"])
        folder1 = c1["folder_rel_path"]

        # Simulate NAS deleting an empty directory while DB row still holds folder1
        assert file_bridge.remove_empty_case_directory(folder1) is True
        assert not (isolated_cases_root / folder1).exists()

        # Creating a second case with same metadata must still avoid folder1 via DB check
        r2 = client.post("/api/cases", json=case_payload, headers=headers)
        assert r2.status_code == 201, r2.text
        c2 = r2.json()["case"]
        created_ids.append(c2["id"])
        folder2 = c2["folder_rel_path"]
        assert folder2 != folder1
        assert folder2.endswith("_2")

        # Simulate DB failure before commit -> newly reserved empty directory must be released
        err_tag = secrets.token_hex(3)
        err_payload = {
            "case_title": f"回滚清理测试_{err_tag}",
            "case_number": f"(2026)沪0101民初{err_tag}号",
            "case_category": "civil",
            "client_name": "回滚客户",
        }
        year_dir = isolated_cases_root / str(datetime.now(get_settings().tz).year)
        before_dirs = set(p.name for p in year_dir.iterdir()) if year_dir.exists() else set()

        def _boom(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("simulated db error")

        monkeypatch.setattr(cases_api, "record_audit_log", _boom)
        with pytest.raises(RuntimeError, match="simulated db error"):
            client.post("/api/cases", json=err_payload, headers=headers)

        after_dirs = set(p.name for p in year_dir.iterdir()) if year_dir.exists() else set()
        assert after_dirs == before_dirs
    finally:
        for cid in created_ids:
            _cleanup_case(cid)


def test_create_rule_rejects_empty_and_custom_code(client: TestClient) -> None:
    headers = _login(client, "partner_admin")
    base_payload = {
        "name": "测试非法编码规则",
        "case_category": "civil",
        "trigger_event_type": "judgment_served",
        "duration_value": 15,
        "duration_unit": "days",
        "holiday_roll_mode": "roll_workday",
        "legal_basis": "测试依据",
    }
    for bad_code in ("", "   ", "CUSTOM", "custom"):
        resp = client.post(
            "/api/rules",
            json={**base_payload, "rule_code": bad_code},
            headers=headers,
        )
        assert resp.status_code == 400, f"Expected 400 for {bad_code!r}, got {resp.status_code}"


def test_recalculate_rule_deadlines_isolated_to_target_rule(client: TestClient) -> None:
    headers = _login(client, "partner_admin")
    tag = secrets.token_hex(4).upper()
    event_type = f"audit_evt_{tag.lower()}"
    code_a = f"AUDIT_RULE_A_{tag}"
    code_b = f"AUDIT_RULE_B_{tag}"

    case_id: int | None = None
    rule_ids: list[int] = []
    try:
        rc = client.post(
            "/api/cases",
            json={
                "case_title": f"单规则重算隔离_{tag}",
                "case_number": f"(2026)粤0304民初{tag}号",
                "case_category": "civil",
                "client_name": "隔离测试人",
            },
            headers=headers,
        )
        assert rc.status_code == 201, rc.text
        case_id = rc.json()["case"]["id"]
        assert case_id is not None

        with Session(engine) as session:
            admin = session.exec(select(User).where(User.username == "partner_admin")).first()
            assert admin is not None and admin.id is not None
            case_obj = session.get(Case, case_id)
            assert case_obj is not None

            rule_a = DeadlineRule(
                rule_code=code_a,
                name="测试规则A",
                case_category=CaseCategory.CIVIL,
                trigger_event_type=event_type,
                duration_value=10,
                duration_unit="days",
                holiday_roll_mode=HolidayRollMode.CALENDAR_EXACT,
                legal_basis="法条A",
                risk_level=RiskLevel.HIGH,
                is_system_builtin=False,
                is_enabled=True,
            )
            rule_b = DeadlineRule(
                rule_code=code_b,
                name="测试规则B",
                case_category=CaseCategory.CIVIL,
                trigger_event_type=event_type,
                duration_value=20,
                duration_unit="days",
                holiday_roll_mode=HolidayRollMode.CALENDAR_EXACT,
                legal_basis="法条B",
                risk_level=RiskLevel.NORMAL,
                is_system_builtin=False,
                is_enabled=True,
            )
            session.add(rule_a)
            session.add(rule_b)
            session.flush()
            assert rule_a.id is not None and rule_b.id is not None
            rule_ids.extend([rule_a.id, rule_b.id])

            ev = CaseEvent(
                case_id=case_id,
                event_type=event_type,
                event_date=date(2026, 4, 1),
                created_by=admin.id,
            )
            session.add(ev)
            session.flush()

            derive_deadlines_for_event(session, case_obj, ev)
            session.commit()

            # Mutate rule_a (10 -> 15) and disable rule_b + change its duration (20 -> 35),
            # then recalculate ONLY rule_a.
            rule_a.duration_value = 15
            rule_b.duration_value = 35
            rule_b.is_enabled = False
            session.add(rule_a)
            session.add(rule_b)
            session.flush()

            stats = recalculate_rule_deadlines(session, rule_a)
            session.commit()

            assert stats["updated_deadlines_count"] == 1
            assert stats["created_deadlines_count"] == 0

            dl_a = session.exec(
                select(Deadline).where(Deadline.case_id == case_id, Deadline.rule_code == code_a)
            ).first()
            dl_b = session.exec(
                select(Deadline).where(Deadline.case_id == case_id, Deadline.rule_code == code_b)
            ).first()
            assert dl_a is not None and dl_a.due_date == date(2026, 4, 16)
            # Sibling rule_b deadline MUST NOT be modified or deleted by recalculating rule_a
            assert dl_b is not None and dl_b.due_date == date(2026, 4, 21)

            # Manual override on rule_a must remain immutable on subsequent recalc
            dl_a.is_manual_override = True
            dl_a.due_date = date(2026, 5, 1)
            session.add(dl_a)
            rule_a.duration_value = 25
            session.add(rule_a)
            session.flush()

            stats2 = recalculate_rule_deadlines(session, rule_a)
            session.commit()
            assert stats2["skipped_manual_override_count"] == 1
            session.refresh(dl_a)
            assert dl_a.due_date == date(2026, 5, 1)
    finally:
        if case_id is not None:
            _cleanup_case(case_id)
        if rule_ids:
            with Session(engine) as session:
                for rid in rule_ids:
                    r = session.get(DeadlineRule, rid)
                    if r is not None:
                        session.delete(r)
                session.commit()


def test_calculate_due_date_out_of_calendar_year_warns() -> None:
    # 2026-10-02 + 2 years -> 2028-10-02 (Monday, beyond chinese_calendar range)
    calc_wkday = calculate_due_date(
        event_date=date(2026, 10, 2),
        duration_value=2,
        duration_unit="years",
        holiday_roll_mode=HolidayRollMode.ROLL_FORWARD_WORKDAY,
    )
    assert calc_wkday.due_date == date(2028, 10, 2)
    assert calc_wkday.roll_reason is not None
    assert "超出内置节假日表范围" in calc_wkday.roll_reason
    assert "人工复核" in calc_wkday.roll_reason

    # 2026-10-01 + 2 years -> 2028-10-01 (Sunday -> rolls to 2028-10-02 Monday) with warning
    calc_wkend = calculate_due_date(
        event_date=date(2026, 10, 1),
        duration_value=2,
        duration_unit="years",
        holiday_roll_mode=HolidayRollMode.ROLL_FORWARD_WORKDAY,
    )
    assert calc_wkend.due_date == date(2028, 10, 2)
    assert calc_wkend.roll_reason is not None
    assert "超出内置节假日表范围" in calc_wkend.roll_reason

    # NO_ROLL_CUSTODY should not emit holiday table fallback warning
    calc_custody = calculate_due_date(
        event_date=date(2026, 10, 2),
        duration_value=2,
        duration_unit="years",
        holiday_roll_mode=HolidayRollMode.NO_ROLL_CUSTODY,
    )
    assert calc_custody.roll_reason is not None
    assert "超出内置节假日表范围" not in calc_custody.roll_reason

    # In-range normal workday keeps roll_reason clean (None)
    calc_normal = calculate_due_date(
        event_date=date(2026, 4, 1),
        duration_value=9,
        duration_unit="days",
        holiday_roll_mode=HolidayRollMode.ROLL_FORWARD_WORKDAY,
    )
    assert calc_normal.due_date == date(2026, 4, 10)
    assert calc_normal.roll_reason is None


def test_user_password_policy_on_create_and_update(client: TestClient) -> None:
    headers = _login(client, "partner_admin")
    username = f"audit_pwd_{secrets.token_hex(4)}"
    created_uid: int | None = None
    try:
        for bad_pwd in ("", "   ", "a" * 73, "密" * 25):
            r = client.post(
                "/api/users",
                json={
                    "username": username,
                    "full_name": "密码测试用户",
                    "password": bad_pwd,
                },
                headers=headers,
            )
            assert r.status_code == 400, f"Expected 400 for bad password len={len(bad_pwd)}"

        # Exactly 72 ASCII bytes succeeds
        r_ok = client.post(
            "/api/users",
            json={
                "username": username,
                "full_name": "密码测试用户",
                "password": "a" * 72,
            },
            headers=headers,
        )
        assert r_ok.status_code == 201, r_ok.text
        created_uid = r_ok.json()["id"]

        # Empty or >72-byte new_password rejected with 400
        for bad_pwd in ("", "   ", "b" * 73, "密" * 25):
            r_bad_upd = client.patch(
                f"/api/users/{created_uid}",
                json={"new_password": bad_pwd},
                headers=headers,
            )
            assert r_bad_upd.status_code == 400

        # Profile update without new_password still succeeds
        r_profile = client.patch(
            f"/api/users/{created_uid}",
            json={"full_name": "密码测试用户改名"},
            headers=headers,
        )
        assert r_profile.status_code == 200, r_profile.text

        # Valid new_password updates and allows login
        r_pwd_ok = client.patch(
            f"/api/users/{created_uid}",
            json={"new_password": "ValidPwd@2026"},
            headers=headers,
        )
        assert r_pwd_ok.status_code == 200, r_pwd_ok.text
        _login(client, username, "ValidPwd@2026")
    finally:
        if created_uid is not None:
            with Session(engine) as session:
                for log in session.exec(
                    select(AuditLog).where(
                        AuditLog.entity_type == "user",
                        AuditLog.entity_id == created_uid,
                    )
                ).all():
                    session.delete(log)
                u = session.get(User, created_uid)
                if u is not None:
                    session.delete(u)
                session.commit()
