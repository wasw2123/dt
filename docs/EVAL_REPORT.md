# 정량 평가 리포트 (EVAL_REPORT) — 03-deep_teaching

- **생성 시각 (UTC)**: `2026-12-02T04:45:17Z`
- **데이터셋**: `tests/eval/golden_dataset.jsonl` (25건, 5개 도메인 균등 분포, 증상·현상 중심 비유도 질의)
- **임베딩 모델**: `bge-m3` (전역 23개 공식 문서 청크 대상, 도메인 필터 미적용)
- **채점 모델**: `gpt-5.5` (프로덕션 `_GRADE_SYSTEM` + `RubricGrade` + `verify_rubric_citations` 동일 경로)

---

## 1. 하이브리드 RAG (`FTS/BM25 + pgvector` RRF) vs 벡터 단독 비교

| 지표 | 하이브리드 RRF | 벡터 단독 (`pgvector`) | 차이 (Hybrid - Vector) |
|---|---:|---:|---:|
| **Recall@1** | 88.0% | 80.0% | +8.0%p |
| **Recall@3** | 96.0% | 92.0% | +4.0%p |
| **Recall@5** | 100.0% | 96.0% | +4.0%p |
| **MRR** | 0.9280 | 0.8613 | +0.0667 |

- 순위 우위 비교: 하이브리드 우세 **4건**, 벡터 단독 우세 **1건**, 동률 **20건**

---

## 2. LLM 루브릭 채점 · Citation 근거 검증 결과

| 지표 | 목표치 (PRD / VERIFICATION) | 실측치 | 판정 |
|---|---:|---:|:---:|
| **루브릭 채점 일치율** | ≥ 85.0% | 88.0% (22/25) | **PASS** |
| **오답→정답 오탐률 (FPR)** | < 5.0% | 0.0% (0/8) | **PASS** |
| **Citation 근거율** | ≥ 95.0% | 97.6% (41/42) | **PASS** |
| **Citation 환각률 (차단된 가짜 ID)** | 낮을수록 우수 | 2.4% (1건) | 기록 |
| **출처 미검증 케이스 수** | 0건 목표 | 0건 | 기록 |
| **채점 지연 시간 (p50 / p95)** | ≤ 10,000 ms 목표 | 13424 ms / 20349 ms | 기록 |
| **총 토큰 사용량 (in / out)** | 계측 | 60,563 / 13,266 | 기록 |

### 혼동 행렬 (Confusion Matrix: 행=기대 등급, 열=모델 채점)

| 기대 \ 예측 | `pass` | `partial` | `fail` |
|---|---:|---:|---:|
| **`pass`** | 9 | 0 | 0 |
| **`partial`** | 3 | 5 | 0 |
| **`fail`** | 0 | 0 | 8 |

### 불일치 케이스 상세 (3건)

