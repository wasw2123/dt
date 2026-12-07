"""Unit tests for PRD 4.1 priority scoring, two-stage noise filter, and top-3 selection."""

import uuid
from datetime import UTC, datetime, timedelta

from dt_backend.models import UserConceptMastery
from dt_backend.services.concept_extractor import (
    NormalizedConcept,
    compute_priority_and_queue_decision,
    normalize_domain,
    sanitize_slug,
)
from dt_shared.schemas import DiffParseSummary


def _nc(slug: str, *, regression_risk: bool = False) -> NormalizedConcept:
    return NormalizedConcept(
        concept_id=uuid.uuid4(),
        slug=slug,
        domain="db-sql",
        name=slug,
        code_evidence="line 1",
        regression_risk=regression_risk,
        risk_reason="anti-pattern" if regression_risk else None,
        created_new=False,
    )


def _mastery(
    concept_id: uuid.UUID,
    status: str,
    *,
    next_review_at: datetime | None = None,
) -> UserConceptMastery:
    return UserConceptMastery(
        user_id=uuid.uuid4(),
        concept_id=concept_id,
        status=status,
        next_review_at=next_review_at,
    )


def test_webhook_stage1_noise_filters_skip_tiny_and_docs_only_commits() -> None:
    now = datetime.now(UTC)
    c_fail = _nc("db-composite-index-column-order")

    tiny_summary = DiffParseSummary(substantive_changed_lines=4, is_docs_or_config_only=False)
    tiny_decision = compute_priority_and_queue_decision(
        source_type="webhook",
        user_note=None,
        diff_summary=tiny_summary,
        normalized_concepts=[c_fail],
        mastery_by_concept_id={},
        now=now,
    )
    assert tiny_decision.queue_status == "skipped"
    assert tiny_decision.priority_score == 0
    assert tiny_decision.skip_reason == "too_few_changed_lines"

    docs_summary = DiffParseSummary(substantive_changed_lines=50, is_docs_or_config_only=True)
    docs_decision = compute_priority_and_queue_decision(
        source_type="webhook",
        user_note=None,
        diff_summary=docs_summary,
        normalized_concepts=[c_fail],
        mastery_by_concept_id={},
        now=now,
    )
    assert docs_decision.queue_status == "skipped"
    assert docs_decision.skip_reason == "docs_or_config_only"


def test_webhook_stage2_skips_recently_mastered_and_ranks_regression_and_weak_top_3() -> None:
    now = datetime.now(UTC)
    code_summary = DiffParseSummary(substantive_changed_lines=15, is_docs_or_config_only=False)

    c_recent_pass = _nc("recent-pass")
    c_due_pass = _nc("due-pass")
    c_partial = _nc("partial-item")
    c_fail = _nc("fail-item")
    c_regression = _nc("pass-with-regression", regression_risk=True)

    mastery_map = {
        c_recent_pass.concept_id: _mastery(
            c_recent_pass.concept_id, "pass", next_review_at=now + timedelta(days=10)
        ),
        c_due_pass.concept_id: _mastery(
            c_due_pass.concept_id, "pass", next_review_at=now - timedelta(days=1)
        ),
        c_partial.concept_id: _mastery(c_partial.concept_id, "partial"),
        c_fail.concept_id: _mastery(c_fail.concept_id, "fail"),
        c_regression.concept_id: _mastery(
            c_regression.concept_id, "pass", next_review_at=now + timedelta(days=20)
        ),
    }

    # Only recent-pass present -> auto-skipped by Stage 2
    only_pass_decision = compute_priority_and_queue_decision(
        source_type="webhook",
        user_note=None,
        diff_summary=code_summary,
        normalized_concepts=[c_recent_pass],
        mastery_by_concept_id=mastery_map,
        now=now,
    )
    assert only_pass_decision.queue_status == "skipped"
    assert only_pass_decision.skip_reason == "all_concepts_mastered"

    # Mixed 5 concepts -> priority=80 (regression), top-3 selected, recent-pass excluded
    mixed_decision = compute_priority_and_queue_decision(
        source_type="webhook",
        user_note=None,
        diff_summary=code_summary,
        normalized_concepts=[c_recent_pass, c_due_pass, c_partial, c_fail, c_regression],
        mastery_by_concept_id=mastery_map,
        now=now,
    )
    assert mixed_decision.queue_status == "pending"
    assert mixed_decision.priority_score == 80
    assert [s.concept.slug for s in mixed_decision.selected_concepts] == [
        "pass-with-regression",
        "fail-item",
        "partial-item",
    ]
    assert mixed_decision.selected_concepts[0].regression_detected is True


def test_manual_cli_with_note_never_skips_tiny_or_mastered_commits() -> None:
    now = datetime.now(UTC)
    tiny_summary = DiffParseSummary(substantive_changed_lines=2, is_docs_or_config_only=False)
    c_pass = _nc("already-mastered")
    mastery_map = {
        c_pass.concept_id: _mastery(
            c_pass.concept_id, "pass", next_review_at=now + timedelta(days=20)
        )
    }

    cli_msg = compute_priority_and_queue_decision(
        source_type="cli_commit",
        user_note="왜 여기 async 대신 def 썼는지 확인",
        diff_summary=tiny_summary,
        normalized_concepts=[c_pass],
        mastery_by_concept_id=mastery_map,
        now=now,
    )
    assert cli_msg.queue_status == "pending"
    assert cli_msg.priority_score == 100
    assert [s.concept.slug for s in cli_msg.selected_concepts] == ["already-mastered"]

    cli_no_msg = compute_priority_and_queue_decision(
        source_type="cli_code",
        user_note=None,
        diff_summary=tiny_summary,
        normalized_concepts=[c_pass],
        mastery_by_concept_id=mastery_map,
        now=now,
    )
    assert cli_no_msg.queue_status == "pending"
    assert cli_no_msg.priority_score == 85

    web_with_note = compute_priority_and_queue_decision(
        source_type="web_input",
        user_note="복합 인덱스 순서가 맞는지 확인",
        diff_summary=tiny_summary,
        normalized_concepts=[c_pass],
        mastery_by_concept_id=mastery_map,
        now=now,
    )
    assert web_with_note.queue_status == "pending"
    assert web_with_note.priority_score == 100

    web_blank_note = compute_priority_and_queue_decision(
        source_type="web_input",
        user_note="   ",
        diff_summary=tiny_summary,
        normalized_concepts=[c_pass],
        mastery_by_concept_id=mastery_map,
        now=now,
    )
    assert web_blank_note.queue_status == "pending"
    assert web_blank_note.priority_score == 85


def test_slug_and_domain_sanitization() -> None:
    assert sanitize_slug("DB Composite Index!! Order_1") == "db-composite-index-order-1"
    assert normalize_domain("DB-SQL") == "db-sql"
    assert normalize_domain("unknown-domain") == "general"
