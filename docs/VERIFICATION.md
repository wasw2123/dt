# 검증 전략 및 E2E · 정량 평가 정책 (VERIFICATION) — 03-deep_teaching

이 문서는 결정적 로직(마스킹·DB·상태 전이)과 비결정적 출력(RAG 검색·LLM 루브릭 채점)을 분리해 검증하는 **4계층 검증 체계**, **억지·쉬운 통과 방지 감시 규칙**, 실행 명령어, 마일스톤별 통과 기준을 정의한다.

---

## 0. 테스트 엄격성 감시 원칙 (Anti-Easy-Pass Rules)

모든 단위·통합·E2E 테스트 작성 및 리뷰 시 아래 5가지 반칙을 상시 감시하고 금지한다.

1. **정답 키워드 떠먹이기 금지 (No Spoon-Fed Inputs)**:
   - 검색(RAG)이나 추출 테스트에서 문서 제목 단어를 그대로 복사한 질의만 넣지 않는다. 실제 개발자가 겪는 **증상·현상 중심 간접 질의**(예: 제목 단어 `APScheduler` 없이 `"워커 4개로 띄웠더니 정각 알림이 4번 발송됨"`)와 식별자 정확 일치 질의를 함께 포함하고, 부분 문자열이 아닌 정확한 `(source_name, section_title)` 쌍으로 검증한다.
2. **상태 변경 부작용 및 불변식 직접 확인 (Verify State & Invariants)**:
   - HTTP 200 응답이나 행 개수(`count`)만 확인하고 끝내지 않는다. DB에 실제로 기록된 컬럼 값(예: `last_used_at` 갱신 여부, 학습 검증 완료된 이해도 행이 시드 재실행으로 덮어써지지 않는지)과 제약조건 위반(`CHECK`, `UNIQUE` 시 `IntegrityError` 발생)을 직접 검증한다.
3. **2차 실행·중복 호출 멱등성 검증 필수 (Idempotency Under Re-run)**:
   - 이중 마스킹(`sanitize_diff(sanitize_diff(x))`), 시드 적재, 커밋 중복 수집처럼 2회 이상 통과하는 경로는 반드시 2차 실행 결과가 1차와 동일하고 부작용 카운트가 `0`인지 확인한다.
4. **오류·폴백·경계 조건 포함 (Negative & Fallback Paths)**:
   - 정상 입력(Happy Path)만으로 통과 처리하지 않고 문법이 깨진 코드(`SyntaxError`), 절단된 Hunk, 폐기된 토큰, 상한 경계값에서 의도한 폴백이나 예외가 정확히 동작하는지 검증한다.
5. **문서 약속과 실제 코드 일치 감시**:
   - 본 문서에 명시한 검증 항목(예: `EXPLAIN` 인덱스 경로 확인, 벡터 단독 vs 하이브리드 비교)은 누락 없이 실제 테스트 코드에 존재해야 한다.

---

## 1. 4계층 검증 체계

| 계층 | 위치 | 외부 의존성 | 실행 명령어 | 검증 목적 |
|---|---|---|---|---|
| **계층 1: 단위(Unit)** | `tests/shared/`, `tests/backend/unit/` | 없음 (0) | `uv run pytest tests/shared tests/backend/unit -v` | 마스킹·이중 마스킹 멱등성, diff/AST 파싱 및 SyntaxError 폴백, 보안 해시, RRF 산식, 루브릭 검증기 |
| **계층 2: 통합(Integration)** | `tests/backend/integration/` | Docker 테스트 DB(`deep_teaching_test`), `MockLLMClient` | `uv run pytest -m integration -v` | Alembic 왕복, DB 제약·`EXPLAIN` 인덱스, 하이브리드 RAG 증상 질의 Recall@3 및 벡터 단독 비교, LangGraph 상태 전이 4대 경로 |
| **계층 3: CLI · 라이브 스모크** | `tests/cli/`, `@pytest.mark.live_llm` | 로컬 서버 (+ 수동 시 실제 LLM 게이트웨이) | `uv run pytest tests/cli -v` / `uv run pytest -m live_llm -v` | CLI 로컬 사전 마스킹 0건 누출 증명, 실제 게이트웨이(`gpt-5.4-mini`/`gpt-5.5`) 구조화 파싱·`finish_reason`·Citation E2E |
| **계층 4: 정량 평가(Eval)** | `tests/eval/` (Phase 1 말 초안 → Phase 3 완성) | 골든 JSONL 20~30건 + 실제 LLM/임베딩 | `uv run pytest tests/eval -m live_llm -v` | 루브릭 채점 일치율, 오답→정답 오탐률, Citation 근거율/환각률, 하이브리드 vs 벡터 단독 Recall@5 |

---

## 2. 계층별 상세 검증 항목

