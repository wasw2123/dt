# PRD (Product Requirements Document) — 03-deep_teaching

## 1. 비전

본인이 작성한 코드(`git diff`·커밋·코드 파일)에서 이미 숙지한 개념의 노이즈를 제거하고, 미학습·취약 개념과 백엔드·AI 기본기만 단계별로 검증·심화 학습하는 **AI 코드 학습기**.

- **해결 문제**:
  1. AI 코딩 도구나 빠른 개발 과정에서 작성한 코드의 내부 원리·예외·트레이드오프를 검증하지 않고 넘어가면 기본기 빈틈이 남는다.
  2. 단순 설명을 읽고 넘어가는 학습은 기억 정착률이 낮고, 모든 커밋을 무차별 학습 대상으로 삼으면 이미 아는 내용 때문에 노이즈가 커져 지속 사용이 깨진다.
- **대상 사용자**:
  1. **주 사용자(본인)**: 로컬 개발(`dt` CLI)과 `git push`(GitHub Webhook) 흐름 속에서 약점 개념만 집중 검증·심화 학습하고 대시보드로 현재 상태를 추적한다.
  2. **체험 사용자(취업 포트폴리오 방문자·면접관)**: 별도 설치·회원가입 없이 웹 데모 모드에서 샘플/공개 커밋으로 적응형 학습 루프, 하이브리드 RAG 근거(Citation), 대시보드를 즉시 검증한다.
- **성공 상태**:
  1. 코딩 중 `dt commit --msg`로 5초 이내 등록하거나 평소처럼 `git push`하면, 이미 숙지한 개념(`pass`)은 자동 제외되고 취약·미학습·위험 패턴 항목만 우선순위 대기열에 쌓인다.
  2. 오답 시 단순 정답 공개가 아니라 **코드 맥락 해설 → 선행 기본기 원리 분해 → 재검증**으로 이어져 실제 이해도가 DB에 영속 갱신된다.
  3. 정량 평가 데이터셋에서 루브릭 채점 일치율과 Citation 근거율, 하이브리드 검색 개선 수치가 재현 가능한 숫자로 증명된다.

---

## 2. 스코프

### P0 — Must Have (Phase 1: 핵심 학습 엔진 + `dt` CLI)

| 기능 | 설명 | 완료 기준 |
|---|---|---|
| DB 스키마 · 마이그레이션 | PostgreSQL 16 + `pgvector(1024)` 8개 핵심 테이블 및 복합/부분유니크/GIN/HNSW 인덱스 | Alembic `downgrade base` → `upgrade head` 왕복 통과, `/health` 200 응답 |
| 인증 경계 (SSO 대비) | `users(auth_provider, external_sub)` + `api_tokens`(SHA-256) + FastAPI `get_current_user` | 유효 토큰 200, 누락·폐기 토큰 401 반환 |
| 이중 민감정보 마스킹 · 선별 | `dt-shared` 공용 모듈로 CLI 로컬 사전 마스킹 + 백엔드 강제 마스킹, 제외 파일 제거, 핵심 소스 우선 선별(10파일/300줄) | 시크릿 6종+ 치환·제외 파일 0건 누출 단위 테스트 및 CLI 전송 본문 검증 통과 |
| Diff 파싱 · 함수 맥락 추출 | `unidiff` 기반 변경 줄 파싱 + Python `ast` 기반 변경 줄이 속한 함수/클래스 전체 본문 추출 | 변경 Hunk 및 소속 함수 본문 추출 단위 테스트 통과 |
| 초기 시드 적재 | 5개 도메인 공식 문서 청크 + 표준 개념 사전(40~60개) + 기존 PKB 진단 결과 초기 이해도 임포트 | 시드 CLI 실행 시 중복 없이 idempotent 적재, `doc_chunks` 벡터·TSV 생성 확인 |
| 하이브리드 RAG 검색 | `FTS/BM25 + pgvector` 코사인 거리 → RRF($k=60$) 병합 및 근거 청크 반환 | 대표 질의셋 정답 공식 문서 Recall@3 검증 통과 |
| 수집 API · 개념 정규화 | `POST /api/v1/ingest/commit`·`code`, 커밋 해시 멱등성, 경량 LLM 개념 추출 + `pgvector` 기존 개념 매핑/신규 확장, `priority_score` 산정 | 동일 SHA 중복 차단, 기존 개념 매핑 및 `○` 스킵 우선순위 통합 테스트 통과 |
| LangGraph 적응형 학습 루프 | 이해도 상태 기반 자동 분기(`unknown`/`fail` 설명 먼저, `partial`/`pass` 질문 먼저), 오답/`모름` 시 2단계 심화(코드 맥락 → 선행 기본기), 개념당 재시도 최대 2회, Pydantic 루브릭 채점(`○/△/×`), Postgres 체크포인터 | 상태 전이 4대 경로(분기·2단계 상한·`/reveal`·`interrupt()` 재개) 통합 테스트 통과 |
| `dt` CLI | `dt commit`/`dt code`(`--msg`, `--now`), `dt list`, `dt study`, `dt status`, 별칭 `dt-commit`/`dt-code` | 기본 등록 후 즉시 종료, `--now` 및 `dt study` 터미널 학습·Citation 출력 E2E 통과 |

