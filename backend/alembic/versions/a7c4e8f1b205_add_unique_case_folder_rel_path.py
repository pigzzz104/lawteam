"""add_unique_case_folder_rel_path

Revision ID: a7c4e8f1b205
Revises: f3a8b9c0d104
Create Date: 2026-12-01 16:40:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "a7c4e8f1b205"
down_revision: Union[str, None] = "f3a8b9c0d104"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT id, folder_rel_path FROM cases ORDER BY id ASC")
    ).fetchall()

    all_paths: set[str] = {str(row[1]) for row in rows if row[1] is not None}
    seen: set[str] = set()
    for case_id, raw_path in rows:
        folder_rel_path = str(raw_path)
        if folder_rel_path not in seen:
            seen.add(folder_rel_path)
            continue
        counter = 2
        while True:
            candidate = f"{folder_rel_path}_{counter}"
            if candidate not in all_paths and candidate not in seen:
                break
            counter += 1
        bind.execute(
            sa.text("UPDATE cases SET folder_rel_path = :new_path WHERE id = :case_id"),
            {"new_path": candidate, "case_id": case_id},
        )
        all_paths.add(candidate)
        seen.add(candidate)

    op.create_unique_constraint(
        "uq_cases_folder_rel_path",
        "cases",
        ["folder_rel_path"],
    )


def downgrade() -> None:
    op.drop_constraint("uq_cases_folder_rel_path", "cases", type_="unique")