### 계층 1 — 순수 로직 단위 테스트
- **보안 · 메타데이터 (M1.1 완료)**: Argon2id 고유 Salt 검증, API 토큰 SHA-256 결정성, 기본 모델 설정(`gpt-5.4-mini`/`gpt-5.5`), 8개 테이블·핵심 인덱스 등록 여부([test_m1_1_foundation.py](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/tests/backend/unit/test_m1_1_foundation.py)).
- **마스킹 · 선별 · 이중 실행 멱등성 (M1.2 완료)**:
  - `.env*`/`.pem`/`.key`/`uv.lock`/`package-lock.json` 블록 완전 제거.
  - DB 접속 URL 비밀번호, `sk-`, `ghp_`, `AKIA`, `Bearer`, 비밀 변수 할당, 이메일, 휴대폰 번호 치환 및 일반 코드 비훼손 확인.
  - CLI 1차 마스킹 결과에 백엔드 2차 `sanitize_diff` 재실행 시 문자열 무변경 및 `masked_secret_count == 0` 검증([test_sanitizer.py](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/tests/shared/test_sanitizer.py)).
- **diff 파싱 · Python AST · 폴백 (M1.2 완료)**:
  - 변경 줄 번호 정확도, 절단된 Hunk 폴백 파싱, 중첩 함수(`outer.inner`)·데코레이터·클래스 추출, `SyntaxError` 코드의 윈도우 폴백, 이웃 줄 시크릿 마스킹([test_diff_parser.py](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/tests/shared/test_diff_parser.py)).
- **RRF & 루브릭 검증기**:
  - RRF($k=60$) 병합 점수 결정성 검증([test_rag_rrf.py](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/tests/backend/unit/test_rag_rrf.py)).
  - `RubricGrade.cited_chunk_ids`에 `retrieved_docs`에 없는 가짜 청크 ID가 들어오면 검증기가 거부하는지 확인(M1.5).

### 계층 2 — DB · 하이브리드 RAG · LangGraph 통합 테스트
- **격리 원칙**: 개발 DB(`deep_teaching`)와 분리된 `deep_teaching_test`만 사용한다([init-db.sql](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/docker/init-db.sql)).
- **DB · 마이그레이션 · 인증 · 인덱스 (M1.1 완료)**:
  - `alembic downgrade base` → `alembic upgrade head` 왕복 성공.
  - `GET /health` 200 (`pgvector: true`), `GET /api/v1/me` 누락/폐기 토큰 401 · 유효 토큰 200 및 `last_used_at` 영속화 확인.
  - `ingested_items` 부분 유니크 제약, `user_concept_mastery` 허용 외 `status` `CHECK` 제약 거부, 대기열 쿼리 `EXPLAIN` 복합 인덱스(`ix_ingested_user_queue_priority`) 탐색 확인([test_m1_1_db_and_health.py](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/tests/backend/integration/test_m1_1_db_and_health.py)).
- **시드 불변식 · 하이브리드 RAG 검색 (M1.3 완료)**:
  - 실제 학습으로 `last_verified_at`이 기록된 이해도 행이 시드 재실행 시 덮어써지지 않고 유지되는 불변식 검증.
  - 제목 단어를 직접 주지 않은 증상 중심 간접 질의 + 기술 식별자 질의셋에 대해 정확한 `(source_name, section_title)` 기준 **Recall@3** 검증 및 `retrieve_vector_only` 결과 비교([test_m1_3_seeds_and_hybrid_rag.py](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/tests/backend/integration/test_m1_3_seeds_and_hybrid_rag.py)).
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
| **M1.1 부트스트랩 · DB · `/health`** | `uv sync`, `ruff`, 단위·통합 테스트(제약조건 · `last_used_at` · `EXPLAIN` 인덱스 포함) 통과 | **완료** |
| **M1.2 `dt_shared` 마스킹 · diff 파싱** | 제외 파일·시크릿 마스킹·이중 마스킹 멱등성·소스 우선 선별·`unidiff`/`ast`·`SyntaxError` 폴백 통과 | **완료** |
| **M1.3 시드 · 하이브리드 RAG** | 로컬 `bge-m3` 임베딩, 시드 불변식(`last_verified_at` 보존), 증상 질의 Recall@3 및 벡터 단독 비교 통과 | **완료** |
| **M1.4 수집 API · 개념 정규화** | `ingest/commit`·`code` 이중 마스킹·멱등성·개념 정규화(`0.60/0.80`)·`○` 스킵 우선순위 통합 테스트 통과 | **완료** |
| **M1.5 LangGraph 학습 루프 · 세션 API** | 상태 전이 4대 경로·`AsyncPostgresSaver` 재기동 복구·IDOR(404)·행 잠금(409)·Pydantic 루브릭 검증 통과 | **완료** |
| **M1.6 `dt` CLI & E2E 검증** | 5개 CLI 명령어·별칭(`dt-commit`/`dt-code`), 로컬 사전 마스킹 0건 누출, 실제 커밋 1건 라이브 E2E 통과 | **완료** |

---

## 4. Phase 2 마일스톤 통과 게이트

