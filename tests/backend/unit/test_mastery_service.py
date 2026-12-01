"""Unit tests for PRD 4.2 mastery state transitions and psycopg DSN conversion."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from dt_backend.models import UserConceptMastery
from dt_backend.services.mastery_service import apply_mastery_outcome
from dt_backend.services.session_service import to_psycopg_dsn


def _make_mastery(
    *,
    status: str = "unknown",
    pass_streak: int = 0,
    regression_flagged: bool = False,
) -> UserConceptMastery:
    return UserConceptMastery(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        concept_id=uuid.uuid4(),
        status=status,
        pass_streak=pass_streak,
        regression_flagged=regression_flagged,
        last_verified_at=None,
        next_review_at=None,
        last_note=None,
    )


@pytest.mark.parametrize("initial_status", ["unknown", "fail", "partial"])
def test_pass_from_non_pass_sets_streak_1_and_14d_and_clears_regression(
    initial_status: str,
) -> None:
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    row = _make_mastery(status=initial_status, pass_streak=0, regression_flagged=True)

    apply_mastery_outcome(row, final_grade="pass", last_note="정확히 이해함", now=now)

    assert row.status == "pass"
    assert row.pass_streak == 1
    assert row.next_review_at == now + timedelta(days=14)
    assert row.regression_flagged is False
    assert row.last_verified_at == now
    assert row.last_note == "정확히 이해함"


def test_consecutive_passes_escalate_spaced_repetition_14_30_60_days() -> None:
    t0 = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    row = _make_mastery(status="pass", pass_streak=1, regression_flagged=True)

    # Streak 1 -> 2: +30 days
    apply_mastery_outcome(row, final_grade="pass", last_note="2연속 통과", now=t0)
    assert row.pass_streak == 2
    assert row.next_review_at == t0 + timedelta(days=30)
    assert row.regression_flagged is False

    # Streak 2 -> 3: +60 days
    t1 = t0 + timedelta(days=30)
    apply_mastery_outcome(row, final_grade="pass", last_note="3연속 통과", now=t1)
    assert row.pass_streak == 3
    assert row.next_review_at == t1 + timedelta(days=60)

    # Streak 3 -> 4: stays +60 days cap
    t2 = t1 + timedelta(days=60)
    apply_mastery_outcome(row, final_grade="pass", last_note="4연속 통과", now=t2)
    assert row.pass_streak == 4
    assert row.next_review_at == t2 + timedelta(days=60)


def test_partial_and_fail_reset_streak_and_preserve_regression_flag() -> None:
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)

    row_partial = _make_mastery(status="pass", pass_streak=3, regression_flagged=True)
    apply_mastery_outcome(row_partial, final_grade="partial", last_note="핵심 조건 누락", now=now)
    assert row_partial.status == "partial"
    assert row_partial.pass_streak == 0
    assert row_partial.next_review_at == now + timedelta(days=3)
    assert row_partial.regression_flagged is True
    assert row_partial.last_verified_at == now

    row_fail = _make_mastery(status="partial", pass_streak=0, regression_flagged=True)
    apply_mastery_outcome(row_fail, final_grade="fail", last_note="오개념 존재", now=now)
    assert row_fail.status == "fail"
    assert row_fail.pass_streak == 0
    assert row_fail.next_review_at == now + timedelta(days=1)
    assert row_fail.regression_flagged is True
    assert row_fail.last_verified_at == now


def test_to_psycopg_dsn_strips_sqlalchemy_driver_suffix() -> None:
    assert (
        to_psycopg_dsn("postgresql+asyncpg://dt:pw@localhost:5433/deep_teaching")
        == "postgresql://dt:pw@localhost:5433/deep_teaching"
    )
    assert (
        to_psycopg_dsn("postgresql+psycopg://dt:pw@localhost:5433/deep_teaching")
        == "postgresql://dt:pw@localhost:5433/deep_teaching"
    )
    assert (
        to_psycopg_dsn("postgresql://dt:pw@localhost:5433/deep_teaching")
        == "postgresql://dt:pw@localhost:5433/deep_teaching"
    )
