# 아키텍처 설계 (ARCHITECTURE) — 03-deep_teaching

## 1. 개요

`03-deep_teaching`은 공통 **FastAPI + PostgreSQL(`pgvector` + FTS)** 백엔드 위에 **로컬 `dt` CLI**, **GitHub Webhook(Redis/Celery 비동기 워커)**, **Next.js 웹 UI**가 동일한 도메인 파이프라인을 공유하는 구조다.

```mermaid
flowchart LR
    subgraph Clients["입력 · 소비 클라이언트"]
        CLI["dt CLI (dt-shared 로컬 사전 마스킹)"]
        GH["GitHub Webhook (push)"]
        WEB["Next.js 웹 UI (대시보드 3블록 · 학습 · 비로그인 데모)"]
    end

    subgraph Backend["FastAPI 백엔드 & 비동기 워커"]
        API["FastAPI REST / SSE API<br/>(get_current_user 인증 경계 · 백엔드 2차 마스킹)"]
        Q["Redis + Celery Worker (Phase 2)<br/>(HMAC 검증 · 멱등성 · 2단계 노이즈 필터)"]
        LG["LangGraph 적응형 학습 엔진<br/>(분기 · 2단계 심화 · Pydantic 루브릭 · PostgresSaver)"]
        RAG["하이브리드 검색 모듈<br/>(FTS/BM25 + pgvector RRF)"]
    end

    subgraph Models["AI 모델 추상 계층"]
        LLM["LLMClient<br/>(OpenAI 호환 게이트웨이: 경량/상위 티어)"]
        EMB["EmbeddingClient<br/>(로컬 오픈소스: BAAI/bge-m3 1024d)"]
    end

    subgraph Storage["PostgreSQL 16 + pgvector"]
        DB["users / api_tokens / concepts / user_concept_mastery<br/>doc_chunks / ingested_items / study_sessions / study_turns"]
    end

    CLI -->|"HTTP + Personal API Token"| API
    GH -->|"POST /webhooks/github"| API
    WEB -->|"HTTP / SSE (본인 로그인 또는 데모 세션)"| API

    API --> Q
    API --> LG
    Q --> RAG
    LG --> RAG
    Q --> LLM
    LG --> LLM
    RAG --> EMB
    API --> DB
    Q --> DB
    LG --> DB
    RAG --> DB
```

---

## 2. 기술 스택

| 분류 | 기술 | 선택 근거 |
|---|---|---|
| 언어 · 패키지 | Python 3.13, `uv` 워크스페이스 | 비동기 생태계, 빠른 의존성 해결, `shared`/`backend`/`cli` 모노레포 경계 분리 |
| 웹 프레임워크 | FastAPI (`uvicorn`) | `async def` 비동기 네이티브, Pydantic v2 통합, 자동 OpenAPI |
| ORM · 마이그레이션 | SQLAlchemy 2.0 (async `asyncpg`), Alembic | 타입 안전한 비동기 쿼리, 결정적 `NAMING_CONVENTION` 기반 마이그레이션 |
| 데이터베이스 · 검색 | PostgreSQL 16 + `pgvector` + FTS(`tsvector`/GIN) + `rank-bm25` | 관계형 정합성·복합/부분유니크 인덱스와 벡터(HNSW)·키워드 검색을 단일 DB에서 운영 |
| 상태 기반 학습 엔진 | LangGraph + `langgraph-checkpoint-postgres` (`psycopg`) | 조건부 2단계 심화 분기, `interrupt()` 기반 중단/재개 영속화, CLI↔웹 세션 연속성 |
| 비동기 큐 · 캐시 | Redis 7 + Celery (Phase 2) | Webhook 백그라운드 분석 분리, 데모 Rate Limit |
| LLM · 임베딩 | OpenAI 호환 게이트웨이(`httpx` 비동기), 로컬 `BAAI/bge-m3`(Ollama) | 교육 시설 토큰 활용 및 티어 분리(`gpt-5.4-mini`/`gpt-5.5`), 임베딩 비용 0원·차원 고정 |
| 보안 · 암호화 | `argon2-cffi`, `hashlib.sha256`, `hmac.compare_digest` | 비밀번호 Argon2id, API 토큰 SHA-256 해시, Webhook 상수 시간 HMAC 검증 |
| CLI · 프론트엔드 | Typer + Rich (`dt`), Next.js (Phase 2) | 터미널 UX 최소화, 포트폴리오 웹 대시보드·즉시 데모 제공 |
| 관측성 · 테스트 | `structlog`, `pytest`, `pytest-asyncio`, `ruff` | 구조화 로그, 4계층 자동 검증 및 정량 평가 |

