"""Unit tests for M1.1 security helpers, settings, and ORM metadata declarations."""

from dt_backend.core.config import Settings
from dt_backend.core.security import (
    API_TOKEN_PREFIX,
    generate_api_token,
    hash_api_token,
    hash_password,
    verify_password,
)
from dt_backend.models import Base


def test_argon2id_password_hashing_uses_unique_salt() -> None:
    h1 = hash_password("correct-horse-battery-staple")
    h2 = hash_password("correct-horse-battery-staple")

    assert h1.startswith("$argon2id$")
    assert h1 != h2
    assert verify_password("correct-horse-battery-staple", h1) is True
    assert verify_password("wrong-password", h1) is False
    assert verify_password("anything", "not-a-valid-hash") is False


def test_api_token_generation_and_deterministic_sha256_hash() -> None:
    raw, prefix, digest = generate_api_token()

    assert raw.startswith(API_TOKEN_PREFIX)
    assert prefix == raw[:16]
    assert len(digest) == 64
    assert hash_api_token(raw) == digest


def test_default_settings_match_phase1_decisions() -> None:
    settings = Settings(_env_file=None)

    assert settings.ai_light_model == "gpt-5.4-mini"
    assert settings.ai_strong_model == "gpt-5.5"
    assert settings.embedding_model == "bge-m3"
    assert settings.embedding_dimension == 1024


def test_all_eight_core_tables_and_key_indexes_are_registered() -> None:
    expected_tables = {
        "users",
        "api_tokens",
        "concepts",
        "user_concept_mastery",
        "doc_chunks",
        "ingested_items",
        "study_sessions",
        "study_turns",
    }
    assert expected_tables == set(Base.metadata.tables.keys())

    user_indexes = {idx.name for idx in Base.metadata.tables["users"].indexes}
    assert "uq_users_provider_external_sub" in user_indexes

    ingested_indexes = {idx.name for idx in Base.metadata.tables["ingested_items"].indexes}
    assert "uq_ingested_user_repo_commit" in ingested_indexes
    assert "ix_ingested_user_queue_priority" in ingested_indexes

    doc_indexes = {idx.name for idx in Base.metadata.tables["doc_chunks"].indexes}
    assert "ix_doc_chunks_search_tsv_gin" in doc_indexes
    assert "ix_doc_chunks_embedding_hnsw" in doc_indexes