### P0 — Must Have (Phase 2: 자동 수집 + 웹 대시보드 · 데모)

| 기능 | 설명 | 완료 기준 |
|---|---|---|
| GitHub Webhook 자동 수집 | `POST /webhooks/github` `X-Hub-Signature-256` HMAC 서명 검증 + 커밋 해시 멱등성 + Redis/Celery 비동기 분석 | 유효 서명 202 큐 등록, 위조 서명 401 차단, 중복 push 멱등 처리 |
| 2단계 노이즈 필터링 | 1차 규칙 필터(변경 5줄 미만·문서/락파일 제외) + 2차 이해도 DB 대조(최근 `pass` 자동 스킵, 위험 패턴 재감지 우선 등록) | 사소 커밋 및 최근 `pass` 전용 커밋 자동 `skipped` + 스킵 사유 집계 |
| 웹 대시보드 3블록 (Next.js) | ① 우선 학습 대기열(+ 자동 스킵 건수) ② 영역·개념별 `○/△/×` 현황·커밋/오답 이력 ③ 복습 필요·재발 경고 | 3블록 API 및 웹 화면 렌더링, 개념 클릭 시 과거 오답·커밋 이력 조회 |
| 웹 학습 세션 · 직접 입력 | SSE 스트리밍 학습 UI + diff 뷰어 + 공개 GitHub 커밋 URL / 샘플 diff / 텍스트 붙여넣기 입력 | 웹에서 질문·답변·`/reveal`·2단계 심화·Citation 확인까지 완료 |
| 비로그인 데모 모드 | 회원가입 없이 진입 가능한 임시 격리 세션(사전 시드 이해도 DB + 샘플 커밋 + Rate Limit) | 본인 DB와 완전 격리, 호출 한도 초과 시 429 반환, 만료 세션 정리 |

### P1 — Should Have (Phase 3: 정량 평가 · 관측성 · 배포)

| 기능 | 설명 | 완료 기준 |
|---|---|---|
| LLM 채점 · RAG 정량 평가 | 20~30건 골든 JSONL 데이터셋 기반 `pytest` 정량 리포트 | 채점 일치율 ≥ 85%, 오답→정답 오탐률 < 5%, Citation 환각률 및 하이브리드 vs 벡터 단독 Recall@5 수치 출력 |
| 관측성(Observability) | `X-Request-ID`, `structlog` JSON 구조화 로그, LLM 단계별 지연·토큰 사용량 집계 | 요청 단위 로그 추적 및 세션별 토큰 비용 집계 확인 |
| 클라우드 배포 · 포트폴리오 연동 | Docker Compose + HTTPS 리버스 프록시 배포 및 웹 포트폴리오 데모 링크 연결 | 외부 HTTPS 접속으로 비로그인 데모 및 `/health` 정상 응답 |

### P2 — Nice to Have (추후 확장)

