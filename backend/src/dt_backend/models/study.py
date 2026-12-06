"""Ingested code items, LangGraph study sessions, and turn history ORM models."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from dt_backend.core.database import Base

JSONObject = dict[str, object]


class IngestedItem(Base):
    __tablename__ = "ingested_items"
    __table_args__ = (
        CheckConstraint(
            "source_type IN ('cli_commit', 'cli_code', 'webhook', 'web_input')",
            name="source_type_valid",
        ),
        CheckConstraint(
            "queue_status IN ('pending', 'in_progress', 'completed', 'skipped')",
            name="queue_status_valid",
        ),
        Index(
            "uq_ingested_user_repo_commit",
            "user_id",
            "repo_name",
            "commit_sha",
            unique=True,
            postgresql_where=text("commit_sha IS NOT NULL"),
        ),
        Index(
            "ix_ingested_user_queue_priority",
            "user_id",
            "queue_status",
            text("priority_score DESC"),
            text("created_at DESC"),
        ),
        Index(
            "ix_ingested_extracted_concepts_gin",
            "extracted_concepts",
            postgresql_using="gin",
            postgresql_ops={"extracted_concepts": "jsonb_path_ops"},
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    repo_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    commit_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    sanitized_diff: Mapped[str] = mapped_column(Text, nullable=False)
    file_contexts: Mapped[list[JSONObject]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    masking_report: Mapped[JSONObject] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    extracted_concepts: Mapped[list[JSONObject]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    queue_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    priority_score: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    skip_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    analysis_cache_key: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    sessions: Mapped[list["StudySession"]] = relationship(
        back_populates="ingested_item", cascade="all, delete-orphan"
    )


class StudySession(Base):
    __tablename__ = "study_sessions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'completed', 'abandoned')",
            name="status_valid",
        ),
        Index("ix_study_sessions_user_status", "user_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    ingested_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ingested_items.id", ondelete="CASCADE"), nullable=False
    )
    langgraph_thread_id: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    target_concept_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    current_concept_index: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default="active"
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    ingested_item: Mapped[IngestedItem] = relationship(back_populates="sessions")
    turns: Mapped[list["StudyTurn"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", order_by="StudyTurn.turn_index"
    )


class StudyTurn(Base):
    __tablename__ = "study_turns"
    __table_args__ = (
        CheckConstraint(
            "turn_type IN ('brief_explain', 'question', 'user_answer', "
            "'grade_feedback', 'deep_explain_code', 'deep_explain_fundamental', "
            "'tradeoff_extra', 'followup_qa')",
            name="turn_type_valid",
        ),
        Index("ix_study_turns_session_turn", "session_id", "turn_index"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("study_sessions.id", ondelete="CASCADE"), nullable=False
    )
    concept_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("concepts.id", ondelete="RESTRICT"), nullable=False
    )
    turn_index: Mapped[int] = mapped_column(Integer, nullable=False)
    turn_type: Mapped[str] = mapped_column(String(32), nullable=False)
    drilldown_level: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    rubric_result: Mapped[JSONObject | None] = mapped_column(JSONB, nullable=True)
    citations: Mapped[list[JSONObject]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    token_usage: Mapped[JSONObject | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    session: Mapped[StudySession] = relationship(back_populates="turns")
