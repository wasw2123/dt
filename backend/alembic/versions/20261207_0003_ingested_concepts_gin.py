"""Add GIN (jsonb_path_ops) index on ingested_items.extracted_concepts for concept history queries.

Revision ID: 20261207_0003
Revises: 20261207_0002
Create Date: 2026-12-07 03:40:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261207_0003"
down_revision: str | Sequence[str] | None = "20261207_0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_ingested_extracted_concepts_gin",
        "ingested_items",
        ["extracted_concepts"],
        postgresql_using="gin",
        postgresql_ops={"extracted_concepts": "jsonb_path_ops"},
    )


def downgrade() -> None:
    op.drop_index("ix_ingested_extracted_concepts_gin", table_name="ingested_items")