| 기능 | 설명 | 완료 기준 |
|---|---|---|
| 포트폴리오 통합 계정 (SSO) | 외부 통합 인증 서버의 OIDC/JWKS JWT를 `get_current_user`에서 검증해 `users(auth_provider, external_sub)` 매핑 | 비즈니스 테이블·학습 이력 변경 없이 인증 어댑터 교체만으로 전환 |
| MCP 서버 래퍼 | 기존 FastAPI API를 호출하는 얇은 MCP 클라이언트 제공 | 코딩 에이전트 채팅에서 대기열 조회·학습 호출 |
| 다언어 AST 맥락 추출 (`tree-sitter`) | Python 외 TypeScript·SQL·Go 함수/블록 본문 자동 추출 | 다언어 변경 줄 소속 함수 본문 추출 |

### Out of Scope (이번 프로젝트 범위 제외)

| 제외 기능 | 제외 이유 |
|---|---|
| 통합 SSO 인증 서버 직접 구축 | 웹 포트폴리오 전체 인프라 과제. 이번 프로젝트는 교체 경계(`external_sub`, `get_current_user`)만 분리 |
| 외부 사용자 일반 회원가입 · GitHub OAuth | 포트폴리오 방문자는 비로그인 데모로 즉시 체험해야 전환율이 높고, OAuth·사용자별 Webhook 관리 공수 과다 |
| 대상 저장소 전체 코드베이스 증분 인덱싱 | 파일 동기화·삭제 반영·다언어 청킹 복잡도 과다. 변경 파일 함수 본문 + 큐레이션 공식 문서 RAG로 충분 |
| 복잡한 시계열 성장 차트 · 스트릭 | 프론트엔드 공수 최소화. 진단·실행 중심 3블록 대시보드에 집중 |
| 자동 코드 수정 / PR 자동 코멘트 작성 | 학습 도구 본질(사용자의 설명·이해 검증)에 집중하며, GitHub 스레드 오염 방지 |

---

## 3. 사용자 스토리

1. **코딩 중 빠른 등록**: "개발자로서, 헷갈리는 코드를 작성한 직후 `dt commit --msg '이 부분 비동기 블로킹 여부 확인'`을 치면 로컬 시크릿이 마스킹된 채 대기열 최상단에 올라가고 터미널이 바로 풀려 코딩 흐름이 끊기지 않길 원한다."
2. **자동 수집 노이즈 제거**: "개발자로서, 평소처럼 `git push`를 했을 때 문서 수정이나 내가 최근에 `○`를 받은 개념만 있는 커밋은 자동으로 걸러지고, 모르는 개념이나 위험 패턴이 들어간 커밋만 대기열에 쌓이길 원한다."
3. **2단계 심화 학습**: "학습자로서, 개념 질문에 틀리거나 '모름'을 눌렀을 때 정답만 짧게 나오지 않고, 먼저 내 코드 맥락에서의 동작을 자세히 설명받고, 그래도 이해가 부족하면 선행 CS·백엔드 원리까지 분해해 설명받은 뒤 재검증되길 원한다."
4. **현재 상태 한눈에 파악**: "학습자로서, 웹 대시보드를 열면 오늘 공부할 우선 대기열, 영역별 `○/△/×` 취약 개념과 과거 오답 커밋, 복습 시점·재발 경고를 한 화면에서 바로 보고 학습을 시작하고 싶다."
5. **면접관 즉시 체험**: "포트폴리오 평가자로서, 회원가입이나 CLI 설치 없이 데모 버튼을 눌러 샘플 diff 또는 공개 GitHub 커밋으로 질문 생성 → 답변 채점 → 공식 문서 Citation → 이해도 갱신 과정을 1분 안에 직접 확인하고 싶다."

---

## 4. 핵심 비즈니스 로직

### 4.1 2단계 노이즈 필터링 및 대기열 우선순위 (`priority_score`)

