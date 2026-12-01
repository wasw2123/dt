"""Markdown corpus chunker and YAML seed validator."""

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\s*\n", re.S)
_H2_SPLIT_RE = re.compile(r"(?m)^##\s+(.+?)\s*$")
_SOURCE_LINE_RE = re.compile(r"\ASource:\s*(https?://\S+)\s*\n?", re.I)

VALID_MASTERY_STATUSES = frozenset({"unknown", "fail", "partial", "pass"})


class SeedValidationError(ValueError):
    """Raised when seed YAML or corpus markdown violates integrity rules."""


@dataclass(frozen=True)
class ConceptSeedItem:
    slug: str
    domain: str
    name: str
    summary: str
    prerequisites: list[str]


@dataclass(frozen=True)
class InitialMasterySeedItem:
    slug: str
    status: str
    pass_streak: int
    last_note: str | None


@dataclass(frozen=True)
class RawDocChunk:
    source_name: str
    domain: str
    section_title: str
    source_url: str
    chunk_index: int
    content: str


def _chunk_text_by_paragraphs(
    text: str,
    *,
    max_chars: int,
    overlap_chars: int,
) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return []
    if len(stripped) <= max_chars:
        return [stripped]

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", stripped) if p.strip()]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for para in paragraphs:
        projected = current_len + (2 if current else 0) + len(para)
        if current and projected > max_chars:
            joined = "\n\n".join(current)
            chunks.append(joined)
            tail = joined[-overlap_chars:].strip() if overlap_chars > 0 else ""
            current = [tail, para] if tail else [para]
            current_len = sum(len(x) for x in current) + (2 * (len(current) - 1))
        else:
            current.append(para)
            current_len = projected

    if current:
        chunks.append("\n\n".join(current))
    return chunks


def parse_corpus_markdown(
    md_text: str,
    *,
    max_chars: int = 1400,
    overlap_chars: int = 180,
) -> list[RawDocChunk]:
    """Parse a curated official-doc markdown file into section-aware chunks."""
    fm_match = _FRONTMATTER_RE.match(md_text)
    if not fm_match:
        raise SeedValidationError("문서 시드 마크다운에 YAML frontmatter가 없습니다.")

    meta = yaml.safe_load(fm_match.group(1)) or {}
    source_name = str(meta.get("source_name") or "").strip()
    domain = str(meta.get("domain") or "").strip()
    default_url = str(meta.get("default_url") or "").strip()
    if not source_name or not domain or not default_url:
        raise SeedValidationError(
            "frontmatter에 source_name, domain, default_url이 모두 필요합니다."
        )

    body = md_text[fm_match.end() :]
    matches = list(_H2_SPLIT_RE.finditer(body))
    if not matches:
        raise SeedValidationError(f"{source_name}: '## ' 섹션 제목이 최소 1개 필요합니다.")

    chunks: list[RawDocChunk] = []
    for idx, match in enumerate(matches):
        section_title = match.group(1).strip()
        sec_start = match.end()
        sec_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        section_body = body[sec_start:sec_end].strip()

        src_match = _SOURCE_LINE_RE.match(section_body)
        if src_match:
            source_url = src_match.group(1).strip()
            section_body = section_body[src_match.end() :].strip()
        else:
            source_url = default_url

        piece_list = _chunk_text_by_paragraphs(
            section_body,
            max_chars=max_chars,
            overlap_chars=overlap_chars,
        )
        for chunk_idx, content in enumerate(piece_list):
            chunks.append(
                RawDocChunk(
                    source_name=source_name,
                    domain=domain,
                    section_title=section_title,
                    source_url=source_url,
                    chunk_index=chunk_idx,
                    content=content,
                )
            )
    return chunks


def load_and_validate_seed_files(
    seeds_dir: Path,
    *,
    max_chars: int = 1400,
    overlap_chars: int = 180,
) -> tuple[list[ConceptSeedItem], list[InitialMasterySeedItem], list[RawDocChunk]]:
    """Load concepts.yaml, pkb_initial_mastery.yaml, and docs_corpus/*.md with integrity checks."""
    concepts_path = seeds_dir / "concepts.yaml"
    mastery_path = seeds_dir / "pkb_initial_mastery.yaml"
    corpus_dir = seeds_dir / "docs_corpus"

    concepts_raw = yaml.safe_load(concepts_path.read_text(encoding="utf-8")) or {}
    concept_items: list[ConceptSeedItem] = []
    seen_slugs: set[str] = set()

    for row in concepts_raw.get("concepts", []):
        slug = str(row["slug"]).strip()
        if slug in seen_slugs:
            raise SeedValidationError(f"중복된 개념 슬러그: {slug}")
        seen_slugs.add(slug)
        concept_items.append(
            ConceptSeedItem(
                slug=slug,
                domain=str(row["domain"]).strip(),
                name=str(row["name"]).strip(),
                summary=str(row["summary"]).strip(),
                prerequisites=[str(p).strip() for p in row.get("prerequisites", [])],
            )
        )

    for c in concept_items:
        for prereq in c.prerequisites:
            if prereq not in seen_slugs:
                raise SeedValidationError(
                    f"개념 '{c.slug}'의 선행 개념 '{prereq}'이 concepts.yaml에 없습니다."
                )
            if prereq == c.slug:
                raise SeedValidationError(
                    f"개념 '{c.slug}'이 자기 자신을 선행 개념으로 참조합니다."
                )

    mastery_raw = yaml.safe_load(mastery_path.read_text(encoding="utf-8")) or {}
    mastery_items: list[InitialMasterySeedItem] = []
    seen_mastery: set[str] = set()
    for row in mastery_raw.get("initial_mastery", []):
        slug = str(row["slug"]).strip()
        if slug not in seen_slugs:
            raise SeedValidationError(
                f"pkb_initial_mastery.yaml의 '{slug}'가 concepts.yaml에 없습니다."
            )
        if slug in seen_mastery:
            raise SeedValidationError(f"pkb_initial_mastery.yaml에 중복된 슬러그: {slug}")
        seen_mastery.add(slug)
        status = str(row["status"]).strip()
        if status not in VALID_MASTERY_STATUSES:
            raise SeedValidationError(f"유효하지 않은 초기 이해도 상태: {status}")
        mastery_items.append(
            InitialMasterySeedItem(
                slug=slug,
                status=status,
                pass_streak=int(row.get("pass_streak", 0)),
                last_note=str(row["last_note"]).strip() if row.get("last_note") else None,
            )
        )

    doc_chunks: list[RawDocChunk] = []
    for md_file in sorted(corpus_dir.glob("*.md")):
        doc_chunks.extend(
            parse_corpus_markdown(
                md_file.read_text(encoding="utf-8"),
                max_chars=max_chars,
                overlap_chars=overlap_chars,
            )
        )

    if not doc_chunks:
        raise SeedValidationError("docs_corpus에 적재할 문서 청크가 없습니다.")

    return concept_items, mastery_items, doc_chunks
