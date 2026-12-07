"""Scope dynamically extracted non-seed concepts to their owner user (CASCADE delete).

Revision ID: 20261207_0005
Revises: 20261207_0004
Create Date: 2026-12-07 09:15:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261207_0005"
down_revision: str | Sequence[str] | None = "20261207_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "concepts",
        sa.Column(
            "owner_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.create_index("ix_concepts_owner_user_id", "concepts", ["owner_user_id"])

    # Drop legacy global unique constraint on concepts.slug regardless of generated name
    op.execute(
        """
        DO $$
        DECLARE
            cname text;
        BEGIN
            SELECT c.conname INTO cname
            FROM pg_constraint c
            JOIN pg_attribute a
              ON a.attrelid = c.conrelid
             AND a.attnum = ANY(c.conkey)
            WHERE c.conrelid = 'concepts'::regclass
              AND c.contype = 'u'
              AND array_length(c.conkey, 1) = 1
              AND a.attname = 'slug'
            LIMIT 1;
            IF cname IS NOT NULL THEN
                EXECUTE format('ALTER TABLE concepts DROP CONSTRAINT %I', cname);
            END IF;
        END $$;
        """
    )

    # Backfill single-owner legacy non-seed concepts so demo/tenant data stays isolated
    op.execute(
        """
        UPDATE concepts c
        SET owner_user_id = src.uid
        FROM (
            SELECT concept_id, (ARRAY_AGG(DISTINCT user_id))[1] AS uid
            FROM (
                SELECT concept_id, user_id FROM user_concept_mastery
                UNION ALL
                SELECT st.concept_id, ss.user_id
                FROM study_turns st
                JOIN study_sessions ss ON ss.id = st.session_id
            ) refs
            GROUP BY concept_id
            HAVING COUNT(DISTINCT user_id) = 1
        ) src
        WHERE c.id = src.concept_id
          AND c.is_seed = FALSE
          AND c.owner_user_id IS NULL
        """
    )

    # Remove orphaned legacy non-seed concepts with zero user references anywhere
    op.execute(
        """
        DELETE FROM concepts c
        WHERE c.is_seed = FALSE
          AND c.owner_user_id IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM user_concept_mastery m WHERE m.concept_id = c.id
          )
          AND NOT EXISTS (
              SELECT 1 FROM study_turns t WHERE t.concept_id = c.id
          )
          AND NOT EXISTS (
              SELECT 1
              FROM ingested_items i
              WHERE i.extracted_concepts @> jsonb_build_array(
                  jsonb_build_object('concept_id', c.id::text)
              )
          )
        """
    )

    op.create_index(
        "uq_concepts_global_slug",
        "concepts",
        ["slug"],
        unique=True,
        postgresql_where=sa.text("owner_user_id IS NULL"),
    )
    op.create_index(
        "uq_concepts_owner_slug",
        "concepts",
        ["owner_user_id", "slug"],
        unique=True,
        postgresql_where=sa.text("owner_user_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_concepts_owner_slug", table_name="concepts")
    op.drop_index("uq_concepts_global_slug", table_name="concepts")
    # Deduplicate any per-user slugs that collide before restoring global unique slug
    op.execute(
        """
        UPDATE concepts c
        SET slug = LEFT(c.slug, 100) || '-' || LEFT(c.id::text, 8)
        WHERE c.id IN (
            SELECT id FROM (
                SELECT id, ROW_NUMBER() OVER (PARTITION BY slug ORDER BY created_at, id) AS rn
                FROM concepts
            ) ranked
            WHERE rn > 1
        )
        """
    )
    op.create_unique_constraint("concepts_slug_key", "concepts", ["slug"])
    op.drop_index("ix_concepts_owner_user_id", table_name="concepts")
    op.drop_column("concepts", "owner_user_id")
