# 검증 전략 및 E2E · 정량 평가 정책 (VERIFICATION) — 03-deep_teaching

이 문서는 결정적 로직(마스킹·DB·상태 전이)과 비결정적 출력(RAG 검색·LLM 루브릭 채점)을 분리해 검증하는 **4계층 검증 체계**, 실행 명령어, 마일스톤별 통과 기준을 정의한다.

---

## 1. 4계층 검증 체계

| 계층 | 위치 | 외부 의존성 | 실행 명령어 | 검증 목적 |
|---|---|---|---|---|
| **계층 1: 단위(Unit)** | `tests/shared/`, `tests/backend/unit/` | 없음 (0) | `uv run pytest tests/shared tests/backend/unit -v` | 마스킹·선별, diff/AST 파싱, 보안 해시, RRF 산식, Pydantic 루브릭 검증기 |
| **계층 2: 통합(Integration)** | `tests/backend/integration/` | Docker 테스트 DB(`deep_teaching_test`), `MockLLMClient` | `uv run pytest -m integration -v` | Alembic 왕복 마이그레이션, DB 제약·복합 인덱스, 하이브리드 RAG Recall@3, LangGraph 상태 전이 4대 경로 |
| **계층 3: CLI · 라이브 스모크** | `tests/cli/`, `@pytest.mark.live_llm` | 로컬 서버 (+ 수동 시 실제 LLM 게이트웨이) | `uv run pytest tests/cli -v` / `uv run pytest -m live_llm -v` | CLI 로컬 사전 마스킹 0건 누출 증명, 실제 게이트웨이 구조화 파싱·`finish_reason`·Citation E2E |
| **계층 4: 정량 평가(Eval)** | `tests/eval/` (Phase 1 말 초안 → Phase 3 완성) | 골든 JSONL 20~30건 + 실제 LLM/임베딩 | `uv run pytest tests/eval -m live_llm -v` | 루브릭 채점 일치율, 오답→정답 오탐률, Citation 근거율/환각률, 하이브리드 vs 벡터 단독 Recall@5 |

---

## 2. 계층별 상세 검증 항목

### 계층 1 — 순수 로직 단위 테스트
- **보안 · 메타데이터 (M1.1 완료)**: Argon2id 고유 Salt 검증, API 토큰 SHA-256 결정성, 기본 모델 설정, 8개 테이블·핵심 인덱스 등록 여부([test_m1_1_foundation.py](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/tests/backend/unit/test_m1_1_foundation.py)).
- **마스킹 · 선별 (`dt_shared/sanitizer.py`)**:
  - `.env*`/`.pem`/`.key`/`uv.lock`/`package-lock.json` 블록 완전 제거.
  - DB 접속 URL 비밀번호, `sk-`, `ghp_`, `AKIA`, `Bearer`, 비밀 변수 할당, 이메일, 휴대폰 번호 치환.
  - 15파일/500줄 대형 diff 입력 시 `.py`/`.sql` 소스 파일이 `.md`/`.json`보다 우선 유지되고 `masking_report`에 제외·절단 내역이 정확히 기록되는지 검증.
- **diff 파싱 (`dt_shared/diff_parser.py`)**:
  - Unified Diff 변경 줄 번호 정확도, Python `ast`로 변경 줄이 속한 함수/클래스 전체 본문 추출 검증.
- **RRF & 루브릭 검증기**:
  - RRF($k=60$) 병합 점수 결정성 검증.
  - `RubricGrade.cited_chunk_ids`에 `retrieved_docs`에 없는 가짜 청크 ID가 들어오면 검증기가 거부하는지 확인.

### 계층 2 — DB · 하이브리드 RAG · LangGraph 통합 테스트
- **격리 원칙**: 개발 DB(`deep_teaching`)와 분리된 `deep_teaching_test`만 사용한다([init-db.sql](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/docker/init-db.sql)).
- **DB · 마이그레이션 · 인증 (M1.1 작성 완료)**:
  - `alembic downgrade base` → `alembic upgrade head` 왕복 성공.
  - `GET /health` 200 (`pgvector: true`), `GET /api/v1/me` 누락/폐기 토큰 401 · 유효 토큰 200.
  - `ingested_items` 부분 유니크 제약(동일 SHA 거부, `commit_sha IS NULL` 다중 허용).
  - `doc_chunks.search_tsv` FTS 매칭 및 `embedding.cosine_distance` 랭킹 검증([test_m1_1_db_and_health.py](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/tests/backend/integration/test_m1_1_db_and_health.py)).
  - 주요 대기열/이해도 조회 쿼리 `EXPLAIN`으로 복합 인덱스 사용 확인.
