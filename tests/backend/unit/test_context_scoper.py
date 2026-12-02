"""Unit tests for concept-scoped diff context, fair-share char budgeting, and checkpoint compat."""

from dt_backend.graph.nodes import _concept_diff_context
from dt_backend.graph.state import ConceptTargetDict, StudyState
from dt_backend.services.context_scoper import (
    build_concept_scoped_context,
    build_fair_diff_context,
    split_sanitized_diff_sections,
)


def _sample_multi_file_diff() -> tuple[str, list[dict[str, object]]]:
    auth_diff = (
        "diff --git a/backend/src/api/auth.py b/backend/src/api/auth.py\n"
        "--- a/backend/src/api/auth.py\n"
        "+++ b/backend/src/api/auth.py\n"
        "@@ -1,0 +1,4 @@\n"
        "+def set_session_cookie(response, token):\n"
        "+    response.set_cookie('dt_session', token, httponly=True, samesite='lax')\n"
        "+def login():\n"
        "+    return 'ok'\n"
    )
    demo_body = "\n".join(f"+SAMPLE_ROW_{i} = 'fixture payload {i}'" for i in range(60))
    demo_diff = (
        "diff --git a/backend/src/services/demo_samples.py b/backend/src/services/demo_samples.py\n"
        "--- a/backend/src/services/demo_samples.py\n"
        "+++ b/backend/src/services/demo_samples.py\n"
        "@@ -1,0 +1,60 @@\n"
        f"{demo_body}\n"
    )
    limiter_diff = (
        "diff --git a/backend/src/services/rate_limiter.py b/backend/src/services/rate_limiter.py\n"
        "--- a/backend/src/services/rate_limiter.py\n"
        "+++ b/backend/src/services/rate_limiter.py\n"
        "@@ -1,0 +1,5 @@\n"
        "+LUA_SLIDING_WINDOW = 'redis.call(\"ZREMRANGEBYSCORE\", KEYS[1], 0, ARGV[1])'\n"
        "+class DemoRateLimiter:\n"
        "+    async def check_and_consume(self, key: str) -> bool:\n"
        "+        return True\n"
        "+# atomic limiter\n"
    )
    contexts: list[dict[str, object]] = [
        {
            "file_path": "backend/src/api/auth.py",
            "language": "python",
            "symbol_name": "set_session_cookie",
            "start_line": 1,
            "end_line": 2,
            "content": "def set_session_cookie(response, token): ...",
        },
        {
            "file_path": "backend/src/services/demo_samples.py",
            "language": "python",
            "symbol_name": "provision_demo",
            "start_line": 1,
            "end_line": 10,
            "content": "def provision_demo(): return 'fixture'",
        },
        {
            "file_path": "backend/src/services/rate_limiter.py",
            "language": "python",
            "symbol_name": "DemoRateLimiter.check_and_consume",
            "start_line": 2,
            "end_line": 5,
            "content": "async def check_and_consume(self, key: str) -> bool: return True",
        },
    ]
    return auth_diff + demo_diff + limiter_diff, contexts


def test_concept_scoped_context_focuses_matched_file_and_summarizes_unrelated_files() -> None:
    diff_text, contexts = _sample_multi_file_diff()
    sections = split_sanitized_diff_sections(diff_text)
    assert [s.file_path for s in sections] == [
        "backend/src/api/auth.py",
        "backend/src/services/demo_samples.py",
        "backend/src/services/rate_limiter.py",
    ]

    scoped = build_concept_scoped_context(
        diff_text,
        contexts,
        concept_name="Redis Lua 기반 레이트 리미팅",
        concept_slug="redis-lua-rate-limiting",
        concept_summary="원자적 Lua 스크립트 실행으로 경쟁 조건 없는 슬라이딩 윈도우 구현",
        code_evidence="backend/src/services/rate_limiter.py DemoRateLimiter.check_and_consume",
    )

    assert scoped is not None
    assert "LUA_SLIDING_WINDOW" in scoped
    expected_ctx_header = (
        "# File: backend/src/services/rate_limiter.py (DemoRateLimiter.check_and_consume)"
    )
    assert expected_ctx_header in scoped
    # Unrelated 60-line fixture body must NOT bloat the prompt; only its summary line appears
    assert "SAMPLE_ROW_0" not in scoped
    assert "[같은 커밋의 기타 변경 파일 요약]" in scoped
    assert "- backend/src/services/demo_samples.py (+60/-0 lines)" in scoped
    assert "- backend/src/api/auth.py (+4/-0 lines)" in scoped


