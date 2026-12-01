"""Unit tests for OllamaEmbeddingClient and DeterministicHashEmbeddingClient."""

import json
import math

import httpx
import pytest

from dt_backend.services.embedding_client import (
    DeterministicHashEmbeddingClient,
    EmbeddingClientError,
    OllamaEmbeddingClient,
)


async def test_ollama_embedding_client_batches_and_validates_dimensions() -> None:
    calls: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "bge-m3"
        inputs = body["input"]
        calls.append(inputs)
        vectors = [[0.25] * 8 for _ in inputs]
        return httpx.Response(200, json={"embeddings": vectors})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        embedder = OllamaEmbeddingClient(
            model="bge-m3",
            dimension=8,
            batch_size=2,
            http_client=client,
        )
        out = await embedder.embed_texts(["a", "b", "c"])

    assert len(calls) == 2
    assert calls == [["a", "b"], ["c"]]
    assert len(out) == 3
    assert all(len(v) == 8 for v in out)


async def test_ollama_embedding_client_surfaces_actionable_errors() -> None:
    def not_found_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "model not found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(not_found_handler)) as client:
        embedder = OllamaEmbeddingClient(model="bge-m3", dimension=8, http_client=client)
        with pytest.raises(EmbeddingClientError, match="ollama pull bge-m3"):
            await embedder.embed_query("test")

    def bad_dim_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [[1.0, 2.0]]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_dim_handler)) as client:
        embedder = OllamaEmbeddingClient(model="bge-m3", dimension=8, http_client=client)
        with pytest.raises(EmbeddingClientError, match="임베딩 차원 불일치"):
            await embedder.embed_query("test")

    def connect_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(connect_error_handler)) as client:
        embedder = OllamaEmbeddingClient(model="bge-m3", dimension=8, http_client=client)
        with pytest.raises(EmbeddingClientError, match="ollama serve"):
            await embedder.embed_query("test")


async def test_deterministic_hash_embedder_produces_normalized_vectors() -> None:
    embedder = DeterministicHashEmbeddingClient(dimension=64)
    v1 = await embedder.embed_query("SELECT FOR UPDATE row lock")
    v2 = await embedder.embed_query("SELECT FOR UPDATE transaction")
    v3 = await embedder.embed_query("CORS SameSite cookie")

    assert len(v1) == 64
    assert math.isclose(sum(x * x for x in v1), 1.0, rel_tol=1e-6)
    sim_12 = sum(a * b for a, b in zip(v1, v2, strict=True))
    sim_13 = sum(a * b for a, b in zip(v1, v3, strict=True))
    assert sim_12 > sim_13
