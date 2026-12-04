"""remove_supervisor_role_and_escalation

Revision ID: b8d2f4e1c306
Revises: a7c4e8f1b205
Create Date: 2026-12-04 11:15:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "b8d2f4e1c306"
down_revision: Union[str, None] = "a7c4e8f1b205"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    # 1) Migrate existing SUPERVISOR members to CO_COUNSEL and narrow casememberrole enum
    op.execute(
        sa.text(
            "UPDATE case_members SET role_in_case = 'CO_COUNSEL' "
            "WHERE UPPER(role_in_case::text) = 'SUPERVISOR'"
            if dialect == "postgresql"
            else "UPDATE case_members SET role_in_case = 'CO_COUNSEL' "
            "WHERE UPPER(role_in_case) = 'SUPERVISOR'"
        )
    )
    if dialect == "postgresql":
        op.execute(sa.text("ALTER TYPE casememberrole RENAME TO casememberrole_old"))
        op.execute(sa.text("CREATE TYPE casememberrole AS ENUM ('LEAD', 'CO_COUNSEL')"))
        op.execute(
            sa.text(
                "ALTER TABLE case_members "
                "ALTER COLUMN role_in_case TYPE casememberrole "
                "USING role_in_case::text::casememberrole"
            )
        )
        op.execute(sa.text("DROP TYPE casememberrole_old"))

    # 2) Migrate BY_ROLE notifications to CASE_TEAM and narrow notifytargettype enum
    for table_name in ("deadlines", "schedule_items"):
        op.execute(
            sa.text(
                f"UPDATE {table_name} SET notify_target_type = 'CASE_TEAM' "
                "WHERE UPPER(notify_target_type::text) = 'BY_ROLE'"
                if dialect == "postgresql"
                else f"UPDATE {table_name} SET notify_target_type = 'CASE_TEAM' "
                "WHERE UPPER(notify_target_type) = 'BY_ROLE'"
            )
        )
    if dialect == "postgresql":
        op.execute(sa.text("ALTER TYPE notifytargettype RENAME TO notifytargettype_old"))
        op.execute(
            sa.text("CREATE TYPE notifytargettype AS ENUM ('SELF', 'CASE_TEAM', 'CUSTOM_USERS')")
        )
        for table_name in ("deadlines", "schedule_items"):
            op.execute(
                sa.text(
                    f"ALTER TABLE {table_name} "
                    "ALTER COLUMN notify_target_type TYPE notifytargettype "
                    "USING notify_target_type::text::notifytargettype"
                )
            )
        op.execute(sa.text("DROP TYPE notifytargettype_old"))

    # 3) Drop escalate_to_supervisor column from deadlines
    op.drop_column("deadlines", "escalate_to_supervisor")


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    op.add_column(
        "deadlines",
        sa.Column(
            "escalate_to_supervisor",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )

    if dialect == "postgresql":
        op.execute(sa.text("ALTER TYPE notifytargettype RENAME TO notifytargettype_old"))
        op.execute(
            sa.text(
                "CREATE TYPE notifytargettype AS ENUM ('SELF', 'CASE_TEAM', 'BY_ROLE', 'CUSTOM_USERS')"
            )
        )
        for table_name in ("deadlines", "schedule_items"):
            op.execute(
                sa.text(
                    f"ALTER TABLE {table_name} "
                    "ALTER COLUMN notify_target_type TYPE notifytargettype "
                    "USING notify_target_type::text::notifytargettype"
                )
            )
        op.execute(sa.text("DROP TYPE notifytargettype_old"))

        op.execute(sa.text("ALTER TYPE casememberrole RENAME TO casememberrole_old"))
        op.execute(
            sa.text("CREATE TYPE casememberrole AS ENUM ('LEAD', 'CO_COUNSEL', 'SUPERVISOR')")
        )
        op.execute(
            sa.text(
                "ALTER TABLE case_members "
                "ALTER COLUMN role_in_case TYPE casememberrole "
                "USING role_in_case::text::casememberrole"
            )
        )
        op.execute(sa.text("DROP TYPE casememberrole_old"))