---

## 3. 워크스페이스 디렉터리 구조

```text
03-deep_teaching/
├── pyproject.toml                   # uv workspace 루트 (pytest, ruff 설정)
├── docker-compose.yml               # pgvector/pgvector:pg16 (5433) + redis:7-alpine (6380)
├── docker/init-db.sql               # deep_teaching / deep_teaching_test DB 및 vector 확장 생성
├── .env.example
├── docs/
│   ├── PRD.md                       # 요구사항, 비즈니스 수치 규칙, 엣지케이스
│   ├── ARCHITECTURE.md              # 본 문서 (기술 아키텍처, 스키마, API/CLI 명세)
│   ├── ADR.md                       # 주요 기술 결정 근거 및 트레이드오프
│   └── VERIFICATION.md              # 4계층 검증 전략 및 마일스톤 통과 기준
├── packages/shared/                 # dt-shared: CLI·백엔드 공용 순수 Python 패키지
│   └── src/dt_shared/
│       ├── sanitizer.py             # 제외 파일 · 민감정보 정규식 마스킹 · 소스 우선 선별
│       ├── diff_parser.py           # unidiff 파싱 · Python ast 함수/클래스 본문 추출
│       └── schemas.py               # CLI-백엔드 공통 요청/응답 Pydantic 스키마
├── backend/                         # dt-backend: FastAPI + RAG + LangGraph
│   ├── alembic.ini
│   ├── alembic/
│   │   ├── env.py                   # ALEMBIC_DATABASE_URL 오버라이드 지원 async 환경
│   │   └── versions/
│   └── src/dt_backend/
│       ├── main.py                  # create_app() 팩토리, lifespan, /health
│       ├── core/                    # config, database, security, auth (get_current_user)
│       ├── models/                  # user, concept, doc_chunk, study (8개 테이블)
│       ├── repositories/            # DB 쿼리 및 하이브리드 검색 SQL
│       ├── services/                # llm_client, embedding_client, concept_extractor, rag_retriever, ingest_service
│       ├── graph/                   # state, nodes, workflow (LangGraph + PostgresSaver)
│       ├── api/v1/                  # ingest, queue, sessions, mastery 라우터
│       └── seeds/                   # 시드 적재 CLI
├── cli/                             # dt-cli: 로컬 CLI (dt, dt-commit, dt-code)
│   └── src/dt_cli/
│       ├── main.py
│       ├── git_collector.py
│       ├── api_client.py
│       └── study_runner.py
├── seeds/                           # concepts.yaml, pkb_initial_mastery.yaml, docs_corpus/
└── tests/
    ├── shared/
    ├── backend/unit/
    ├── backend/integration/
    └── cli/
```

---

## 4. 데이터베이스 스키마 및 인덱스 설계

PostgreSQL 16 + `pgvector` 기준 8개 핵심 테이블을 정의한다. [database.py](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/backend/src/dt_backend/core/database.py)의 `NAMING_CONVENTION`으로 제약조건 이름을 고정하고, [20261201_0001_initial_schema.py](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/backend/alembic/versions/20261201_0001_initial_schema.py)에 초기 마이그레이션을 구현했다.

