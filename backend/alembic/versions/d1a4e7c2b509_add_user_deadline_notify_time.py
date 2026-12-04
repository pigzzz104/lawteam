"""add_user_deadline_notify_time

Revision ID: d1a4e7c2b509
Revises: c9f1a3b7d408
Create Date: 2026-12-04 16:10:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "d1a4e7c2b509"
down_revision: Union[str, None] = "c9f1a3b7d408"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "deadline_notify_time",
            sa.String(length=5),
            nullable=False,
            server_default=sa.text("'09:00'"),
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "deadline_notify_time")
