"""sync_statutory_deadline_rules

Revision ID: c7e2f9a4b812
Revises: 9a4e7c2b1d08
Create Date: 2026-12-07 13:05:00.000000
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Sequence, Union

from alembic import op
from sqlmodel import Session, select

from app.models.entities import CaseCategory, DeadlineRule, HolidayRollMode, RiskLevel

revision: str = "c7e2f9a4b812"
down_revision: Union[str, None] = "9a4e7c2b1d08"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SEED_RULES_PATH = (
    Path(__file__).resolve().parents[2] / "app" / "core" / "deadline_rules_seed.json"
)


def upgrade() -> None:
    """Idempotently sync built-in statutory deadline rules from seed JSON into existing DBs."""
    if not _SEED_RULES_PATH.exists():
        return

    payload = json.loads(_SEED_RULES_PATH.read_text(encoding="utf-8"))
    rules_data = payload.get("rules", [])
    if not rules_data:
        return

    bind = op.get_bind()
    with Session(bind=bind) as session:
        existing_by_code = {
            row.rule_code: row
            for row in session.exec(select(DeadlineRule)).all()
        }
        for item in rules_data:
            code = item["rule_code"]
            existing = existing_by_code.get(code)
            if existing is not None:
                if not existing.is_system_builtin:
                    continue
                existing.name = item["name"]
                existing.case_category = CaseCategory(item["case_category"])
                existing.trigger_event_type = item["trigger_event_type"]
                existing.condition_match = item.get("condition_match") or {}
                existing.duration_value = int(item["duration_value"])
                existing.duration_unit = item.get("duration_unit", "days")
                existing.holiday_roll_mode = HolidayRollMode(item["holiday_roll_mode"])
                existing.legal_basis = item["legal_basis"]
                existing.risk_level = RiskLevel(item["risk_level"])
                existing.default_offsets_days = item.get("default_offsets_days") or [7, 3, 1, 0]
                session.add(existing)
            else:
                session.add(
                    DeadlineRule(
                        rule_code=code,
                        name=item["name"],
                        case_category=CaseCategory(item["case_category"]),
                        trigger_event_type=item["trigger_event_type"],
                        condition_match=item.get("condition_match") or {},
                        duration_value=int(item["duration_value"]),
                        duration_unit=item.get("duration_unit", "days"),
                        holiday_roll_mode=HolidayRollMode(item["holiday_roll_mode"]),
                        legal_basis=item["legal_basis"],
                        risk_level=RiskLevel(item["risk_level"]),
                        default_offsets_days=item.get("default_offsets_days") or [7, 3, 1, 0],
                        is_system_builtin=bool(item.get("is_system_builtin", True)),
                        is_enabled=bool(item.get("is_enabled", True)),
                    )
                )
        session.flush()


def downgrade() -> None:
    """Data-sync migration; removing newly added rules would risk breaking derived deadlines."""
    pass