| 마일스톤 | 통과 기준 | 현재 상태 |
|---|---|---|
| **M2.1 GitHub Webhook · Celery 비동기 워커** | `X-Hub-Signature-256` 상수 시간 검증·1 MiB 본문 제한·SSRF 방어(`api.github.com` 고정, 리다이렉트 차단)·JSON 전용 Celery 직렬화·2단계 노이즈 필터 및 멱등성·24h 만료 데모 정리 단위/통합 테스트 통과 | **완료** |
| **M2.2 격리 데모 · Rate Limit · SSE · 웹 API** | `POST /api/v1/auth/demo` 격리 데모·`HttpOnly; SameSite=Lax` 쿠키 + CSRF `Origin`/`Origin: null` 차단·Redis Lua 원자적 슬라이딩 윈도우(10/h, 30/d → `429` + `Retry-After`)·429 시 사전 생성 미리보기 열람·SSE `/answer/stream`·`/reveal/stream`·웹 3종 수집 통합 테스트 통과 | **완료** |
| **M2.3 Next.js 15 3블록 대시보드 · 학습 UI** | TypeScript strict(`any` 0건)·`dangerouslySetInnerHTML` 0건·`isSafeHttpUrl` XSS 가드·3블록 대시보드(`AuthGate`, `DashboardView`, `ConceptHistoryDrawer`, `WebIngestModal`)·분할 DiffViewer + SSE 학습 루프·`tsc --noEmit` 및 `next build` 통과 | **완료** |
| **M2.4 라이브 브라우저 E2E 및 회귀 수정** | React 19 StrictMode 세션 시작 경쟁 조건 해결(인플라이트 중복 제거 + 대기형 행 잠금)·추론 모델(`gpt-5.5`) `max_completion_tokens` 천장 상향(`8192`) 및 3배 재시도 확장·실제 브라우저 E2E(AuthGate → 격리 데모 → P100 학습 → `/reveal/stream` → `/answer/stream` → 완료) 4xx/5xx 0건 · 콘솔 오류 0건 통과 | **완료** |

---

## 5. Phase 3 마일스톤 통과 게이트

| 마일스톤 | 통과 기준 | 현재 상태 |
|---|---|---|
| **M3.1 정량 평가 (`tests/eval/`)** | 25건 골든 JSONL(5도메인 균등, 비유도 증상 질의), 전역 23청크 하이브리드 vs 벡터 단독 Recall@5(`100.0%` vs `96.0%`)·MRR(`0.9280` vs `0.8613`), 라이브 `gpt-5.5` 채점 일치율 `88.0%`(≥85%)·오답 오탐률 `0.0%`(<5%)·Citation 근거율 `97.6%`(≥95%) 통과 및 [EVAL_REPORT.md](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/docs/EVAL_REPORT.md) 생성 | **완료** |
| **M3.2 관측성 · `X-Request-ID` · 사용량 계측** | `X-Request-ID` CRLF/인젝션 방어 및 응답 헤더 전파, `structlog` JSON 민감정보 스크러빙(Bearer/비밀번호/`sk-` 유출 0건), LLM `latency_ms` 영속화, 테넌트 격리 세션/사용자별 집계 API(`/api/v1/metrics/*`, IDOR 404) 단위·통합 테스트 통과 | **완료** |
| **M3.3 클라우드 HTTPS 배포 패키징 · 문서** | 멀티 스테이지 비루트 `Dockerfile.backend`/`Dockerfile.frontend`(Next.js `standalone`), 단일 출처 자동 HTTPS `deploy/Caddyfile`(SSE `flush_interval -1`), 내부 전용 DB/Redis `docker-compose.prod.yml` 구문 검증, [DEPLOYMENT.md](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/docs/DEPLOYMENT.md)·[README.md](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/README.md) 완성 | **완료** |

---

## 6. 품질 게이트 공통 명령어

```bash
# 1. Python 정적 린트 (ruff S 보안 규칙 + ANN401 Any 금지 포함)
uv run ruff check packages backend cli tests

# 2. 계층 1 단위 · CLI · 평가 데이터셋 정합성 테스트 (DB/네트워크 불필요)
uv run pytest tests/shared tests/backend/unit tests/cli tests/eval/test_eval_metrics.py -v

# 3. 계층 2 통합 테스트 및 전역 RAG 정량 평가 (Docker PostgreSQL + Redis + Ollama bge-m3 기동 필요)
docker compose up -d --wait
uv run pytest -m integration -v

# 4. 계층 4 라이브 정량 평가 25건 (docs/EVAL_REPORT.md 갱신)
uv run pytest tests/eval/test_live_rubric_eval.py -m live_llm -v -s

# 5. Frontend 정적 타입 검사 및 프로덕션 빌드 (TypeScript strict, any 0건)
npm --prefix frontend run typecheck
npm --prefix frontend run build

# 6. 프로덕션 Compose 설정 구문 검증
docker compose -f docker-compose.prod.yml --env-file .env.prod.example config --quiet
```
