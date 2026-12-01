"""Unit tests for RRF fusion determinism and mixed Korean/code BM25 tokenization."""

import math
import uuid

from dt_backend.services.rag_retriever import (
    build_or_tsquery_string,
    fuse_rankings_rrf,
    tokenize_for_bm25,
)


def test_fuse_rankings_rrf_computes_exact_scores_and_handles_single_side_hits() -> None:
    id_both = uuid.UUID("00000000-0000-0000-0000-000000000001")
    id_vec_only = uuid.UUID("00000000-0000-0000-0000-000000000002")
    id_kw_only = uuid.UUID("00000000-0000-0000-0000-000000000003")

    # id_both is rank 1 in vector and rank 2 in keyword -> 1/61 + 1/62
    fused = fuse_rankings_rrf(
        vector_ids=[id_both, id_vec_only],
        keyword_ids=[id_kw_only, id_both],
        k=60,
        top_n=3,
    )

    assert [f.chunk_id for f in fused] == [id_both, id_kw_only, id_vec_only]
    expected_top = (1.0 / 61.0) + (1.0 / 62.0)
    assert math.isclose(fused[0].rrf_score, expected_top, rel_tol=1e-9)
    assert fused[0].vector_rank == 1
    assert fused[0].keyword_rank == 2
    assert fused[1].vector_rank is None
    assert fused[1].keyword_rank == 1


def test_tokenize_for_bm25_bridges_korean_particles_and_snake_case_identifiers() -> None:
    q_tokens = set(tokenize_for_bm25("복합 인덱스의 컬럼 순서 async_def SameSite=None"))
    d_tokens = set(tokenize_for_bm25("복합 인덱스가 정렬하는 순서 async def samesite"))

    # Shared Hangul bigrams ("인덱", "덱스") bridge particle differences ("인덱스의" vs "인덱스가")
    assert "인덱" in q_tokens and "인덱" in d_tokens
    assert "async" in q_tokens and "async" in d_tokens
    assert "samesite" in q_tokens and "samesite" in d_tokens


def test_build_or_tsquery_string_filters_punctuation_injection() -> None:
    tsq = build_or_tsquery_string("EXPLAIN ANALYZE; DROP TABLE -- SameSite=Lax")
    assert tsq == "explain | analyze | drop | table | samesite | lax"
