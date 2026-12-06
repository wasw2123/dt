"""Hybrid RAG retriever combining PostgreSQL FTS + BM25 and pgvector via RRF."""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel
from rank_bm25 import BM25Okapi
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.models import DocChunk
from dt_backend.services.embedding_client import EmbeddingClient

_ASCII_IDENT_RE = re.compile(r"[a-z0-9_]+")
_HANGUL_WORD_RE = re.compile(r"[가-힣]{2,}")
_SAFE_TSQUERY_TOKEN_RE = re.compile(r"^[a-z0-9가-힣_]{2,}$")


class RetrievedDocChunk(BaseModel):
    chunk_id: uuid.UUID
    source_name: str
    domain: str
    section_title: str
    source_url: str
    content: str
    rrf_score: float
    vector_rank: int | None = None
    keyword_rank: int | None = None


@dataclass(frozen=True)
class RrfRankedId:
    chunk_id: uuid.UUID
    rrf_score: float
    vector_rank: int | None
    keyword_rank: int | None


def tokenize_for_bm25(text: str) -> list[str]:
    """Tokenize mixed Korean/English/code text with identifier sub-tokens and Hangul bigrams."""
    lowered = text.lower()
    tokens: list[str] = []

    for ident in _ASCII_IDENT_RE.findall(lowered):
        tokens.append(ident)
        if "_" in ident:
            tokens.extend(part for part in ident.split("_") if len(part) >= 2)

    for word in _HANGUL_WORD_RE.findall(lowered):
        tokens.append(word)
        if len(word) >= 3:
            tokens.extend(word[i : i + 2] for i in range(len(word) - 1))

    return tokens


def build_or_tsquery_string(query: str, *, max_terms: int = 16) -> str | None:
    """Build a safe PostgreSQL `to_tsquery('simple', ...)` OR expression from query terms."""
    lowered = query.lower()
    raw_terms = _ASCII_IDENT_RE.findall(lowered) + _HANGUL_WORD_RE.findall(lowered)
    seen: list[str] = []
    for term in raw_terms:
        if _SAFE_TSQUERY_TOKEN_RE.match(term) and term not in seen:
            seen.append(term)
        if len(seen) >= max_terms:
            break
    if not seen:
        return None
    return " | ".join(seen)


def fuse_rankings_rrf(
    vector_ids: Sequence[uuid.UUID],
    keyword_ids: Sequence[uuid.UUID],
    *,
    k: int = 60,
    top_n: int = 5,
) -> list[RrfRankedId]:
    """Combine 1-indexed vector and keyword rank lists using Reciprocal Rank Fusion."""
    vec_ranks = {cid: idx + 1 for idx, cid in enumerate(vector_ids)}
    kw_ranks = {cid: idx + 1 for idx, cid in enumerate(keyword_ids)}
    all_ids = list(dict.fromkeys([*vector_ids, *keyword_ids]))

    fused: list[RrfRankedId] = []
    for cid in all_ids:
        v_rank = vec_ranks.get(cid)
        k_rank = kw_ranks.get(cid)
        score = 0.0
        if v_rank is not None:
            score += 1.0 / (k + v_rank)
        if k_rank is not None:
            score += 1.0 / (k + k_rank)
        fused.append(
            RrfRankedId(
                chunk_id=cid,
                rrf_score=score,
                vector_rank=v_rank,
                keyword_rank=k_rank,
            )
        )

    fused.sort(
        key=lambda item: (
            -item.rrf_score,
            min(r for r in (item.vector_rank, item.keyword_rank) if r is not None),
            item.vector_rank if item.vector_rank is not None else 10**9,
        )
    )
    return fused[:top_n]


_BM25Fingerprint = tuple[int, datetime | None, int, int]


@dataclass(frozen=True)
class _BM25CacheEntry:
    fingerprint: _BM25Fingerprint
    chunk_ids: list[uuid.UUID]
    bm25: BM25Okapi | None


