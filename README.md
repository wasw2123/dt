# 03-deep_teaching — AI 코드 학습기

작성한 코드(`git diff` · 커밋 · 코드 파일)에서 이미 숙지한 개념의 노이즈를 제거하고, **미학습·취약 개념과 백엔드·AI 기본기만 2단계 심화 학습 루프로 검증·보완**하는 AI 코드 학습기입니다.

---

## 목차
1. [핵심 아키텍처 및 주요 기능](#핵심-아키텍처-및-주요-기능)
2. [빠른 시작 (설치 및 초기 설정)](#빠른-시작-설치-및-초기-설정)
3. [웹 UI 사용법](#웹-ui-사용법)
4. [로컬 `dt` CLI 사용법](#로컬-dt-cli-사용법)
5. [2단계 심화 학습과 이해도 상태 전이](#2단계-심화-학습과-이해도-상태-전이)
6. [GitHub Webhook 자동 수집 설정 (선택)](#github-webhook-자동-수집-설정-선택)
7. [보안 및 민감정보 보호 동작](#보안-및-민감정보-보호-동작)
8. [관측성 API 및 문제 해결](#관측성-api-및-문제-해결)
9. [정량 평가 결과 및 품질 게이트](#정량-평가-결과-및-품질-게이트)
10. [설계·운영 문서](#설계운영-문서)

---

## 핵심 아키텍처 및 주요 기능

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

- **3종 수집 경로 & 이중 마스킹 (`dt-shared`)**: 로컬 `dt` CLI(`dt commit`, `dt code`), GitHub Webhook(`X-Hub-Signature-256` 상수 시간 검증 + Celery 워커), 웹 직접 입력(샘플 diff · 공개 GitHub 커밋 URL · 코드 붙여넣기). `.env`/키/락파일 제외, 시크릿 정규식 이중 마스킹, 티어·파일별 균등 줄 수 배분(기본 1,000줄, 서버 최대 2,000줄).
- **2단계 노이즈 필터링 & 개념별 스코프 컨텍스트**: Webhook 사소 커밋(5줄 미만/문서 전용) 및 최근 `pass` 개념 전용 커밋 자동 스킵. 다중 파일 커밋 학습 시 각 개념의 `code_evidence`에 매칭된 파일·AST 함수 맥락을 최우선 주입.
- **LangGraph 적응형 2단계 심화 루프**: `unknown`/`fail`은 핵심 요약 후 질문, `partial`/`pass`는 진단 질문 선출제. 오답 또는 `/reveal` 시 **1차 코드 맥락 상세 해설 → 2차 선행 기본기 원리 분해** 후 재검증(최대 2회 상한). `AsyncPostgresSaver` 체크포인터로 CLI↔웹 세션 중단·재개 영속화.
- **근거 검증 하이브리드 RAG**: `PostgreSQL FTS(GIN) + 지문 캐시 BM25Okapi + pgvector(HNSW)` RRF($k=60$) 병합(5개 도메인 공식 문서 41청크). LLM이 `retrieved_docs`에 없는 `chunk_id`를 인용하면 Pydantic 검증기(`verify_rubric_citations`)가 즉시 차단·재요청. 질문 출제 시 숨김 채점 체크리스트(`expected_criteria`)를 동시 생성해 `partial` 누락 채점 정밀도를 보강.
- **비로그인 격리 데모 & 관측성**: 24시간 격리 데모 계정 + Redis Lua 원자적 슬라이딩 윈도우 Rate Limit(`429` + `Retry-After`) + 사전 생성 미리보기 열람. 전 요청 `X-Request-ID` 바인딩, 민감정보 스크러빙 `structlog` JSON 로그, 세션/사용자별 토큰·지연·추정 비용 집계 API(`/api/v1/metrics/*`).

---

## 빠른 시작 (설치 및 초기 설정)

### 사전 요구사항
- Docker & Docker Compose (PostgreSQL 16 + `pgvector`, Redis 7)
- [Ollama](https://ollama.com/) (`bge-m3` 임베딩 모델 실행용)
- Python `3.12`~`3.13` 및 [`uv`](https://docs.astral.sh/uv/)
- Node.js `22`+ (프론트엔드 Next.js 15 실행용)
- OpenAI 호환 LLM 게이트웨이 API 키(`AI_API_KEY`)

### 1단계: 인프라 기동 및 환경 변수 설정
```bash
# 1. PostgreSQL 16 (pgvector, 포트 5433) + Redis 7 (포트 6380) 기동
docker compose up -d --wait

# 2. 로컬 임베딩 모델 다운로드 (Ollama 실행 중이어야 함)
ollama pull bge-m3

# 3. 환경 변수 파일 생성 후 AI_API_KEY 등 설정
cp .env.example .env
```

`.env`에서 최소한 아래 항목을 본인 환경에 맞게 입력합니다.
- `AI_API_BASE_URL`: OpenAI 호환 LLM 엔드포인트 URL
- `AI_API_KEY`: LLM API 키
- `AI_LIGHT_MODEL` / `AI_STRONG_MODEL`: 경량(개념 추출·질문) / 상위(루브릭 채점·심화 해설) 모델명

### 2단계: DB 마이그레이션 · 시드 적재 · Personal API Token 발급
```bash
# Python 워크스페이스 의존성 설치
uv sync

# PostgreSQL 스키마 마이그레이션
uv run --directory backend alembic upgrade head

# 5개 도메인 개념(42개) + 공식 문서 청크 + 초기 이해도 시드 적재 및 API 토큰 발급
uv run python -m dt_backend.seeds.loader --issue-token

# (선택) 소유자 이메일·비밀번호 로그인용 Argon2id 비밀번호 설정
uv run python -m dt_backend.seeds.loader --set-password
```
실행이 완료되면 터미널에 아래와 같이 Personal API Token이 1회 출력됩니다.
```text
[OK] concepts=42, doc_chunks=41, mastery_seeded=...
[TOKEN] DT_API_TOKEN=dt_live_...
```
> 발급된 `dt_live_...` 토큰은 로컬 `dt` CLI 인증과 웹 대시보드 소유자 로그인에 모두 사용합니다.

### 3단계: 서버 및 프론트엔드 실행
각 명령을 별도 터미널에서 실행합니다.
```bash
# 터미널 1 — FastAPI 백엔드 (http://127.0.0.1:8000)
uv run uvicorn dt_backend.main:app --host 127.0.0.1 --port 8000 --reload

# 터미널 2 — Next.js 15 웹 대시보드 (http://localhost:3000)
npm --prefix frontend ci
npm --prefix frontend run dev

# 터미널 3 (선택) — GitHub Webhook 비동기 분석 & 만료 데모 자동 정리 워커
uv run celery -A dt_backend.worker.celery_app worker -B --loglevel=info
```

정상 기동 확인:
```bash
curl http://127.0.0.1:8000/health
# {"status":"ok","database":"ok","redis":"ok","pgvector":true,"embedding_model":"bge-m3"}
```

---

## 웹 UI 사용법

브라우저에서 `http://localhost:3000`에 접속합니다.

### 1. 로그인 (3가지 진입 경로)
- **비로그인 데모 즉시 체험**: 회원가입이나 토큰 없이 `비로그인 데모 시작하기`를 누르면 24시간 후 자동 삭제되는 격리 데모 계정이 생성됩니다. 사전 적재된 취약·재발 샘플 2건, 자동 스킵 집계 1건, 완료된 채점 미리보기 세션 1건을 바로 확인할 수 있습니다. (데모 계정은 시간당 10회 · 일 30회 LLM 호출 한도가 적용되며, 한도 도달 시에도 완료 샘플 미리보기는 계속 열람할 수 있습니다.)
- **소유자 로그인 — API 토큰**: 2단계에서 발급받은 `dt_live_...` 토큰을 입력해 `HttpOnly` 웹 세션 쿠키(서버 측 7일 만료)를 발급받습니다. 웹에서 로그아웃해도 CLI용 `dt_live_...` 토큰은 폐기되지 않습니다. 로그인 후 대시보드 상단 **`API 토큰 관리`** 버튼에서 CLI용 Personal API Token을 추가 발급·조회·즉시 폐기할 수 있습니다.
- **소유자 로그인 — 이메일·비밀번호**: `uv run python -m dt_backend.seeds.loader --set-password`로 Argon2id 비밀번호를 설정한 소유자 계정으로 로그인합니다.

### 2. 대시보드 구성
- **최근 30일 LLM 사용량 요약 바**: 대시보드 상단에서 본인 계정의 최근 30일 LLM 호출 수, 입출력 토큰, 평균 지연 시간, 추정 비용(USD)을 바로 확인합니다.
1. **우선 학습 대기열 (`대기` / `완료` / `스킵` 탭)**
   - 우선순위 점수순으로 항목이 정렬됩니다.
     - `P100`: CLI 메모(`--msg`) 포함 항목
     - `P85`: 수동 수집 항목(메모 없는 `dt commit`/`dt code`/웹 직접 입력)
     - `P80`: 과거 `pass` 개념에서 위험 패턴 재발 감지
     - `P60`: 미학습(`unknown`) 또는 오답(`fail`) 개념
     - `P40`: 부분 이해(`partial`) 개념
     - `P20`: 복습 주기 도래(`pass` + `next_review_at <= 현재 시각`)
   - 각 항목의 `학습 시작` / `학습 재개` / `결과 보기` 버튼으로 학습 세션 화면으로 이동하며, 당장 보지 않을 항목은 **`넘기기`**로 `수동 스킵` 처리하고 스킵 탭에서 **`복원`**으로 대기열에 되돌릴 수 있습니다.
2. **영역 · 개념별 이해도 현황 (`○ / △ / × / ?`)**
   - 5개 도메인(`python-async`, `db-sql`, `http-security`, `cache-queue`, `llm-rag`) 및 상태 필터로 개념을 조회합니다.
   - 개념 카드를 클릭하면 우측 **개념 상세 · 과거 이력 드로어**가 열려 선행 개념, 연속 통과 횟수, 다음 복습일, 연관 커밋, 과거 채점 피드백과 공식 문서 출처를 확인할 수 있습니다.
3. **복습 필요 · 재발 경고**
   - 위험 패턴 재감지(`재발 감지`) 항목과 복습 주기가 도래한(`복습 도래`) 항목을 우선 노출합니다.

### 3. 웹에서 코드·커밋 직접 추가
대시보드 우측 상단 **`+ 코드·커밋 직접 추가`** 버튼에서 3가지 방식으로 등록할 수 있습니다.
- **샘플 diff 선택**: 내장된 3종 실전 샘플(FastAPI CORS/CSRF, `async def` 동기 블로킹, PostgreSQL 복합 인덱스 순서) 중 선택
- **공개 GitHub 커밋 URL**: `https://github.com/<owner>/<repo>/commit/<sha>` 형식의 공개 커밋 URL 입력(서버가 `api.github.com`에서 무인증으로 diff를 조회해 마스킹 후 분석)
- **코드·Diff 붙여넣기**: 파일명(언어 추론용)과 코드 또는 unified diff 직접 입력

### 4. 학습 세션 화면 (`/study/[itemId]`)
- **좌측 패널**: 마스킹된 Diff 및 AST 함수 맥락 뷰어
  - 다중 파일 커밋에서 파일별 아코디언 접기/펼치기, 상단 파일 바로가기 칩, 전체 접기/펼치기를 지원합니다.
  - 현재 학습 중인 개념의 `code_evidence`에 매칭되는 파일을 상단에 고정·강조 표시하며, 줄 수 절단 시 부분 절단 파일 및 상한 정보를 표시합니다.
- **우측 패널**: 실시간 토큰 단위 SSE 스트리밍 적응형 학습 대화 (XSS-safe React Markdown 및 코드 블록 복사 지원)
  - 답변 입력 후 **`답변 제출`** 버튼 또는 `Cmd/Ctrl + Enter`로 채점 요청
  - 채점·이해도 변경 없이 궁금한 점만 물어보려면 **`질문하기 (/ask)`** 버튼 클릭(또는 `/ask ...` 입력)
  - 바로 해설이 필요하면 **`모름 / 해설 먼저 보기 (/reveal)`** 클릭
  - 통과(`pass`) 카드 또는 완료 화면에서 **`실무 트레이드오프 더 보기`** 버튼으로 한 단계 깊은 운영 한계·트레이드오프(`tradeoff_extra`)를 온디맨드 조회
  - 진행 중인 세션을 포기하고 대기열로 되돌리려면 상단 **`세션 중단`** 버튼(2단계 확인)을 클릭합니다.
  - 일시적 오류가 발생해도 작성 중이던 답변 텍스트는 지워지지 않고 유지됩니다.
  - 채점 피드백 카드에서 `정확히 설명한 요소`, `누락된 요소`, `오개념`, 검증된 `공식 문서 근거 (Citation)` 링크를 확인할 수 있으며, 완료된 세션 하단에서는 단계별·모델별 토큰/지연/추정 비용 요약을 함께 조회합니다.

---

## 로컬 `dt` CLI 사용법

### 1. CLI 설치 및 인증 설정
```bash
# 프로젝트 루트에서 전역 editable 설치
uv tool install --force --editable ./cli

# 설치 확인
dt version
```

대화형 설정 명령(`dt init`)으로 `~/.config/dt/config.toml`을 `0600` 권한으로 자동 생성하고 `/api/v1/me` 연결 및 토큰 유효성까지 즉시 검증할 수 있습니다.
```bash
# 대화형 초기 설정 및 토큰 검증
dt init

# 또는 비대화형 플래그 지정
dt init --api-url http://localhost:8000 --token dt_live_여기에_발급받은_토큰
```
- **설정 우선순위**: CLI 옵션(`--api-url`, `--token`, `--config-path`) > 환경 변수(`DT_API_URL`, `DT_API_TOKEN`, `DT_CONFIG_PATH`, `DT_TIMEOUT_SECONDS`) > `~/.config/dt/config.toml` > 기본값(`http://localhost:8000`, `60초`).

### 2. 명령어 레퍼런스

#### 커밋 · 스테이징 diff 수집 (`dt commit` / 별칭 `dt-commit`)
```bash
# 최신 커밋(HEAD) 수집 + 학습 초점 메모(우선순위 100)
dt commit --msg "이 트랜잭션 락 경합 조건이 안전한지 확인"

# 특정 커밋 SHA 수집
dt commit 6aac832

# 커밋 전 스테이징 영역(git diff --cached) 수집
dt commit --staged --msg "PR 올리기 전 비동기 흐름 점검"

# 대용량 커밋에서 줄 수 상한 조정 (50~2000줄, 기본 1000줄)
dt commit 6aac832 --max-lines 2000

# 특정 파일/디렉터리만 분리 수집 (--path / -p 복수 지정 가능, 최대 20개)
dt commit 6aac832 -p backend/src/dt_backend/services/rate_limiter.py -p backend/src/dt_backend/core/auth.py

# 등록 직후 터미널에서 바로 학습 세션 시작
dt commit HEAD --now
```
> **대용량 커밋이 절단될 때**: 기본 1,000줄 상한 초과 시 핵심 소스(Tier 1) 우선 및 파일별 균등 배분(water-filling)으로 절단되며, 절단된 파일 목록과 안내 힌트가 출력됩니다. `--max-lines 2000`으로 상한을 늘리거나 `--path`로 관심 파일을 지정하면 경로별 독립 항목으로 중복 충돌 없이 수집됩니다.

#### 파일 · 줄 범위 · 워킹 트리 diff 수집 (`dt code` / 별칭 `dt-code`)
```bash
# 현재 Git 워킹 트리 변경분(git diff HEAD) 수집
dt code --msg "리팩터링 중인 쿼리 확인"

# 특정 파일 전체 수집 (Git 저장소 외부 경로에서도 동작, 최대 5MB)
dt code backend/src/dt_backend/services/rag_retriever.py

# 특정 파일의 지정 줄 범위만 수집 후 즉시 학습 시작
dt code backend/src/dt_backend/services/rag_retriever.py:59-115 --msg "RRF 병합 수식 검증" --now
```

#### 대기열 조회 · 스킵/복원 · 터미널 학습 · 이해도 · 관측성
```bash
# 우선순위 순 대기열 조회 (기본: pending, 옵션: pending|in_progress|completed|skipped|all)
dt list
dt list --status all --limit 30

# 대기열 항목 수동 스킵 및 대기열 복원 (UUID 또는 앞 4~8자리 접두사)
dt skip 8a8529de
dt skip 8a8529de --restore

# 터미널 학습 시작 또는 직전 체크포인트에서 재개
dt study                # 진행 중(in_progress) 또는 최우선 대기(pending) 항목 자동 선택
dt study 8a8529de       # dt list에 표시된 항목 UUID 또는 앞 4~8자리 접두사 지정

# 도메인·상태별 이해도 현황(○/△/×/?) 및 재발·복습 알림 조회
dt status
dt status --domain db-sql --status fail

# 최근 LLM 사용량·토큰·추정 비용 또는 특정 세션 단계별 메트릭 조회
dt metrics --days 30
dt metrics --session <SESSION_UUID>
```

#### 터미널 학습 세션 내 입력 명령
- **일반 텍스트 입력**: 한 줄 답변 제출 (로컬에서 민감정보 1차 마스킹 후 서버 전송 및 루브릭 채점)
- `/diff`: 현재 학습 중인 항목의 마스킹된 Diff/코드를 터미널에서 다시 확인
- `/ask <질문>`: **자유 후속 질문** (채점·이해도·심화 단계를 변경하지 않고 공식 문서·코드 맥락 기반 답변만 조회)
- `/tradeoff`: 현재(또는 직전 통과) 개념의 **실무 트레이드오프 보충 설명**(`tradeoff_extra`) 온디맨드 요청
- `/multi` (또는 `"""`로 시작): **여러 줄 답변 입력 모드** 진입 (`"""`, `/end`, 또는 빈 줄 2회로 제출)
- `/reveal` (또는 `reveal`, `모름`): 채점 없이 다음 심화 해설 요청
- `/abandon`: 진행 중인 학습 세션을 포기하고 해당 항목을 대기열(`pending`)로 복원
- `/quit` (또는 `/exit`, `quit`, `exit`, `Ctrl+C`): 현재 진행 상태를 PostgreSQL LangGraph 체크포인트에 보존한 채 안전 종료. 나중에 `dt study <항목ID>` 또는 웹 `/study/<항목ID>`에서 정확히 직전 질문부터 이어서 진행할 수 있습니다.

---

## 2단계 심화 학습과 이해도 상태 전이

### 적응형 진입 및 심화 루프
1. **진입 분기**:
   - 미학습(`unknown`) · 오답(`fail`) 개념: **핵심 원리 요약(`brief_explain`) → 확인 질문(`question`)**
   - 부분 이해(`partial`) · 통과(`pass`) 개념: **요약 생략 → 진단 질문(`question`) 바로 출제**
2. **2단계 심화 드릴다운 (오답 또는 `/reveal` 시)**:
   - **1차 심화 (`deep_explain_code`)**: 현재 커밋/코드 줄의 실제 실행 순서·버그·트레이드오프 해설 후 보완 질문 출제
   - **2차 심화 (`deep_explain_fundamental`)**: 선행 기본기 개념(예: OS 프로세스 메모리 격리, B-tree 정렬 구조, HTTP Preflight 등)부터 단계별 분해 해설 후 기초 확인 질문 출제
   - **종료 상한**: 2차 심화 후에도 미통과 시 무한 루프를 방지하고 개념을 종료하며 취약 메모를 기록합니다.

### 이해도 상태별 간격 반복 복습 주기
| 최종 판정 | DB 상태 | `pass_streak` | 다음 복습 주기 | 비고 |
|---|---|---:|---:|---|
| `pass` (1회차) | `pass` | `1` | **+14일** | `regression_flagged` 해제 |
| `pass` (2회 연속) | `pass` | `2` | **+30일** | — |
| `pass` (3회 이상 연속) | `pass` | `3+` | **+60일** | — |
| `partial` | `partial` | `0` | **+3일** | 누락 포인트 메모 저장 |
| `fail` | `fail` | `0` | **+1일** | 오개념·누락 포인트 메모 저장 |
| `pass` 상태에서 위험 패턴 재발 | `partial` 강등 | `0` | **즉시(0일)** | `regression_flagged=true`, 대기열 `P80` 상향 |

---

## GitHub Webhook 자동 수집 설정 (선택)

1. `.env`에 Webhook 설정을 추가하고 백엔드 및 Celery 워커를 실행합니다.
   ```env
   GITHUB_WEBHOOK_SECRET=<openssl rand -hex 32 로 생성한 시크릿>
   GITHUB_API_TOKEN=<비공개 저장소 diff 조회가 필요할 때만 입력, 선택>
   GITHUB_WEBHOOK_OWNER_EMAIL=owner@deep-teaching.local
   ```
2. GitHub 저장소의 **Settings → Webhooks → Add webhook**에서 아래와 같이 등록합니다.
   - **Payload URL**: `https://<배포_도메인>/webhooks/github`
   - **Content type**: `application/json`
   - **Secret**: `.env`의 `GITHUB_WEBHOOK_SECRET`과 동일 값
   - **Events**: `Just the push event`
3. **2단계 노이즈 자동 필터링**:
   - **1단계 (LLM 호출 0회)**: 실질 변경 5줄 미만(`too_few_changed_lines`), 문서·설정 전용(`docs_or_config_only`), 제외 파일 전용(`empty_or_excluded_only`) 커밋은 자동 스킵됩니다.
   - **2단계**: 추출된 모든 개념이 최근 `pass` 상태이고 위험 패턴 재발이 없으면(`all_concepts_mastered`) 자동 스킵됩니다.

---

## 보안 및 민감정보 보호 동작

- **제외 파일 자동 차단**: `.env`, `.env.*`, `*.pem`, `*.key`, `*.p12`, `*.crt`, `id_rsa*`, `uv.lock`, `package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `poetry.lock`, `node_modules/`, `dist/`, `build/`, `.next/`, `.venv/` 경로 및 상위 경로 탐색(`..`)·절대 경로는 전송 및 저장에서 제외됩니다.
- **시크릿 정규식 이중 마스킹**: DB/Redis 접속 URL 비밀번호(`postgresql://user:pw@`, `redis://:pw@`), `sk-*` API 키, `dt_live_*` 토큰, GitHub 토큰(`ghp_*`/`github_pat_*`), AWS Access Key, `Bearer` 토큰, 비밀 변수 할당, 이메일, 휴대전화 번호를 CLI 로컬과 백엔드 서버 양쪽에서 치환합니다.
- **인증·세션 보호**: 쿠키 기반 변경 요청(POST/PUT/PATCH/DELETE)에 Fail-Closed `Origin`/`Referer` CSRF 검증, 로그인/토큰 로그인 IP 기준 Brute-Force Rate Limit(`429` + `Retry-After`) 및 상수 시간 Argon2id 검증, 웹 세션 토큰 7일 서버 측 만료(`api_tokens.expires_at`), LLM 입력 랜덤 Nonce `<untrusted_data_...>` 프롬프트 인젝션 격리를 적용합니다.

---

## 관측성 API 및 문제 해결

### 관측성 엔드포인트
```bash
# 서버·PostgreSQL(pgvector)·Redis 상태 확인
curl -i http://127.0.0.1:8000/health

# 특정 학습 세션의 단계별·모델별 토큰/지연/추정 비용 집계
curl -H "Authorization: Bearer $DT_API_TOKEN" \
  http://127.0.0.1:8000/api/v1/metrics/sessions/<SESSION_UUID>

# 최근 30일간 본인 계정의 총 LLM 사용량·비용 집계 (days=1..365)
curl -H "Authorization: Bearer $DT_API_TOKEN" \
  "http://127.0.0.1:8000/api/v1/metrics/usage?days=30"
```

### 자주 발생하는 오류 및 해결 방법
| 증상 / 오류 | 원인 및 해결 방법 |
|---|---|
| `로컬 Ollama 서버에 연결할 수 없습니다` | `ollama serve` 실행 상태 및 `.env`의 `EMBEDDING_BASE_URL` 확인 |
| `Ollama에서 'bge-m3' 임베딩 모델을 찾을 수 없습니다 (404)` | `ollama pull bge-m3` 실행 |
| `인증에 실패했습니다 (401)` | `DT_API_TOKEN` 또는 `~/.config/dt/config.toml`의 `api_token` 확인. 필요 시 `uv run python -m dt_backend.seeds.loader --issue-token`으로 재발급 |
| `HTTP 429 Too Many Requests` | 데모 계정 LLM 한도(시간당 10회·일 30회) 또는 로그인 시도 한도(15분 15회) 초과. `Retry-After` 초 경과 후 재시도하거나 소유자 계정으로 로그인 |
| `허용되지 않은 출처(Origin/Referer) ... (403)` | 프론트엔드 접속 주소가 백엔드 `.env`의 `CORS_ALLOWED_ORIGINS`(기본 `http://localhost:3000,http://127.0.0.1:3000`)에 포함되어 있는지 확인 |

---

## 정량 평가 결과 및 품질 게이트

상세 케이스별 결과와 혼동 행렬은 [docs/EVAL_REPORT.md](docs/EVAL_REPORT.md)에서 확인할 수 있습니다.

| 평가 영역 | 지표 | 목표치 | 실측치 | 비고 |
|---|---|---:|---:|---|
| **하이브리드 RAG** (전역 41청크, 도메인 필터 미적용) | **Recall@1 / Recall@3 / Recall@5** | — | **80.0% / 96.0% / 96.0%** | 벡터 단독 `72.0% / 88.0% / 92.0%` 대비 `+8.0%p / +8.0%p / +4.0%p` (BM25 캐시 24/25 히트) |
| **하이브리드 RAG** | **MRR** | — | **0.8667** | 벡터 단독 `0.7967` 대비 `+0.0700` (5승 2패 18무) |
| **LLM 루브릭 채점** (`gpt-5.5` + `expected_criteria`, 25건) | **채점 일치율** | ≥ 85.0% | **96.0% (24/25)** | `pass 9/9`, `partial 7/8`, `fail 8/8` (`partial` 5/8 → 7/8 개선) |
| **LLM 루브릭 채점** | **오답→정답 오탐률 (FPR)** | < 5.0% | **0.0% (0/8)** | 오개념 함정 8건 전수 차단 |
| **Citation 검증** | **Citation 근거율** | ≥ 95.0% | **100.0% (30/30)** | 환각 ID 0건, 출처 미검증 케이스 0건, p50 `5,979ms` / p95 `8,029ms` |

### 검증 명령어 (GitHub Actions CI 자동화: [`.github/workflows/ci.yml`](.github/workflows/ci.yml))
```bash
# 정적 보안·품질 린트 (ruff S + B + ANN401 + ASYNC)
uv run ruff check --select S,B,ANN401,ASYNC,UP,F,E,W,I packages backend cli tests

# 단위 · 공유 · CLI · 평가 메트릭 테스트 (103건, DB/네트워크 불필요)
uv run pytest tests/shared tests/backend/unit tests/cli tests/eval/test_eval_metrics.py -v

# 통합 테스트 (14건, PostgreSQL + Redis + Ollama bge-m3)
uv run pytest -m integration -v

# 라이브 정량 평가 25건 (docs/EVAL_REPORT.md 재생성)
uv run pytest tests/eval/test_live_rubric_eval.py -m live_llm -v -s

# 프론트엔드 정적 타입 검사 및 프로덕션 빌드 (TypeScript strict, any 0건)
npm --prefix frontend run typecheck && npm --prefix frontend run build
```

---

## 설계·운영 문서
- [docs/PRD.md](docs/PRD.md) — 요구사항, 2단계 노이즈 필터링, 상태 전이 및 엣지케이스 명세
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — DB 스키마, 하이브리드 RAG, LangGraph 상태 그래프 설계
- [docs/VERIFICATION.md](docs/VERIFICATION.md) — 4계층 검증 체계, Anti-Easy-Pass 규칙, Phase 1~3 통과 게이트
- [docs/EVAL_REPORT.md](docs/EVAL_REPORT.md) — 25건 골든 데이터셋 실측 정량 평가 리포트
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — 단일 출처 HTTPS(Caddy) 클라우드 배포 및 포트폴리오 연동 가이드