| 테이블 | 주요 컬럼 | 핵심 제약 · 인덱스 | 설계 목적 |
|---|---|---|---|
| `users` | `id (UUID)`, `email`, `password_hash`, `auth_provider`, `external_sub`, `is_demo`, `expires_at` | `UNIQUE(email)`, 부분 유니크 `(auth_provider, external_sub) WHERE external_sub IS NOT NULL` | 본인 계정·임시 데모 격리 + 향후 포트폴리오 SSO 전환 대비 |
| `api_tokens` | `id`, `user_id (FK)`, `name`, `token_prefix`, `token_hash`, `last_used_at`, `revoked_at` | `UNIQUE(token_hash)`, `INDEX(user_id)` | 로컬 `dt` CLI Bearer 토큰 인증(평문 미저장) |
| `concepts` | `id`, `slug`, `domain`, `name`, `summary`, `prerequisites (JSONB)`, `is_seed`, `embedding Vector(1024)` | `UNIQUE(slug)`, `INDEX(domain)`, **HNSW**(`embedding`, `vector_cosine_ops`) | 표준 개념 사전 + 임베딩 기반 신규 개념 정규화 + 2차 심화 선행 개념 참조 |
| `user_concept_mastery` | `id`, `user_id`, `concept_id`, `status`, `pass_streak`, `last_verified_at`, `next_review_at`, `regression_flagged`, `last_note`, `updated_at` | `UNIQUE(user_id, concept_id)`, `CHECK(status)`, **복합 인덱스 `(user_id, status, updated_at DESC)`** | 대시보드 영역별 집계·취약 개념 조회·노이즈 필터 대조 |
| `doc_chunks` | `id`, `source_name`, `domain`, `section_title`, `source_url`, `chunk_index`, `content`, `search_tsv (TSVECTOR STORED)`, `embedding Vector(1024)` | **GIN**(`search_tsv`), **HNSW**(`embedding`, `vector_cosine_ops`), `(domain, source_name)` | 하이브리드 RAG 근거 청크 저장 및 키워드/벡터 검색 |
| `ingested_items` | `id`, `user_id`, `source_type`, `repo_name`, `commit_sha`, `commit_message`, `user_note`, `sanitized_diff`, `file_contexts`, `masking_report`, `extracted_concepts`, `queue_status`, `priority_score`, `skip_reason`, `analysis_cache_key` | **부분 유니크 `(user_id, repo_name, commit_sha) WHERE commit_sha IS NOT NULL`**, **복합 인덱스 `(user_id, queue_status, priority_score DESC, created_at DESC)`**, `INDEX(analysis_cache_key)` | 커밋 해시 멱등성 + `dt code` 다중 허용 + 대기열 우선순위 정렬 + 중복 분석 캐싱 |
| `study_sessions` | `id`, `user_id`, `ingested_item_id`, `langgraph_thread_id`, `target_concept_ids`, `current_concept_index`, `status`, `started_at`, `completed_at` | `UNIQUE(langgraph_thread_id)`, `INDEX(user_id, status)` | LangGraph 체크포인트 스레드와 DB 학습 세션 매핑 |
| `study_turns` | `id`, `session_id`, `concept_id`, `turn_index`, `turn_type`, `drilldown_level`, `content`, `rubric_result`, `citations`, `token_usage` | `INDEX(session_id, turn_index)` | 턴별 질문·답변·루브릭 채점·근거 Citation·토큰 계측 이력 영속화 |

---

## 5. 핵심 파이프라인 설계

### 5.1 인증 경계 (`get_current_user`)
- 라우터는 인증 구현을 직접 알지 않고 `Depends(get_current_user)`만 주입받는다([auth.py](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/backend/src/dt_backend/core/auth.py)).
- 단계별 확장:
  - **Phase 1**: `Authorization: Bearer dt_live_...` → SHA-256 해시로 `api_tokens` 조회.
  - **Phase 2**: 웹 로그인 쿠키/JWT 및 비로그인 데모 세션 토큰 분기 추가.
  - **향후 통합 계정(SSO)**: 외부 인증 서버 JWKS 공개키로 JWT 검증 후 `(auth_provider='portfolio_sso', external_sub=claims['sub'])`로 `users` 조회/생성.

### 5.2 이중 마스킹 및 diff 파싱 (`dt_shared`)
- `sanitizer.py`는 **제외 파일 블록 제거 → 파일/줄 수 상한(10파일/300줄, 핵심 소스 확장자 우선) → 6종+ 민감정보 정규식 마스킹** 순서로 동작한다.
- `dt` CLI가 전송 전 로컬에서 1차 실행하고, FastAPI 수집 서비스가 저장·LLM 호출 전 동일 함수로 2차 강제 실행한다.
- `diff_parser.py`는 `unidiff.PatchSet`으로 변경 파일·Hunk 줄 번호를 추출하고, `.py` 파일은 표준 라이브러리 `ast`로 변경 줄을 포함하는 함수/클래스 전체 본문을 수집한다.