| case_id | 도메인 | 기대 | 예측 | 지연(ms) | 피드백 요약 |
|---|---|---|---|---:|---|
| `db-02-partial` | `db-sql` | `partial` | `pass` | 15349 | 응답은 요구사항을 정확히 충족합니다. EXPLAIN ANALYZE를 사용해 옵티마이저가 선택한 스캔 방식(Seq Scan vs Index Scan/Index Only Scan)과 실제 실행 통계(actual time |
| `cq-03-partial` | `cache-queue` | `partial` | `pass` | 13372 | 사용자 답변은 핵심 원리를 정확히 서술하여 다중 워커 환경에서 프로세스 내부 dict 캐시가 워커 격리로 인해 무효화가 전파되지 않아 스테일 데이터와 응답 불일치가 발생하고, Redis를 외부 공유 캐시로 전환하면  |
| `rag-03-partial` | `llm-rag` | `partial` | `pass` | 8074 | 사용자 답안은 RAG의 핵심 동작(외부 문서 청크 검색 및 프롬프트 주입), Pydantic 기반 구조화 출력의 목적(신뢰성·일관성 확보), 그리고 애플리케이션 계층에서 cited_chunk_ids를 retrieve |

---

## 3. 케이스별 검색 순위 상세 (전역 23청크 기준)

| case_id | 도메인 | 하이브리드 순위 | 벡터 단독 순위 | 정답 섹션 |
|---|---|---:|---:|---|
| `py-01-pass` | `python-async` | 1 | 1 | FastAPI async def vs def 엔드포인트 실행 규칙과 블로킹 방지 |
| `py-02-fail` | `python-async` | 1 | 3 | OS 프로세스 격리와 Uvicorn 멀티 워커 메모리 모델 |
| `py-03-partial` | `python-async` | 1 | 1 | 멀티 워커 인프로세스 스케줄러 중복 실행과 구조적 해결 |
| `py-04-pass` | `python-async` | 1 | 1 | FastAPI Lifespan과 Depends(yield) 자원 생애주기 |
| `py-05-fail` | `python-async` | 1 | 1 | Request ID 바인딩과 structlog 구조화 로깅 |
| `db-01-pass` | `db-sql` | 1 | 1 | B-tree 인덱스와 복합 인덱스(Multicolumn Index) 컬럼 순서 규칙 |
| `db-02-partial` | `db-sql` | 1 | 1 | EXPLAIN ANALYZE 실행 계획 검증과 부분 유니크 인덱스 |
| `db-03-fail` | `db-sql` | 1 | 1 | 트랜잭션 ACID 정의와 PostgreSQL 격리 수준(Isolation Levels) |
| `db-04-pass` | `db-sql` | 1 | 1 | 갱신 손실(Lost Update) 방지 — 원자적 UPDATE · 비관적 잠금 · 낙관적 잠금 |
| `db-05-partial` | `db-sql` | 1 | 1 | SQLAlchemy 2.0 비동기 세션과 ORM N+1 방지 |
| `sec-01-fail` | `http-security` | 2 | 2 | 출처(Origin), CORS 응답 읽기 차단 정책과 Preflight 조건 |
| `sec-02-pass` | `http-security` | 1 | 1 | CSRF(교차 사이트 요청 위조) 원리와 방어 수단 |
| `sec-03-fail` | `http-security` | 1 | 1 | XSS(교차 사이트 스크립팅), HttpOnly 쿠키의 한계, Refresh 토큰 회전 |
| `sec-04-partial` | `http-security` | 1 | 2 | HTTP 메서드의 멱등성(Idempotency)과 Idempotency-Key 패턴 |
| `sec-05-pass` | `http-security` | 1 | 1 | 비밀번호 저장(Salt + Argon2id/bcrypt) · API 토큰 해시 · Webhook HMAC |
| `cq-01-fail` | `cache-queue` | 1 | 1 | Cache-Aside 읽기 패턴과 수정 시 키 삭제(Invalidate) + TTL 전략 |
| `cq-02-pass` | `cache-queue` | 1 | 1 | 멀티 워커 환경의 외부 공유 캐시(Redis)와 원자적 분산 잠금(SET NX EX) |
| `cq-03-partial` | `cache-queue` | 5 | Miss | 멀티 워커 환경의 외부 공유 캐시(Redis)와 원자적 분산 잠금(SET NX EX) |
| `cq-04-partial` | `cache-queue` | 1 | 1 | Celery 비동기 작업 큐와 컨테이너 볼륨 영속성 |
| `cq-05-fail` | `cache-queue` | 2 | 1 | Celery 비동기 작업 큐와 컨테이너 볼륨 영속성 |
| `rag-01-fail` | `llm-rag` | 1 | 1 | 밀집 벡터 임베딩과 pgvector HNSW vs B-tree 인덱스 트레이드오프 |
| `rag-02-pass` | `llm-rag` | 1 | 1 | FTS/BM25 키워드 검색과 RRF(Reciprocal Rank Fusion) 하이브리드 검색 |
| `rag-03-partial` | `llm-rag` | 1 | 1 | RAG 근거 주입(Grounding), Citation 검증 및 Pydantic 구조화 출력 |
| `rag-04-pass` | `llm-rag` | 1 | 1 | LangGraph StateGraph · 조건부 분기 · interrupt() 체크포인터 영속화 |
| `rag-05-partial` | `llm-rag` | 1 | 5 | RAG 근거 주입(Grounding), Citation 검증 및 Pydantic 구조화 출력 |
