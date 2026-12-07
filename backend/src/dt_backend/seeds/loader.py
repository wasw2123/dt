"""Idempotent database seed loader for concepts, official doc chunks, and PKB initial mastery."""

import argparse
import asyncio
import getpass
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.core.config import get_settings
from dt_backend.core.database import build_engine, build_session_factory
from dt_backend.core.security import generate_api_token, hash_password
from dt_backend.models import ApiToken, Concept, DocChunk, User, UserConceptMastery
from dt_backend.seeds.chunker import load_and_validate_seed_files
from dt_backend.services.embedding_client import EmbeddingClient, build_embedding_client

DEFAULT_SEEDS_DIR = Path(__file__).resolve().parents[4] / "seeds"
DEFAULT_OWNER_EMAIL = "owner@deep-teaching.local"


@dataclass(frozen=True)
class SeedLoadSummary:
    concepts_upserted: int
    doc_chunks_upserted: int
    mastery_seeded: int
    owner_user_id: uuid.UUID | None = None
    issued_api_token: str | None = None


def _compute_initial_next_review(status: str, pass_streak: int, now: datetime) -> datetime:
    if status == "pass":
        if pass_streak >= 3:
            return now + timedelta(days=60)
        if pass_streak == 2:
            return now + timedelta(days=30)
        return now + timedelta(days=14)
    if status == "partial":
        return now + timedelta(days=3)
    return now + timedelta(days=1)


async def load_all_seeds(
    db: AsyncSession,
    embedder: EmbeddingClient,
    *,
    seeds_dir: Path = DEFAULT_SEEDS_DIR,
    owner_email: str | None = DEFAULT_OWNER_EMAIL,
    issue_cli_token: bool = False,
) -> SeedLoadSummary:
    """Upsert concepts, official doc chunks, and initial PKB mastery without duplicating rows."""
    concept_seeds, mastery_seeds, raw_chunks = load_and_validate_seed_files(seeds_dir)

    # 1. Upsert Global Seed Concepts (only re-embed new or modified rows)
    existing_concepts = {
        c.slug: c
        for c in (
            await db.scalars(select(Concept).where(Concept.owner_user_id.is_(None)))
        ).all()
    }
    concepts_to_embed = [
        item
        for item in concept_seeds
        if item.slug not in existing_concepts
        or existing_concepts[item.slug].embedding is None
        or existing_concepts[item.slug].name != item.name
        or existing_concepts[item.slug].summary != item.summary
    ]
    concept_vectors: dict[str, list[float]] = {}
    if concepts_to_embed:
        texts = [f"{item.name}\n{item.summary}" for item in concepts_to_embed]
        vecs = await embedder.embed_texts(texts)
        concept_vectors = {
            item.slug: vec for item, vec in zip(concepts_to_embed, vecs, strict=True)
        }

    for item in concept_seeds:
        row = existing_concepts.get(item.slug)
        if row is None:
            row = Concept(
                slug=item.slug,
                domain=item.domain,
                name=item.name,
                summary=item.summary,
                prerequisites=item.prerequisites,
                is_seed=True,
                embedding=concept_vectors[item.slug],
            )
            db.add(row)
            existing_concepts[item.slug] = row
        else:
            row.domain = item.domain
            row.name = item.name
            row.summary = item.summary
            row.prerequisites = item.prerequisites
            row.is_seed = True
            if item.slug in concept_vectors:
                row.embedding = concept_vectors[item.slug]

    await db.flush()

    # 2. Upsert Official DocChunks keyed by (source_name, section_title, chunk_index)
    existing_chunks = {
        (ch.source_name, ch.section_title, ch.chunk_index): ch
        for ch in (await db.scalars(select(DocChunk))).all()
    }
    chunks_to_embed = [
        ch
        for ch in raw_chunks
        if (ch.source_name, ch.section_title, ch.chunk_index) not in existing_chunks
        or existing_chunks[(ch.source_name, ch.section_title, ch.chunk_index)].content
        != ch.content
    ]
    chunk_vectors: dict[tuple[str, str, int], list[float]] = {}
    if chunks_to_embed:
        texts = [f"{ch.section_title}\n{ch.content}" for ch in chunks_to_embed]
        vecs = await embedder.embed_texts(texts)
        chunk_vectors = {
            (ch.source_name, ch.section_title, ch.chunk_index): vec
            for ch, vec in zip(chunks_to_embed, vecs, strict=True)
        }

    for ch in raw_chunks:
        key = (ch.source_name, ch.section_title, ch.chunk_index)
        existing = existing_chunks.get(key)
        if existing is None:
            db.add(
                DocChunk(
                    source_name=ch.source_name,
                    domain=ch.domain,
                    section_title=ch.section_title,
                    source_url=ch.source_url,
                    chunk_index=ch.chunk_index,
                    content=ch.content,
                    embedding=chunk_vectors[key],
                )
            )
        else:
            existing.domain = ch.domain
            existing.source_url = ch.source_url
            existing.content = ch.content
            if key in chunk_vectors:
                existing.embedding = chunk_vectors[key]

    await db.flush()

    # 3. Seed owner User + PKB initial mastery (never overwrite rows verified in live study)
    owner_user_id: uuid.UUID | None = None
    issued_token: str | None = None
    mastery_seeded = 0

    if owner_email:
        owner = await db.scalar(select(User).where(User.email == owner_email))
        if owner is None:
            owner = User(email=owner_email, auth_provider="local", is_demo=False)
            db.add(owner)
            await db.flush()
        owner_user_id = owner.id

        if issue_cli_token:
            raw_token, prefix, token_hash = generate_api_token()
            db.add(
                ApiToken(
                    user_id=owner.id,
                    name="local-dt-cli",
                    token_prefix=prefix,
                    token_hash=token_hash,
                )
            )
            issued_token = raw_token

        existing_masteries = {
            m.concept_id: m
            for m in (
                await db.scalars(
                    select(UserConceptMastery).where(UserConceptMastery.user_id == owner.id)
                )
            ).all()
        }
        now = datetime.now(UTC)
        for m_seed in mastery_seeds:
            concept_row = existing_concepts[m_seed.slug]
            cur = existing_masteries.get(concept_row.id)
            if cur is None:
                db.add(
                    UserConceptMastery(
                        user_id=owner.id,
                        concept_id=concept_row.id,
                        status=m_seed.status,
                        pass_streak=m_seed.pass_streak,
                        next_review_at=_compute_initial_next_review(
                            m_seed.status, m_seed.pass_streak, now
                        ),
                        last_note=m_seed.last_note,
                    )
                )
                mastery_seeded += 1
            elif cur.last_verified_at is None:
                cur.status = m_seed.status
                cur.pass_streak = m_seed.pass_streak
                cur.last_note = m_seed.last_note

    await db.commit()
    return SeedLoadSummary(
        concepts_upserted=len(concept_seeds),
        doc_chunks_upserted=len(raw_chunks),
        mastery_seeded=mastery_seeded,
        owner_user_id=owner_user_id,
        issued_api_token=issued_token,
    )