def test_concept_scoped_context_matches_by_symbol_and_falls_back_cleanly_when_unmatched() -> None:
    diff_text, contexts = _sample_multi_file_diff()

    # Match strictly via symbol name even without file path in code_evidence
    scoped_by_sym = build_concept_scoped_context(
        diff_text,
        contexts,
        concept_name="HttpOnly SameSite 쿠키",
        concept_slug="http-samesite-cookie",
        concept_summary="브라우저 쿠키 전송 제어",
        code_evidence="set_session_cookie 함수에서 samesite='lax' 지정",
    )
    assert scoped_by_sym is not None
    assert "response.set_cookie" in scoped_by_sym
    assert "LUA_SLIDING_WINDOW" not in scoped_by_sym

    # Vague evidence matching 0 files -> returns None to signal fallback to fair diff_context
    unmatched = build_concept_scoped_context(
        diff_text,
        contexts,
        concept_name="비동기 패턴",
        concept_slug="generic-async-pattern",
        concept_summary="일반적인 비동기 처리",
        code_evidence="전체 구조 확인 필요",
    )
    assert unmatched is None

    # Single-file commit -> returns None to avoid redundant checkpoint payload duplication
    single_file_diff = diff_text.split("diff --git a/backend/src/services/demo_samples.py")[0]
    single = build_concept_scoped_context(
        single_file_diff,
        contexts[:1],
        concept_name="쿠키",
        concept_slug="cookie",
        concept_summary="쿠키 설정",
        code_evidence="backend/src/api/auth.py",
    )
    assert single is None


def test_fair_diff_context_preserves_late_files_when_max_chars_is_tight() -> None:
    diff_text, contexts = _sample_multi_file_diff()
    # Total diff + contexts is ~3.5k chars; cap to 1500 and verify late rate_limiter.py survives
    fair_ctx = build_fair_diff_context(diff_text, contexts, max_chars=1500)
    assert len(fair_ctx) <= 1600
    assert "backend/src/api/auth.py" in fair_ctx
    assert "backend/src/services/demo_samples.py" in fair_ctx
    assert "backend/src/services/rate_limiter.py" in fair_ctx
    assert "LUA_SLIDING_WINDOW" in fair_ctx


def test_langgraph_concept_diff_context_helper_supports_scoped_and_legacy_checkpoints() -> None:
    legacy_target: ConceptTargetDict = {
        "concept_id": "c-1",
        "slug": "legacy-concept",
        "domain": "http-security",
        "name": "레거시 체크포인트 개념",
        "summary": "요약",
        "prerequisites": [],
        "prerequisite_summaries": [],
        "initial_status": "unknown",
        "code_evidence": "",
    }
    scoped_target: ConceptTargetDict = {
        **legacy_target,
        "concept_id": "c-2",
        "scoped_diff_context": "SCOPED_ONLY_RATE_LIMITER_DIFF",
    }
    state: StudyState = {
        "session_id": "s-1",
        "user_id": "u-1",
        "ingested_item_id": "i-1",
        "user_note": None,
        "diff_context": "FULL_FALLBACK_DIFF",
        "target_concepts": [legacy_target, scoped_target],
        "concept_idx": 0,
        "drilldown_level": 0,
        "retrieved_docs": [],
        "current_question": None,
        "last_user_answer": None,
        "reveal_requested": False,
        "last_rubric": None,
        "pending_turns": [],
        "completed_concept_outcomes": [],
        "completed": False,
    }

    # Index 0 has no scoped_diff_context (legacy checkpoint) -> uses session diff_context
    assert _concept_diff_context(state) == "FULL_FALLBACK_DIFF"
    # Index 1 has scoped_diff_context -> uses scoped context
    state["concept_idx"] = 1
    assert _concept_diff_context(state) == "SCOPED_ONLY_RATE_LIMITER_DIFF"