- **하이브리드 RAG 검색 (M1.3)**:
  - 5개 도메인 시드 적재 후 대표 질의셋(예: `"SameSite=None form POST"`, `"복합 인덱스 컬럼 순서"`, `"async def time.sleep"`)에 대해 정답 공식 문서 청크 **Recall@3** 검증 및 벡터 단독 대비 결과 비교.
- **LangGraph 상태 전이 전 경로 (M1.5, `MockLLMClient`로 토큰 소모 0)**:
  1. `unknown` → `brief_explain` → 질문 → `pass(○)` → `user_concept_mastery.status == 'pass'` 갱신.
  2. `partial` → 질문 → `fail(×)` → `deep_explain_code`(1차) → `fail(×)` → `deep_explain_fundamental`(2차) → `fail(×)` → 재시도 상한(2회) 도달 시 무한 루프 없이 종료 및 `fail`·`last_note` 저장.
  3. `/reveal` 요청 시 `deep_explain_code` 진입 및 보완 질문 전환.
  4. `interrupt()` 중단 후 동일 `session_id` 재개 시 직전 턴 상태 복원.

### 계층 3 — `dt` CLI & 라이브 스모크 테스트
- **로컬 사전 마스킹 증명**: 가짜 시크릿이 포함된 임시 git 저장소에서 `dt commit` 실행 시, 백엔드 목 서버가 수신한 HTTP 요청 본문에 원문 시크릿이 **0건**인지 검증한다.
- **라이브 게이트웨이 스모크 (`@pytest.mark.live_llm`, CI 기본 제외)**: 실제 커밋 1건으로 `dt commit --msg "..." --now`를 실행해 게이트웨이(`gpt-5.4-mini`/`gpt-5.5`)의 구조화 루브릭 파싱, `finish_reason` 처리, Citation 출력을 끝단 검증한다.

### 계층 4 — 정량 평가(Eval) 지표 및 목표치
- **골든 샘플셋**: `pass(○)` · `partial(△)` · `fail(×, 오개념 포함)`이 라벨링된 `(diff, 개념, 사용자 답변, 기대 등급, 기대 근거 청크)` JSONL 20~30건.
- **목표 지표**:
  - **루브릭 채점 일치율**: `기대 등급 == 모델 채점 등급` 비율 **≥ 85%**
  - **오답 오탐률(False Positive Rate)**: 실제 `fail(×)` 답변을 `pass(○)`로 통과시킨 비율 **< 5%**
  - **Citation 근거율**: 반환된 `cited_chunk_ids`가 실제 검색된 `doc_chunks`에 존재하고 원문과 일치하는 비율 **≥ 95%**
  - **검색 Recall@5**: 하이브리드(`FTS/BM25 + pgvector`) vs 벡터 단독 비교 리포트 산출

---

## 3. Phase 1 마일스톤 통과 게이트

| 마일스톤 | 통과 기준 | 현재 상태 |
|---|---|---|
| **M1.1 부트스트랩 · DB · `/health`** | `uv sync`, `ruff`, 단위 테스트 4/4 + Docker PostgreSQL 통합 테스트 통과 | 단위·린트 통과 / DB 통합 테스트 Docker 기동 대기 |
| **M1.2 `dt_shared` 마스킹 · diff 파싱** | 제외 파일·시크릿 6종+ 마스킹·핵심 소스 우선 선별·`unidiff`/`ast` 단위 테스트 전체 통과 | 예정 |
| **M1.3 시드 · 하이브리드 RAG** | 로컬 `bge-m3` 임베딩, 5개 도메인·PKB 초기 시드 적재, 대표 질의 Recall@3 통과 | 예정 |
| **M1.4 수집 API · 개념 정규화** | `ingest/commit`·`code` 이중 마스킹·멱등성·개념 정규화·`○` 스킵 우선순위 통합 테스트 통과 | 예정 |
| **M1.5 LangGraph 학습 루프 · 세션 API** | 상태 전이 4대 경로 + Pydantic 루브릭 검증 통합 테스트 통과 | 예정 |
| **M1.6 `dt` CLI & E2E 검증** | 5개 CLI 명령어, 로컬 사전 마스킹 0건 누출, 실제 커밋 1건 라이브 E2E 통과 | 예정 |

---

## 4. 품질 게이트 공통 명령어

```bash
# 1. 정적 린트
uv run ruff check packages backend cli tests

# 2. 계층 1 단위 테스트 (DB/네트워크 불필요)
uv run pytest tests/shared tests/backend/unit -v

# 3. 계층 2 통합 테스트 (Docker PostgreSQL 기동 필요)
docker compose up -d --wait
uv run pytest -m integration -v
```