### 5.3 하이브리드 RAG 검색 (`FTS/BM25 + pgvector` RRF)
1. **청킹·인덱싱**: `seeds/docs_corpus/` 5개 도메인 마크다운을 섹션(`##`, `###`) 경계 기준 400~700토큰(오버랩 80토큰)으로 분할 → 로컬 `BAAI/bge-m3`(1024차원) 임베딩 후 `doc_chunks` 적재.
2. **이중 검색**:
   - **경로 A (벡터)**: `pgvector` 코사인 거리(`embedding <=> :q_vec`) 상위 15건 (`rank_vec`).
   - **경로 B (키워드 FTS + BM25)**: PostgreSQL `search_tsv @@ plainto_tsquery('simple', :q)` 결과와 Python `rank_bm25`(`BM25Okapi`) 점수로 상위 15건 (`rank_kw`).
3. **RRF 병합**:
   $$\text{score}(d) = \frac{1}{60 + \text{rank}_{\text{vec}}(d)} + \frac{1}{60 + \text{rank}_{\text{kw}}(d)}$$
4. 상위 3~5개 청크만 프롬프트에 주입하고, 응답의 `cited_chunk_ids`가 실제 검색된 청크 ID 집합에 속하는지 Pydantic 검증기로 확인한다.

### 5.4 LangGraph 적응형 학습 상태 그래프

```mermaid
stateDiagram-v2
    [*] --> load_concept_and_rag
    load_concept_and_rag --> brief_explain : status in (unknown, fail)
    load_concept_and_rag --> generate_question : status in (partial, pass)

    brief_explain --> generate_question

    generate_question --> wait_user_input : interrupt()
    wait_user_input --> deep_explain_code : reveal_requested & drilldown_level == 0
    wait_user_input --> deep_explain_fundamental : reveal_requested & drilldown_level == 1
    wait_user_input --> grade_answer : 사용자 답변 제출

    grade_answer --> finalize_concept : grade == pass(○)
    grade_answer --> deep_explain_code : grade in (fail, partial) & drilldown_level == 0
    grade_answer --> deep_explain_fundamental : grade in (fail, partial) & drilldown_level == 1
    grade_answer --> finalize_concept : drilldown_level >= 2 (재시도 상한)

    deep_explain_code --> generate_followup_question : drilldown_level = 1
    deep_explain_fundamental --> generate_followup_question : drilldown_level = 2
    generate_followup_question --> wait_user_input : interrupt()

    finalize_concept --> load_concept_and_rag : 다음 개념 존재
    finalize_concept --> [*] : 세션 완료
```

- **체크포인터**: `langgraph-checkpoint-postgres`(`AsyncPostgresSaver`)를 사용해 `interrupt()` 지점의 `StudyState`를 PostgreSQL에 영속화한다.
- **Pydantic 루브릭 (`RubricGrade`)**: `grade` (`pass`/`partial`/`fail`), `matched_points`, `missing_points`, `misconceptions`, `feedback_summary`, `cited_chunk_ids`.

### 5.5 LLM · 임베딩 추상 계층
- **`LLMClient`**: `httpx.AsyncClient` 기반 OpenAI 호환 `/chat/completions` 호출.
  - 경량 티어(`AI_LIGHT_MODEL=gpt-5.4-mini`): 개념 추출, 개념 정규화 보조, 단순 요약.
  - 상위 티어(`AI_STRONG_MODEL=gpt-5.5`): 루브릭 채점, 1차 코드 맥락 상세 해설, 2차 선행 기본기 원리 분해.
  - 안전장치: `gpt-5-mini` 파라미터 오류 회피, `finish_reason == "length"` 절단 감지, `usage` 토큰 기록, 지수 백오프 재시도(최대 2회).
- **`EmbeddingClient`**: `embed_texts(texts: list[str]) -> list[list[float]]`, 기본 구현은 로컬 Ollama `/api/embed` (`model=bge-m3`, 1024차원).

