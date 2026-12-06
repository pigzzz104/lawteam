"""add_agent_tables

Revision ID: 9a4e7c2b1d08
Revises: f3c6a9e4b721
Create Date: 2026-12-06 16:18:00.000000
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
import sqlmodel
from alembic import op

revision: str = "9a4e7c2b1d08"
down_revision: Union[str, None] = "f3c6a9e4b721"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "agent_config",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("assistant_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("proactive_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("default_model_id", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("providers_json", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("updated_by", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "agent_sessions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("title", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("bound_case_id", sa.Integer(), nullable=True),
        sa.Column("selected_model_id", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("thinking_level", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["bound_case_id"], ["cases.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_agent_sessions_user_id"), "agent_sessions", ["user_id"], unique=False)
    op.create_index(
        op.f("ix_agent_sessions_bound_case_id"), "agent_sessions", ["bound_case_id"], unique=False
    )
    op.create_index(
        op.f("ix_agent_sessions_updated_at"), "agent_sessions", ["updated_at"], unique=False
    )

    op.create_table(
        "agent_messages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.Integer(), nullable=False),
        sa.Column("role", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("reasoning_text", sa.Text(), nullable=True),
        sa.Column("reasoning_state_json", sa.JSON(), nullable=True),
        sa.Column("tool_calls_json", sa.JSON(), nullable=True),
        sa.Column("tool_call_id", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("attachments_json", sa.JSON(), nullable=True),
        sa.Column("model_id", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("protocol", sqlmodel.sql.sqltypes.AutoString(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["agent_sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_agent_messages_session_id"), "agent_messages", ["session_id"], unique=False
    )
    op.create_index(op.f("ix_agent_messages_role"), "agent_messages", ["role"], unique=False)
    op.create_index(
        op.f("ix_agent_messages_tool_call_id"), "agent_messages", ["tool_call_id"], unique=False
    )
    op.create_index(
        op.f("ix_agent_messages_created_at"), "agent_messages", ["created_at"], unique=False
    )

    op.create_table(
        "agent_proposals",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.Integer(), nullable=False),
        sa.Column("action_type", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("risk_level", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("title", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("evidence_quote", sa.Text(), nullable=True),
        sa.Column("status", sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column("result_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["session_id"], ["agent_sessions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_agent_proposals_user_id"), "agent_proposals", ["user_id"], unique=False)
    op.create_index(
        op.f("ix_agent_proposals_session_id"), "agent_proposals", ["session_id"], unique=False
    )
    op.create_index(
        op.f("ix_agent_proposals_action_type"), "agent_proposals", ["action_type"], unique=False
    )
    op.create_index(op.f("ix_agent_proposals_status"), "agent_proposals", ["status"], unique=False)
    op.create_index(
        op.f("ix_agent_proposals_created_at"), "agent_proposals", ["created_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_agent_proposals_created_at"), table_name="agent_proposals")
    op.drop_index(op.f("ix_agent_proposals_status"), table_name="agent_proposals")
    op.drop_index(op.f("ix_agent_proposals_action_type"), table_name="agent_proposals")
    op.drop_index(op.f("ix_agent_proposals_session_id"), table_name="agent_proposals")
    op.drop_index(op.f("ix_agent_proposals_user_id"), table_name="agent_proposals")
    op.drop_table("agent_proposals")

    op.drop_index(op.f("ix_agent_messages_created_at"), table_name="agent_messages")
    op.drop_index(op.f("ix_agent_messages_tool_call_id"), table_name="agent_messages")
    op.drop_index(op.f("ix_agent_messages_role"), table_name="agent_messages")
    op.drop_index(op.f("ix_agent_messages_session_id"), table_name="agent_messages")
    op.drop_table("agent_messages")

    op.drop_index(op.f("ix_agent_sessions_updated_at"), table_name="agent_sessions")
    op.drop_index(op.f("ix_agent_sessions_bound_case_id"), table_name="agent_sessions")
    op.drop_index(op.f("ix_agent_sessions_user_id"), table_name="agent_sessions")
    op.drop_table("agent_sessions")

    op.drop_table("agent_config")
