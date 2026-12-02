# 03-deep_teaching — AI 코드 학습기

작성한 코드(`git diff` · 커밋 · 코드 파일)에서 이미 숙지한 개념의 노이즈를 제거하고, **미학습·취약 개념과 백엔드·AI 기본기만 2단계 심화 학습 루프로 검증·보완**하는 AI 코드 학습기입니다.

---

## 핵심 아키텍처

```mermaid
flowchart LR
    CLI["dt CLI (로컬 1차 마스킹)"] -->|REST + Bearer| API["FastAPI + X-Request-ID JSON 로그"]
    GH["GitHub Webhook (HMAC-SHA256)"] -->|POST /webhooks/github| API
    WEB["Next.js 15 대시보드 · SSE 학습 UI"] -->|HTTPS Cookie + CSRF| API

    API --> Q["Redis 7 + Celery Worker/Beat<br/>(2단계 노이즈 필터 · Rate Limit · 만료 정리)"]
    API --> LG["LangGraph 2단계 심화 학습 엔진<br/>(AsyncPostgresSaver · Pydantic 루브릭)"]
    LG --> RAG["하이브리드 RAG<br/>(FTS/BM25 + pgvector RRF k=60)"]
    RAG --> EMB["로컬 임베딩 (Ollama BAAI/bge-m3 1024d)"]
    LG --> LLM["OpenAI 호환 LLM 게이트웨이<br/>(경량 gpt-5.4-mini / 상위 gpt-5.5)"]
    API --> DB[("PostgreSQL 16 + pgvector")]
```

### 주요 기능
- **3종 수집 경로 & 이중 마스킹 (`dt-shared`)**: 로컬 `dt` CLI(`dt commit`, `dt code`, `--path`, `--max-lines`), GitHub Webhook(`X-Hub-Signature-256` 상수 시간 검증 + Celery 비동기 분석), 웹 직접 입력(샘플 diff · 공개 GitHub 커밋 URL · 코드 붙여넣기). `.env`/키/락파일 제외, 6종+ 시크릿 정규식 이중 마스킹, 티어·파일별 균등 줄 수 배분(기본 1,000줄, 서버 최대 2,000줄).
- **2단계 노이즈 필터링 & 개념별 스코프 컨텍스트**: Webhook 사소 커밋(5줄 미만/문서 전용) 및 최근 `pass` 개념 전용 커밋 자동 스킵. 다중 파일 커밋 학습 시 각 개념의 `code_evidence`에 매칭된 파일·AST 함수 맥락을 최우선 주입.
- **LangGraph 적응형 2단계 심화 루프**: `unknown`/`fail`은 핵심 요약 후 질문, `partial`/`pass`는 진단 질문 선출제. 오답/`/reveal` 시 **1차 코드 맥락 상세 해설 → 2차 선행 기본기 원리 분해** 후 재검증(최대 2회 상한). `AsyncPostgresSaver` 체크포인터로 CLI↔웹 세션 중단/재개 영속화.
- **근거 검증 하이브리드 RAG**: `PostgreSQL FTS(GIN) + BM25Okapi + pgvector(HNSW)` RRF($k=60$) 병합. LLM이 `retrieved_docs`에 없는 가짜 `chunk_id`를 인용하면 Pydantic 검증기(`verify_rubric_citations`)가 즉시 차단·재요청.
- **비로그인 격리 데모 & 관측성**: 24시간 격리 데모 계정 + Redis Lua 원자적 슬라이딩 윈도우 Rate Limit(`429` + `Retry-After`) + 사전 생성 미리보기 열람. 전 요청 `X-Request-ID` 바인딩, 민감정보 스크러빙 `structlog` JSON 로그, 세션/사용자별 토큰·지연·추정 비용 집계 API(`/api/v1/metrics/*`).

---

## 정량 평가 결과 (실측, 25건 골든 데이터셋)

상세 케이스별 결과와 혼동 행렬은 [EVAL_REPORT.md](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/docs/EVAL_REPORT.md)에서 확인할 수 있습니다.