---

## 6. Phase 1 REST API 및 `dt` CLI 명세

### REST API
| 메서드 | 경로 | 인증 | 역할 |
|---|---|---|---|
| `GET` | `/health` | 없음 | DB `SELECT 1` 및 `pgvector` 확장 상태 확인 |
| `GET` | `/api/v1/me` | Bearer | 현재 인증 사용자 및 `auth_provider`/`external_sub` 반환 |
| `POST` | `/api/v1/ingest/commit` | Bearer | 커밋 diff + 함수 본문 + `--msg` 수집·마스킹·개념 추출·대기열 등록 |
| `POST` | `/api/v1/ingest/code` | Bearer | 파일/줄 범위 코드 또는 워킹 트리 diff 수집·등록 |
| `GET` | `/api/v1/queue` | Bearer | 우선순위 순 학습 대기열 및 자동 스킵 집계 조회 |
| `POST` | `/api/v1/sessions` | Bearer | `ingested_item_id`로 LangGraph 학습 세션 시작(또는 진행 중 세션 재개) |
| `GET` | `/api/v1/sessions/{session_id}` | Bearer | 세션 상태·현재 질문·턴 이력 조회 |
| `POST` | `/api/v1/sessions/{session_id}/answer` | Bearer | 답변 제출 → 채점·Citation·다음 단계(심화/다음 개념/종료) 반환 |
| `POST` | `/api/v1/sessions/{session_id}/reveal` | Bearer | `[모름 / 해설 먼저 보기]` → 심화 해설 + 보완 질문 반환 |
| `GET` | `/api/v1/mastery` | Bearer | 도메인·개념별 `○/△/×/unknown` 현황 및 오답 이력 조회 |

### `dt` CLI 명령어
- `dt commit [SHA | --staged] --msg "..." [--now]` (별칭: `dt-commit`) — 기본은 등록 ID·추출 개념·마스킹 요약 출력 후 즉시 종료, `--now` 시 바로 학습 시작.
- `dt code [파일경로[:시작-끝줄]] --msg "..." [--now]` (별칭: `dt-code`) — 지정 코드 또는 워킹 트리 diff 등록.
- `dt list` — 대기열 표 출력.
- `dt study [항목ID]` — 최우선 항목 또는 지정 항목의 터미널 학습 실행(`/reveal` 지원).
- `dt status` — 영역·개념별 이해도 요약 출력.

---

## 7. 구현 로드맵 (수직 3단계)

- **Phase 1 (M1.1~M1.6)**:
  - **M1.1** *(구현 완료, DB 통합 테스트 대기)*: 워크스페이스 부트스트랩, Docker Compose, 8개 ORM 모델, Alembic 초기 마이그레이션, `/health`, `/api/v1/me`.
  - **M1.2**: `dt_shared` 마스킹 · 소스 파일 우선 선별 · `unidiff`/`ast` diff 파싱 + 단위 테스트.
  - **M1.3**: 로컬 `bge-m3` `EmbeddingClient`, 5개 도메인 공식 문서/개념/PKB 초기 시드, `FTS/BM25 + pgvector` RRF 검색 + 통합 테스트.
  - **M1.4**: `LLMClient`, `POST /api/v1/ingest/commit`·`code`, 개념 추출/정규화, `GET /api/v1/queue` + 통합 테스트.
  - **M1.5**: LangGraph 2단계 심화 그래프, `PostgresSaver`, Pydantic 루브릭 채점, `/api/v1/sessions/*`, `/api/v1/mastery` + 상태 전이 통합 테스트.
  - **M1.6**: `dt` CLI 완성, 로컬 사전 마스킹 검증 및 실제 커밋 라이브 E2E 스모크 테스트.
- **Phase 2**: GitHub Webhook(HMAC·Redis/Celery·2단계 노이즈 필터), Next.js 웹 대시보드 3블록, SSE 학습 UI, 비로그인 데모 격리·Rate Limit.
- **Phase 3**: 골든 샘플셋 `pytest` 정량 평가 리포트, `structlog`·토큰/지연 관측성, 클라우드 배포 및 웹 포트폴리오 연동.