#### 1단계: 규칙 기반 사전 필터 (LLM 호출 전, 비용 0)
- `source_type == 'webhook'` 자동 수집 항목에 적용한다(`dt commit`/`dt code` 수동 입력과 `web_input`은 사용자가 명시적으로 선택한 항목이므로 1단계 자동 스킵 대상에서 제외).
- 아래 조건 중 하나라도 해당하면 `queue_status = 'skipped'`로 저장하고 LLM을 호출하지 않는다:
  1. 마스킹·제외 파일 필터 후 남은 실질 diff 변경 줄 수(`+`/`-` 합계)가 **5줄 미만**
  2. 변경 파일이 문서(`.md`, `.txt`), 포맷팅/린트 설정, 락파일, 바이너리 파일만으로 구성됨

#### 2단계: 개념 추출 · 이해도 DB 대조 및 우선순위 산정
- diff + 변경 함수 본문에서 개념 후보를 추출해 표준 개념 사전(`concepts`)에 매핑한다(`bge-m3` 실측 기준: 임베딩 코사인 유사도 ≥ `0.80` 자동 매핑, `[0.60, 0.80)` 경계 구간은 상위 3후보 경량 LLM 확정, `< 0.60` 또는 미매칭 시 도메인 하위에 신규 슬러그 등록).
- 각 개념에 대해 `user_concept_mastery`와 코드 위험 패턴 감지 여부를 대조해 항목의 우선순위를 산출한다:

| 조건 (복수 해당 시 최상위 점수 채택 + 가산) | 기본 점수 | 비고 |
|---|---:|---|
| `dt commit` / `dt code` + `--msg` 메모 포함 | **100** | 사용자가 명시적 학습 초점 지정 (항상 `pending`) |
| `dt commit` / `dt code` (메모 없음) 또는 `web_input` | **85** | 수동 등록 항목 (항상 `pending`) |
| `pass(○)` 개념에서 **위험 패턴 재감지** (`regression_flagged = true`) | **80** | 예: `async def` 내부 동기 블로킹 호출 |
| `fail(×)` 또는 `unknown` 개념 포함 | **60** | 미학습·취약 개념 우선 |
| `partial(△)` 개념 포함 | **40** | 부분 이해 보완 |
| `pass(○)` 중 **복습 주기 도래** (`next_review_at <= NOW()`) | **20** | 간격 반복 재확인 후보 |
| `webhook` 항목이며 위 조건에 해당 없음 (최근 `pass` 개념만 존재 또는 추출 개념 0건) | **0** | `queue_status = 'skipped'`, `skip_reason` 기록 |

- 한 세션에 선정하는 학습 대상 개념 수(`target_concept_ids`)는 우선순위 상위 **최대 3개**로 제한한다(4개 이상 추출 시 상위 3개만 세션에 포함하고 나머지는 참고 메타데이터로 보관).

### 4.2 이해도 상태 전이 및 복습 주기 규칙

| 현재 상태 | 학습 결과 | 다음 상태 | `pass_streak` | `next_review_at` (기본 기준) | `regression_flagged` |
|---|---|---|---:|---|---|
| `unknown` / `fail` / `partial` | `pass(○)` | `pass` | `1` | `NOW() + 14 days` | `false` |
| `pass` | `pass(○)` | `pass` | `pass_streak + 1` | streak 2: `+30 days`, streak 3+: `+60 days` | `false` |
| 임의 상태 | 최종 `partial(△)` (상한 도달) | `partial` | `0` | `NOW() + 3 days` | 유지 |
| 임의 상태 | 최종 `fail(×)` (상한 도달) | `fail` | `0` | `NOW() + 1 day` | 유지 |
| `pass` | 신규 커밋에서 위험 패턴 재감지 | `partial` (강등) | `0` | `NOW()` (즉시 복습) | **`true`** |

- ※ 복습 주기 일수(`14 / 30 / 60일`)는 설정 상수로 관리하며 실사용 데이터에 따라 Phase 2에서 조정한다.

### 4.3 적응형 학습 루프 · 2단계 심화 · 루브릭 판정 기준