| 평가 영역 | 지표 | 목표치 | 실측치 | 비고 |
|---|---|---:|---:|---|
| **하이브리드 RAG** (전역 23청크, 도메인 필터 미적용) | **Recall@1 / Recall@5** | — | **88.0% / 100.0%** | 벡터 단독 `80.0% / 96.0%` 대비 `+8.0%p / +4.0%p` |
| **하이브리드 RAG** | **MRR** | — | **0.9280** | 벡터 단독 `0.8613` 대비 `+0.0667` (4승 1패 20무) |
| **LLM 루브릭 채점** (`gpt-5.5`, 25건) | **채점 일치율** | ≥ 85.0% | **88.0% (22/25)** | 1차 기준선 `76.0%` → 프롬프트 보강 후 `+12.0%p` 개선 |
| **LLM 루브릭 채점** | **오답→정답 오탐률 (FPR)** | < 5.0% | **0.0% (0/8)** | 오개념 함정 8건 전수 차단 |
| **Citation 검증** | **Citation 근거율** | ≥ 95.0% | **97.6% (41/42)** | 환각 ID 1건 검증기 차단, 출처 미검증 케이스 0건 |

---

## 로컬 실행 방법

### 1. 인프라 및 의존성 준비
```bash
# PostgreSQL 16 (pgvector, 5433) + Redis 7 (6380) 기동
docker compose up -d --wait

# 로컬 임베딩 모델 준비 (Ollama)
ollama pull bge-m3

# Python 워크스페이스 동기화 및 마이그레이션
cp .env.example .env  # AI_API_KEY 등 설정
uv sync
cd backend && uv run alembic upgrade head && cd ..

# 공식 문서/개념 시드 적재 + 오너 Personal API Token 1회 발급
uv run python -m dt_backend.seeds.loader --issue-token
```

### 2. 백엔드 · 프론트엔드 · 워커 실행
```bash
# FastAPI 백엔드 (http://127.0.0.1:8000)
uv run uvicorn dt_backend.main:app --host 127.0.0.1 --port 8000 --reload

# Next.js 15 웹 대시보드 (http://localhost:3000)
npm --prefix frontend ci
npm --prefix frontend run dev

# (선택) GitHub Webhook / 24h 만료 데모 정리용 Celery 워커 + Beat
uv run celery -A dt_backend.worker.celery_app worker -B --loglevel=info
```

### 3. 로컬 `dt` CLI 사용
```bash
# 전역 editable 설치
uv tool install --force --editable ./cli

# 커밋 / 경로 지정 / 줄 상한 조정 수집
dt commit HEAD --msg "이 동시성 락 조건 검증"
dt commit 6aac832 --path backend/src/dt_backend/services/rate_limiter.py
dt commit 6aac832 --max-lines 1500
dt code path/to/file.py:10-90 --now

# 대기열 조회 · 터미널 학습 · 이해도 현황
dt list
dt study
dt status
```

---

## 품질 게이트 및 문서

```bash
# 정적 린트 (ruff S 보안 규칙 + ANN401 Any 금지)
uv run ruff check packages backend cli tests

# 단위 · CLI · 평가 데이터셋 정합성 테스트 (DB/네트워크 불필요)
uv run pytest tests/shared tests/backend/unit tests/cli tests/eval/test_eval_metrics.py -v

# 통합 테스트 (PostgreSQL + Redis + Ollama bge-m3)
uv run pytest -m integration -v

# 라이브 정량 평가 25건 (docs/EVAL_REPORT.md 재생성)
uv run pytest tests/eval/test_live_rubric_eval.py -m live_llm -v -s

# 프론트엔드 정적 타입 검사 및 프로덕션 빌드 (TypeScript strict, any 0건)
npm --prefix frontend run typecheck && npm --prefix frontend run build
```

- [PRD.md](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/docs/PRD.md) — 요구사항, 2단계 노이즈 필터링, 상태 전이 및 엣지케이스 명세
- [ARCHITECTURE.md](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/docs/ARCHITECTURE.md) — DB 스키마, 하이브리드 RAG, LangGraph 상태 그래프 설계
- [VERIFICATION.md](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/docs/VERIFICATION.md) — 4계층 검증 체계, Anti-Easy-Pass 규칙, Phase 1~3 통과 게이트
- [EVAL_REPORT.md](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/docs/EVAL_REPORT.md) — 25건 골든 데이터셋 실측 정량 평가 리포트
- [DEPLOYMENT.md](file:///Users/yimiro/Desktop/1-project/03-deep_teaching/docs/DEPLOYMENT.md) — 단일 출처 HTTPS(Caddy) 클라우드 배포 및 포트폴리오 연동 가이드
