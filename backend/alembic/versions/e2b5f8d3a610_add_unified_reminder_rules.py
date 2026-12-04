"""add_unified_reminder_rules

Revision ID: e2b5f8d3a610
Revises: d1a4e7c2b509
Create Date: 2026-12-04 16:35:00.000000
"""

from __future__ import annotations

import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "e2b5f8d3a610"
down_revision: Union[str, None] = "d1a4e7c2b509"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _parse_json_list(raw: object) -> list:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return parsed
        except ValueError:
            return []
    return []


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "default_reminder_rules",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
    )
    op.add_column(
        "deadlines",
        sa.Column(
            "reminder_rules",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
    )
    op.add_column(
        "schedule_items",
        sa.Column(
            "reminder_rules",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
    )
    op.add_column(
        "schedule_items",
        sa.Column(
            "personal_custom_alerts",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
    )

    bind = op.get_bind()
    users = bind.execute(
        sa.text(
            "SELECT id, default_deadline_offsets_days, deadline_notify_time, default_schedule_offsets_minutes FROM users"
        )
    ).fetchall()
    for uid, dl_days_raw, dl_time_raw, sched_mins_raw in users:
        at_time = (dl_time_raw or "09:00").strip() or "09:00"
        rules: list[dict[str, object]] = []
        seen: set[tuple[str, int, str | None]] = set()
        for d in sorted({int(x) for x in _parse_json_list(dl_days_raw) if int(x) >= 0}, reverse=True):
            key = ("day", d, at_time)
            if key not in seen:
                seen.add(key)
                rules.append({"unit": "day", "value": d, "at_time": at_time})
        for m in sorted({int(x) for x in _parse_json_list(sched_mins_raw) if int(x) >= 0}, reverse=True):
            if m > 0 and m % 1440 == 0:
                days = m // 1440
                key = ("day", days, at_time)
                if key not in seen:
                    seen.add(key)
                    rules.append({"unit": "day", "value": days, "at_time": at_time})
            elif m > 0 and m % 60 == 0:
                hrs = m // 60
                key = ("hour", hrs, None)
                if key not in seen:
                    seen.add(key)
                    rules.append({"unit": "hour", "value": hrs, "at_time": None})
            else:
                key = ("minute", m, None)
                if key not in seen:
                    seen.add(key)
                    rules.append({"unit": "minute", "value": m, "at_time": None})
        if rules:
            bind.execute(
                sa.text("UPDATE users SET default_reminder_rules = :rules WHERE id = :uid"),
                {"rules": json.dumps(rules, ensure_ascii=False), "uid": uid},
            )


def downgrade() -> None:
    op.drop_column("schedule_items", "personal_custom_alerts")
    op.drop_column("schedule_items", "reminder_rules")
    op.drop_column("deadlines", "reminder_rules")
    op.drop_column("users", "default_reminder_rules")
