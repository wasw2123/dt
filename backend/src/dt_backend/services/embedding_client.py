"""EmbeddingClient abstraction and local Ollama (bge-m3 1024d) adapter."""

import hashlib
import math
import re
from collections.abc import Sequence
from typing import Protocol

import httpx

from dt_backend.core.config import Settings


class EmbeddingClientError(RuntimeError):
    """Raised when the local embedding service fails or returns invalid dimensions."""


class EmbeddingClient(Protocol):
    @property
    def dimension(self) -> int: ...

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


class OllamaEmbeddingClient:
    """Async client for Ollama's `/api/embed` endpoint (default: `bge-m3`, 1024d)."""

    def __init__(
        self,
        *,
        base_url: str = "http://localhost:11434",
        model: str = "bge-m3",
        dimension: int = 1024,
        batch_size: int = 32,
        timeout_seconds: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._dimension = dimension
        self._batch_size = max(1, batch_size)
        self._timeout = timeout_seconds
        self._http_client = http_client

    @property
    def dimension(self) -> int:
        return self._dimension

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []

        results: list[list[float]] = []
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self._timeout)

        try:
            for start in range(0, len(texts), self._batch_size):
                batch = list(texts[start : start + self._batch_size])
                vectors = await self._embed_batch(client, batch)
                results.extend(vectors)
        finally:
            if owns_client:
                await client.aclose()

        return results

    async def embed_query(self, text: str) -> list[float]:
        vectors = await self.embed_texts([text])
        return vectors[0]

    async def _embed_batch(
        self,
        client: httpx.AsyncClient,
        batch: list[str],
    ) -> list[list[float]]:
        url = f"{self._base_url}/api/embed"
        try:
            response = await client.post(
                url,
                json={"model": self._model, "input": batch},
            )
        except httpx.RequestError as exc:
            raise EmbeddingClientError(
                f"로컬 Ollama 서버({self._base_url})에 연결할 수 없습니다. "
                "`ollama serve` 실행 상태를 확인하세요."
            ) from exc

        if response.status_code == 404:
            raise EmbeddingClientError(
                f"Ollama에서 '{self._model}' 임베딩 모델을 찾을 수 없습니다(HTTP 404). "
                f"`ollama pull {self._model}` 명령으로 모델을 설치하세요."
            )
        if response.status_code != 200:
            raise EmbeddingClientError(
                f"Ollama 임베딩 호출 실패 (HTTP {response.status_code}): {response.text[:200]}"
            )

        payload = response.json()
        embeddings = payload.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(batch):
            raise EmbeddingClientError(
                "Ollama 응답의 embeddings 개수가 입력 배치 크기와 일치하지 않습니다."
            )

        validated: list[list[float]] = []
        for vec in embeddings:
            if not isinstance(vec, list) or len(vec) != self._dimension:
                actual = len(vec) if isinstance(vec, list) else type(vec).__name__
                raise EmbeddingClientError(
                    f"임베딩 차원 불일치: 기대 차원 {self._dimension}, 실제 응답 {actual}"
                )
            validated.append([float(v) for v in vec])
        return validated


_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[가-힣]{2,}")


class DeterministicHashEmbeddingClient:
    """Fast, offline deterministic unit-vector embedder for unit and mock tests."""

    def __init__(self, *, dimension: int = 1024) -> None:
        self._dimension = dimension

    @property
    def dimension(self) -> int:
        return self._dimension

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._encode_one(t) for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._encode_one(text)

    def _encode_one(self, text: str) -> list[float]:
        vec = [0.0] * self._dimension
        tokens = _TOKEN_RE.findall(text.lower()) or [text.lower()]
        for tok in tokens:
            digest = hashlib.sha256(tok.encode("utf-8")).digest()
            bucket = int.from_bytes(digest[:4], "big") % self._dimension
            sign = 1.0 if digest[4] % 2 == 0 else -1.0
            vec[bucket] += sign

        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]


def build_embedding_client(settings: Settings) -> EmbeddingClient:
    backend = settings.embedding_backend.lower()
    if backend == "ollama":
        return OllamaEmbeddingClient(
            base_url=settings.embedding_base_url,
            model=settings.embedding_model,
            dimension=settings.embedding_dimension,
        )
    if backend == "deterministic":
        return DeterministicHashEmbeddingClient(dimension=settings.embedding_dimension)
    raise EmbeddingClientError(f"지원하지 않는 EMBEDDING_BACKEND 설정입니다: {backend}")