- **진입 분기**:
  - 개념의 현재 상태가 `unknown` 또는 `fail(×)` → **짧은 핵심 원리·코드 근거 요약 설명(`brief_explain`) 먼저 제공 → 확인 질문(`question`) 출제**.
  - 개념의 현재 상태가 `partial(△)` 또는 `pass(○)` → 설명 없이 **진단 질문(`question`) 먼저 출제**.
- **오답·`모름` 심화 단계 및 상한**:
  - `drilldown_level = 0` (초기 질문) → 답변이 `fail`/`partial`이거나 `/reveal` 요청 시 → **`deep_explain_code` (1차 심화: 현재 diff 줄의 실행 흐름·예외·근거 Citation 상세 해설)** + 1차 보완 질문 (`drilldown_level = 1`).
  - `drilldown_level = 1` → 답변이 다시 `fail`/`partial`이거나 `/reveal` 요청 시 → **`deep_explain_fundamental` (2차 심화: `concepts.prerequisites` 기반 선행 CS·백엔드 원리 분해 설명)** + 2차 기초 확인 질문 (`drilldown_level = 2`).
  - `drilldown_level = 2` → 여전히 `fail`/`partial`이면 **재시도 상한(2회) 도달로 종료**, 최종 등급(`fail` 또는 `partial`)과 핵심 요약(`last_note`)을 DB에 저장하고 다음 개념으로 이동한다.
- **Pydantic 루브릭 등급 기준 (`RubricGrade`)**:
  - **`pass (○)`**: 핵심 동작 원리와 코드 맥락을 정확히 설명했고, 치명적 오개념(`misconceptions`)이 0건.
  - **`partial (△)`**: 큰 방향은 맞으나 핵심 조건·메커니즘이 1개 이상 누락되었거나 경미한 부정확함이 존재.
  - **`fail (×)`**: 핵심 원리를 설명하지 못했거나, 반대로 이해한 오개념이 존재(예: "CORS가 서버 요청 도착 자체를 막는다").
- **설명 문체 규칙**: 모든 해설과 피드백은 **비유를 피하고 정확한 기술 용어와 실행 구조**로 작성한다(타 분야 기원 용어는 원어·기원을 함께 표기 가능).

---

## 5. 엣지케이스

### 5.1 수집 · Diff 파싱 · 마스킹

| 상황 | 처리 |
|---|---|
| 변경 사항이 없는 빈 diff (`dt commit` / `dt code`) | 백엔드 호출 없이 CLI가 `[INFO] 변경 사항이 없습니다.` 출력 후 종료 코드 0 반환 |
| Git 저장소가 아닌 디렉터리에서 `dt commit` 실행 | CLI가 `[ERROR] Git 저장소가 아닙니다.` 출력 후 종료 코드 1 반환 (`dt code <파일경로>`는 Git 외부에서도 허용) |
| 바이너리 파일·삭제된 파일만 포함된 커밋 | 유효 텍스트 diff 0줄 → `dt` 수동 입력 시 안내 후 거부(400), Webhook은 `queue_status='skipped'`(`binary_or_delete_only`) 기록 |
| `.env`·`*.pem`·`uv.lock` 등 제외 파일만 포함된 커밋 | 제외 파일 필터 후 잔여 diff가 비면 Webhook은 `skipped`, CLI는 제외 파일 목록을 출력하고 전송 중단 |
| 10파일 또는 300줄 초과 대형 diff | 핵심 소스 확장자(`.py`, `.sql`, `.ts`, `.tsx`, `.js`, `.go`, `.java`, `.rs`) 우선 선별 후 절단. 제외·절단 파일 목록을 `masking_report`에 저장해 CLI·웹에 명시 |
| 동일 `(user_id, repo_name, commit_sha)` 중복 수집 | DB 부분 유니크 제약 및 서비스 계층 사전 조회로 중복 삽입 차단 → 기존 `ingested_item_id`를 멱등 반환 (`already_ingested: true`) |
| 커밋에서 추출된 학습 개념이 0건 | Webhook은 `skipped`(`no_learning_concept`), `dt` 수동 입력 + `--msg`가 있으면 사용자 메모 기준으로 일반 코드 리뷰 개념 1건 생성 |
| Webhook 커밋의 모든 추출 개념이 최근 `pass`이고 위험 패턴 없음 | `queue_status = 'skipped'`, `skip_reason = 'all_concepts_mastered'`로 기록(대시보드 자동 스킵 건수에 집계) |
| Python 외 언어 파일(`.ts`, `.sql` 등) 변경 | Phase 1에서는 `ast` 함수 추출 대신 diff Hunk 전후 문맥 줄(±20줄)을 `file_contexts`로 첨부 |

