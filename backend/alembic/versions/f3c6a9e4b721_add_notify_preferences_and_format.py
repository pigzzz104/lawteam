"""add_notify_preferences_and_format

Revision ID: f3c6a9e4b721
Revises: e2b5f8d3a610
Create Date: 2026-12-04 17:08:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f3c6a9e4b721"
down_revision: Union[str, None] = "e2b5f8d3a610"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "notify_preferences",
            sa.JSON(),
            nullable=False,
            server_default="{}",
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "notify_preferences")
