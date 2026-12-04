"""add_user_notify_targets

Revision ID: c9f1a3b7d408
Revises: b8d2f4e1c306
Create Date: 2026-12-04 15:55:00.000000
"""

from __future__ import annotations

import json
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "c9f1a3b7d408"
down_revision: Union[str, None] = "b8d2f4e1c306"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SUPPORTED = {"wecom", "wxpusher", "pushplus", "webhook"}


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "notify_targets",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )

    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT id, notify_channel, wecom_userid, notify_target FROM users")
    ).fetchall()
    for user_id, notify_channel, wecom_userid, notify_target in rows:
        targets: dict[str, str] = {}
        clean_wecom = (wecom_userid or "").strip()
        if clean_wecom:
            targets["wecom"] = clean_wecom
        ch = (notify_channel or "wecom").strip().lower()
        clean_target = (notify_target or "").strip()
        if ch in _SUPPORTED and ch != "wecom" and clean_target:
            targets[ch] = clean_target
        if targets:
            bind.execute(
                sa.text("UPDATE users SET notify_targets = :targets WHERE id = :uid"),
                {"targets": json.dumps(targets, ensure_ascii=False), "uid": user_id},
            )


def downgrade() -> None:
    op.drop_column("users", "notify_targets")
