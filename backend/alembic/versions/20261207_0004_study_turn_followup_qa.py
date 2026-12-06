"""Allow followup_qa turn_type in study_turns check constraint.

Revision ID: 20261207_0004
Revises: 20261207_0003
Create Date: 2026-12-07 04:05:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261207_0004"
down_revision: str | Sequence[str] | None = "20261207_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_CHECK = (
    "turn_type IN ('brief_explain', 'question', 'user_answer', "
    "'grade_feedback', 'deep_explain_code', 'deep_explain_fundamental', 'tradeoff_extra')"
)
_NEW_CHECK = (
    "turn_type IN ('brief_explain', 'question', 'user_answer', "
    "'grade_feedback', 'deep_explain_code', 'deep_explain_fundamental', "
    "'tradeoff_extra', 'followup_qa')"
)


def upgrade() -> None:
    op.drop_constraint("ck_study_turns_turn_type_valid", "study_turns", type_="check")
    op.create_check_constraint("ck_study_turns_turn_type_valid", "study_turns", _NEW_CHECK)


def downgrade() -> None:
    op.execute("DELETE FROM study_turns WHERE turn_type = 'followup_qa'")
    op.drop_constraint("ck_study_turns_turn_type_valid", "study_turns", type_="check")
    op.create_check_constraint("ck_study_turns_turn_type_valid", "study_turns", _OLD_CHECK)
