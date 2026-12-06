"""Unit tests validating 5-domain seed integrity and markdown corpus chunking."""

from pathlib import Path

import pytest

from dt_backend.seeds.chunker import (
    SeedValidationError,
    load_and_validate_seed_files,
    parse_corpus_markdown,
)

SEEDS_DIR = Path(__file__).resolve().parents[3] / "seeds"


def test_real_seed_files_pass_referential_integrity_and_domain_coverage() -> None:
    concepts, masteries, doc_chunks = load_and_validate_seed_files(SEEDS_DIR)

    assert len(concepts) >= 40
    domains = {c.domain for c in concepts}
    assert domains == {
        "python-async",
        "db-sql",
        "http-security",
        "cache-queue",
        "llm-rag",
    }

    mastery_by_slug = {m.slug: m for m in masteries}
    # Verify PKB Stage 1 passed items and Stage 2+ weak items are accurately mapped
    assert mastery_by_slug["python-process-memory-isolation"].status == "pass"
    assert mastery_by_slug["fastapi-async-def-sync-blocking"].status == "pass"
    assert mastery_by_slug["http-cors-vs-csrf-preflight"].status == "fail"
    assert mastery_by_slug["db-composite-index-column-order"].status == "fail"

    chunk_domains = {ch.domain for ch in doc_chunks}
    assert chunk_domains == domains
    assert len(doc_chunks) >= 40
    assert all(ch.source_url.startswith("https://") for ch in doc_chunks)
    assert all("Source:" not in ch.content for ch in doc_chunks)


def test_parse_corpus_markdown_splits_long_sections_with_overlap() -> None:
    md = (
        "---\n"
        "source_name: Test Docs\n"
        "domain: db-sql\n"
        "default_url: https://example.com/default\n"
        "---\n\n"
        "## Long Section\n"
        "Source: https://example.com/custom\n\n"
        + ("First paragraph content. " * 20)
        + "\n\n"
        + ("Second paragraph content. " * 20)
    )
    chunks = parse_corpus_markdown(md, max_chars=600, overlap_chars=80)

    assert len(chunks) == 2
    assert chunks[0].chunk_index == 0
    assert chunks[1].chunk_index == 1
    assert chunks[0].source_url == "https://example.com/custom"
    assert "First paragraph content." in chunks[1].content  # overlap preserved


def test_parse_corpus_markdown_rejects_missing_frontmatter() -> None:
    with pytest.raises(SeedValidationError):
        parse_corpus_markdown("## No Frontmatter\nBody text")