class HybridRagRetriever:
    """Hybrid official-documentation retriever (`pgvector` cosine + PostgreSQL FTS/BM25 RRF)."""

    def __init__(self) -> None:
        self._bm25_cache: dict[str | None, _BM25CacheEntry] = {}
        self.bm25_cache_hits: int = 0
        self.bm25_cache_misses: int = 0

    def clear_cache(self) -> None:
        """Clear all in-memory BM25 corpus index caches."""
        self._bm25_cache.clear()

    async def _compute_corpus_fingerprint(
        self,
        db: AsyncSession,
        *,
        domain: str | None,
    ) -> _BM25Fingerprint:
        """Compute a lightweight DB-side corpus fingerprint without transferring chunk texts."""
        content_sig = func.hashtext(
            func.concat(DocChunk.id, ":", DocChunk.section_title, ":", DocChunk.content)
        )
        stmt = select(
            func.count(DocChunk.id),
            func.max(DocChunk.created_at),
            func.coalesce(func.sum(func.length(DocChunk.content)), 0),
            func.coalesce(func.bit_xor(content_sig), 0),
        )
        if domain:
            stmt = stmt.where(DocChunk.domain == domain)
        row = (await db.execute(stmt)).one()
        return (int(row[0]), row[1], int(row[2]), int(row[3]))

    async def _get_or_build_bm25(
        self,
        db: AsyncSession,
        *,
        domain: str | None,
    ) -> tuple[list[uuid.UUID], BM25Okapi | None]:
        cache_key = (domain or "").strip() or None
        fingerprint = await self._compute_corpus_fingerprint(db, domain=cache_key)
        cached = self._bm25_cache.get(cache_key)
        if cached is not None and cached.fingerprint == fingerprint:
            self.bm25_cache_hits += 1
            return cached.chunk_ids, cached.bm25

        self.bm25_cache_misses += 1
        if fingerprint[0] == 0:
            # Avoid caching empty results for unknown/arbitrary domain keys
            self._bm25_cache.pop(cache_key, None)
            return [], None

        corpus_stmt = select(DocChunk.id, DocChunk.section_title, DocChunk.content).order_by(
            DocChunk.id.asc()
        )
        if cache_key:
            corpus_stmt = corpus_stmt.where(DocChunk.domain == cache_key)
        corpus_rows = (await db.execute(corpus_stmt)).all()

        chunk_ids = [row[0] for row in corpus_rows]
        tokenized_docs = [
            tokenize_for_bm25(f"{title} {content}") or ["_"] for _, title, content in corpus_rows
        ]
        bm25 = BM25Okapi(tokenized_docs) if tokenized_docs else None
        if len(self._bm25_cache) >= 32 and cache_key not in self._bm25_cache:
            oldest_key = next(iter(self._bm25_cache))
            self._bm25_cache.pop(oldest_key, None)
        self._bm25_cache[cache_key] = _BM25CacheEntry(
            fingerprint=fingerprint,
            chunk_ids=chunk_ids,
            bm25=bm25,
        )
        return chunk_ids, bm25

    async def retrieve_vector_only(
        self,
        db: AsyncSession,
        embedder: EmbeddingClient,
        query: str,
        *,
        domain: str | None = None,
        top_k: int = 5,
    ) -> list[RetrievedDocChunk]:
        if not query.strip():
            return []

        q_vec = await embedder.embed_query(query)
        stmt = select(DocChunk)
        if domain:
            stmt = stmt.where(DocChunk.domain == domain)
        stmt = stmt.order_by(DocChunk.embedding.cosine_distance(q_vec)).limit(top_k)

        rows = (await db.scalars(stmt)).all()
        return [
            RetrievedDocChunk(
                chunk_id=row.id,
                source_name=row.source_name,
                domain=row.domain,
                section_title=row.section_title,
                source_url=row.source_url,
                content=row.content,
                rrf_score=1.0 / (60 + idx + 1),
                vector_rank=idx + 1,
                keyword_rank=None,
            )
            for idx, row in enumerate(rows)
        ]

    async def retrieve(
        self,
        db: AsyncSession,
        embedder: EmbeddingClient,
        query: str,
        *,
        domain: str | None = None,
        top_k: int = 5,
        candidate_k: int = 15,
        rrf_k: int = 60,
    ) -> list[RetrievedDocChunk]:
        if not query.strip():
            return []

        # Path A: Dense vector search via pgvector HNSW cosine distance
        q_vec = await embedder.embed_query(query)
        vec_stmt = select(DocChunk.id)
        if domain:
            vec_stmt = vec_stmt.where(DocChunk.domain == domain)
        vec_stmt = vec_stmt.order_by(DocChunk.embedding.cosine_distance(q_vec)).limit(candidate_k)
        vector_ids = list((await db.scalars(vec_stmt)).all())

        # Path B: Keyword search combining PostgreSQL FTS (`search_tsv` GIN) + BM25Okapi
        keyword_ids = await self._retrieve_keyword_ids(
            db,
            query,
            domain=domain,
            candidate_k=candidate_k,
            rrf_k=rrf_k,
        )

        fused = fuse_rankings_rrf(vector_ids, keyword_ids, k=rrf_k, top_n=top_k)
        if not fused:
            return []

        winning_ids = [item.chunk_id for item in fused]
        rows_by_id = {
            row.id: row
            for row in (
                await db.scalars(select(DocChunk).where(DocChunk.id.in_(winning_ids)))
            ).all()
        }

        results: list[RetrievedDocChunk] = []
        for item in fused:
            row = rows_by_id.get(item.chunk_id)
            if row is None:
                continue
            results.append(
                RetrievedDocChunk(
                    chunk_id=row.id,
                    source_name=row.source_name,
                    domain=row.domain,
                    section_title=row.section_title,
                    source_url=row.source_url,
                    content=row.content,
                    rrf_score=item.rrf_score,
                    vector_rank=item.vector_rank,
                    keyword_rank=item.keyword_rank,
                )
            )
        return results

    async def _retrieve_keyword_ids(
        self,
        db: AsyncSession,
        query: str,
        *,
        domain: str | None,
        candidate_k: int,
        rrf_k: int,
    ) -> list[uuid.UUID]:
        # 1) PostgreSQL GIN FTS rank
        fts_ids: list[uuid.UUID] = []
        tsq_str = build_or_tsquery_string(query)
        if tsq_str:
            tsq = func.to_tsquery("simple", tsq_str)
            fts_stmt = select(DocChunk.id).where(DocChunk.search_tsv.op("@@")(tsq))
            if domain:
                fts_stmt = fts_stmt.where(DocChunk.domain == domain)
            fts_stmt = fts_stmt.order_by(func.ts_rank_cd(DocChunk.search_tsv, tsq).desc()).limit(
                candidate_k
            )
            fts_ids = list((await db.scalars(fts_stmt)).all())

        # 2) Cached Python BM25Okapi with Korean bigram + identifier sub-tokenization
        bm25_ids: list[uuid.UUID] = []
        query_tokens = tokenize_for_bm25(query)
        if query_tokens:
            chunk_ids, bm25 = await self._get_or_build_bm25(db, domain=domain)
            if bm25 is not None and chunk_ids:
                scores = bm25.get_scores(query_tokens)
                scored_pairs = [
                    (chunk_ids[i], float(scores[i]))
                    for i in range(len(chunk_ids))
                    if scores[i] > 0.0
                ]
                scored_pairs.sort(key=lambda pair: -pair[1])
                bm25_ids = [cid for cid, _ in scored_pairs[:candidate_k]]

        if fts_ids and bm25_ids:
            combined = fuse_rankings_rrf(fts_ids, bm25_ids, k=rrf_k, top_n=candidate_k)
            return [c.chunk_id for c in combined]
        return fts_ids or bm25_ids