async def set_owner_password(
    db: AsyncSession,
    *,
    owner_email: str,
    plain_password: str,
) -> uuid.UUID:
    """Set or update the Argon2id password hash for a local owner account."""
    if len(plain_password.strip()) < 8:
        raise ValueError("비밀번호는 최소 8자 이상이어야 합니다.")

    owner = await db.scalar(
        select(User).where(User.email == owner_email.strip(), User.is_demo.is_(False))
    )
    if owner is None:
        owner = User(email=owner_email.strip(), auth_provider="local", is_demo=False)
        db.add(owner)
        await db.flush()

    owner.password_hash = hash_password(plain_password)
    await db.commit()
    return owner.id


async def _cli_main() -> None:
    parser = argparse.ArgumentParser(description="Load 5-domain seeds into PostgreSQL.")
    parser.add_argument("--owner-email", default=DEFAULT_OWNER_EMAIL)
    parser.add_argument(
        "--issue-token",
        action="store_true",
        help="Issue a fresh Personal API Token for local dt CLI.",
    )
    parser.add_argument(
        "--set-password",
        action="store_true",
        help="Prompt securely (or read via --password-stdin) to set owner's Argon2id password.",
    )
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read owner password from stdin when combined with --set-password.",
    )
    args = parser.parse_args()

    new_password: str | None = None
    if args.set_password:
        if args.password_stdin:
            new_password = sys.stdin.readline().rstrip("\r\n")
        else:
            pw1 = getpass.getpass("Owner password (min 8 chars): ")
            pw2 = getpass.getpass("Confirm owner password: ")
            if pw1 != pw2:
                raise SystemExit("[ERROR] 비밀번호 확인이 일치하지 않습니다.")
            new_password = pw1
        if len(new_password.strip()) < 8:
            raise SystemExit("[ERROR] 비밀번호는 최소 8자 이상이어야 합니다.")

    settings = get_settings()
    engine = build_engine(settings.database_url)
    session_factory = build_session_factory(engine)
    embedder = build_embedding_client(settings)

    try:
        async with session_factory() as session:
            summary = await load_all_seeds(
                session,
                embedder,
                owner_email=args.owner_email,
                issue_cli_token=args.issue_token,
            )
            print(
                f"[OK] concepts={summary.concepts_upserted}, "
                f"doc_chunks={summary.doc_chunks_upserted}, "
                f"mastery_seeded={summary.mastery_seeded}"
            )
            if new_password is not None:
                await set_owner_password(
                    session,
                    owner_email=args.owner_email,
                    plain_password=new_password,
                )
                print(f"[OK] owner password updated for {args.owner_email}")
            if summary.issued_api_token:
                print(f"[TOKEN] DT_API_TOKEN={summary.issued_api_token}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_cli_main())