### 5.2 LLM 게이트웨이 · 로컬 임베딩 · RAG

| 상황 | 처리 |
|---|---|
| LLM 게이트웨이 타임아웃 / 5xx / 429 Rate Limit | 지수 백오프 재시도 최대 2회(1s, 3s) 후 실패 시 명확한 오류 코드(`502`/`503`) 반환. 세션 상태는 직전 체크포인트 유지(데이터 손실 없음) |
| `gpt-5-mini` 등 `temperature`/`max_tokens` 비지원 모델 오설정 | `LLMClient` 기본값에서 제외(`gpt-5.4-mini` / `gpt-5.5`). 502 provider_error 발생 시 설정 점검 메시지 로깅 |
| 응답의 `finish_reason == "length"` (출력 절단) | 절단 감지 시 경고 로그 기록 + `max_tokens` 상향해 1회 자동 재요청. 재실패 시 오류 반환(잘린 JSON/해설 저장 금지) |
| 루브릭 구조화 JSON 파싱 실패 또는 필드 누락 | Pydantic 검증 오류 사유를 프롬프트에 첨부해 최대 2회 재요청. 3회 실패 시 502 반환 및 raw 응답 로깅(민감정보 제외) |
| LLM이 `retrieved_docs`에 없는 가짜 `cited_chunk_ids` 반환 (Citation 환각) | Pydantic 검증기에서 허용 집합(`retrieved_doc_ids`) 외 ID를 차단·제거하고, 유효 Citation이 0건이면 1회 재요청 후에도 없으면 `citations_unverified` 플래그 기록 |
| 로컬 Ollama 미기동 또는 `bge-m3` 모델 미설치 | `EmbeddingClient`가 연결/404 오류를 감지해 `ollama serve` 및 `ollama pull bge-m3` 안내와 함께 `503` 반환 |
| 하이브리드 검색 결과가 0건 (신규·희귀 기술) | 공식 문서 Citation은 빈 목록(`[]`)으로 명시하고, 변경 코드의 파일·줄 범위만 근거로 인용("공식 문서 근거 없음" 표시, 허위 URL 생성 금지) |

### 5.3 학습 세션 · 상태 전이 · 동시성

| 상황 | 처리 |
|---|---|
| CLI에서 1번 질문 후 Ctrl+C로 종료한 뒤 재접속 | LangGraph `PostgresSaver` 체크포인트에 상태가 영속화되어 있으므로 `dt study <item_id>` 또는 웹에서 직전 질문부터 그대로 재개 |
| 사용자가 질문 단계에서 `[모름 / 해설 먼저 보기]` (`/reveal`) 선택 | `drilldown_level == 0`이면 `deep_explain_code`로 이동해 상세 해설 후 1차 보완 질문 출제(`drilldown_level = 1`). 이미 `1`이면 `deep_explain_fundamental`로 이동 |
| 2차 심화 후에도 미통과 (`drilldown_level == 2`, `fail`/`partial`) | 추가 재질문 없이 즉시 `finalize_concept`로 전이해 현재 등급과 요약 노트를 DB에 기록하고 다음 개념으로 이동(무한 루프 차단) |
| 동일 `session_id`에 동시에 2개의 `/answer` 요청 도착 | 세션 행에 `SELECT ... FOR UPDATE`(또는 분산 락)를 걸어 순차 처리하거나 진행 중 요청이면 `409 Conflict` 반환 |
| 개념 정규화 시 유사도 경계(`0.60~0.80`, `bge-m3` 실측 보정) | 상위 3개 후보 개념을 경량 LLM에 제시해 기존 슬러그 매핑 vs 신규 생성 최종 판정 (허용 목록 외 환각 슬러그는 무시) |

### 5.4 인증 · 보안 · 데모

| 상황 | 처리 |
|---|---|
| `Authorization` 헤더 누락·형식 오류·폐기된 `api_tokens` | `401 Unauthorized` 반환 |
| GitHub Webhook `X-Hub-Signature-256` 서명 불일치 | 본문 파싱·큐 등록 전 즉시 `401 Unauthorized` 반환 (`hmac.compare_digest` 상수 시간 비교 사용) |
| 비로그인 데모 사용자가 LLM 호출 한도 초과 | Redis 슬라이딩 윈도우 Rate Limit(예: IP/세션당 시간당 10회, 일 30회) 초과 시 `429 Too Many Requests` + 사전 생성 샘플 미리보기 안내 |
| 비로그인 데모 세션 만료(`users.expires_at < NOW()`) | 정기 정리 작업이 만료된 데모 사용자와 연관 행(`ON DELETE CASCADE`)을 일괄 삭제 |
| `dt` CLI가 원격 서버로 전송 시 로컬 마스킹 누락·우회 | 백엔드 수집 엔드포인트가 동일 `dt_shared.sanitizer`를 2차 강제 실행해 DB·LLM에 평문 시크릿 유입 차단 |

---

## 6. 설계 파라미터

- **성능**:
  - 단순 조회 API(`/health`, `/queue`, `/mastery`): p95 **300ms 이내**
  - `dt commit` / `dt code` 수집 응답(경량 개념 추출 포함): **5초 이내** (Phase 2 Webhook은 즉시 `202 Accepted` 후 Celery 비동기 처리)
  - 학습 세션 1턴 응답(하이브리드 RAG + 상위 LLM 채점/해설): **10초 이내** (웹 Phase 2에서는 SSE 스트리밍으로 체감 지연 단축)
- **토큰 · 비용 통제**:
  - 입력 diff 상한: 최대 10파일 / 300줄
  - 경량 모델(`gpt-5.4-mini`)과 상위 모델(`gpt-5.5`) 역할 분리
  - 동일 diff/커밋 `analysis_cache_key` 캐싱으로 중복 분석 0회
  - 임베딩은 로컬 오픈소스(`BAAI/bge-m3`)로 API 토큰 소모 0
- **보안**:
  - 사용자 비밀번호 `Argon2id`, CLI Personal API Token `SHA-256` 해시 저장
  - 이중 민감정보 마스킹(`dt` CLI 로컬 + 백엔드 중앙)
  - Webhook `X-Hub-Signature-256` HMAC-SHA256 상수 시간 검증
  - 웹 인증 도입(Phase 2) 시 `HttpOnly` + `SameSite=Lax` 쿠키 또는 `Bearer` 헤더 + 엄격한 CORS 허용 출처
- **호환성**:
  - Python `3.13` (`>=3.12,<3.14`), PostgreSQL 16 + `pgvector`, Redis 7, Next.js(Phase 2)
  - 모든 타임스탬프는 DB `TIMESTAMPTZ` UTC 저장

---

## 7. 변경 이력

| 날짜 | 작성자 | 변경 내용 |
|---|---|---|
| 2026-12-01 | 설계 인터뷰 | 최초 작성. 그릴링 인터뷰 9개 분기 확정 내용(수집 3경로, 2단계 노이즈 필터, 대시보드 3블록, LangGraph 2단계 심화 루프, 하이브리드 RAG, 이중 마스킹, SSO 경계, 5개 도메인 시드, 3단계 수직 로드맵)과 비즈니스 수치 규칙·엣지케이스 표 정립 |
| 2026-12-02 | M1.4 구현 | `BAAI/bge-m3` 실측 분포(동일 개념 패러프레이즈 `0.60~0.74`, 신규 무관 개념 `< 0.59`) 반영해 개념 정규화 임계값을 자동 매핑 `0.80` / 경계 LLM 판정 `0.60~0.80`으로 보정 |
