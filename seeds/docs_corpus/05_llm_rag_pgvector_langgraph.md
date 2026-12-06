---
source_name: pgvector, Pydantic & LangGraph Official Docs
domain: llm-rag
default_url: https://github.com/pgvector/pgvector
---

## 밀집 벡터 임베딩과 pgvector HNSW vs B-tree 인덱스 트레이드오프
Source: https://github.com/pgvector/pgvector#hnsw

임베딩 모델(예: `BAAI/bge-m3`, 1024차원)은 텍스트 의미를 고차원 실수 벡터로 변환하며, 의미 유사도는 주로 **코사인 거리(`1 - cosine_similarity`, pgvector `<=>` 연산자)**로 측정한다. 관계형 DB의 **B-tree 인덱스**는 스칼라 값의 대소 정렬에 기반하므로 1024차원 벡터 공간의 거리 탐색에 사용할 수 없다.
`pgvector`의 **HNSW(Hierarchical Navigable Small World)** 인덱스는 다층 근사 최근접 이웃(ANN) 그래프를 구성해 상위 희소 계층에서 큰 보폭으로 이동한 뒤 하위 조밀 계층에서 정밀 탐색을 수행한다. 전체 행과 거리를 일일이 계산하는 Exact Scan 대비 탐색 속도가 월등히 빠르지만, **정확한 100% 일치 대신 재현율(Recall)과 탐색 속도, 높은 메모리 점유량 및 인덱스 구축 비용(`m`, `ef_construction`)을 맞바꾸는 트레이드오프**가 존재한다.

## FTS/BM25 키워드 검색과 RRF(Reciprocal Rank Fusion) 하이브리드 검색
Source: https://www.postgresql.org/docs/16/textsearch.html

밀집 벡터 검색은 문맥과 유의어 매칭에 강하지만 `EXPLAIN ANALYZE`, `SameSite=None`, `SELECT FOR UPDATE` 같은 **정확한 기술 식별자·옵션명**에서 관련 없는 일반 문서를 상위에 올리는 한계가 있다. 반대로 역색인(Inverted Index) 기반 **FTS(Full-Text Search, PostgreSQL `tsvector` + GIN 인덱스)**와 **BM25** 알고리즘은 단어 빈도 포화(TF), 역문서 빈도(IDF), 문서 길이 정규화를 통해 정확한 용어 일치를 강하게 포착한다.
벡터 코사인 거리와 BM25 점수는 분포와 척도가 달라 단순 가중합 시 한쪽 점수에 지배되기 쉽다. **RRF(Reciprocal Rank Fusion)**는 각 검색기의 순위(`rank`)만 사용해 `score(d) = 1 / (k + rank_vec(d)) + 1 / (k + rank_kw(d))` (통상 `k = 60`)로 병합하므로 별도 점수 정규화 없이 두 검색기의 상위 합의를 안정적으로 결합한다.

## RAG 근거 주입(Grounding), Citation 검증 및 Pydantic 구조화 출력
Source: https://docs.pydantic.dev/latest/concepts/models/

**RAG(Retrieval-Augmented Generation)**는 모델이 지켜야 할 정적 규칙집이 아니라, **질의와 관련된 외부 문서 청크를 실시간 검색해 프롬프트 컨텍스트에 삽입함으로써 모델이 사전학습 기억 대신 제공된 근거 문서에 기반해 응답하도록 만드는 아키텍처**다.
응답의 신뢰성과 채점 일관성을 확보하려면 자유 서술형 텍스트 대신 Pydantic 스키마 기반 **구조화 출력(Structured Output)**을 사용한다. 특히 LLM이 실제로는 검색되지 않은 문서 ID나 허위 URL을 출처로 지어내는 인용 환각을 막기 위해, 프롬프트에 주입한 `retrieved_doc_ids` 집합 안에 응답의 `cited_chunk_ids`가 실제로 존재하는지 애플리케이션 검증기에서 대조하고 위반 시 거부·재요청한다. 또한 API 응답의 `finish_reason == "length"`를 확인해 `max_tokens` 부족으로 중간에 잘린 JSON이나 해설이 정상 결과로 저장되지 않게 차단한다.

## LangGraph StateGraph · 조건부 분기 · interrupt() 체크포인터 영속화
Source: https://langchain-ai.github.io/langgraph/concepts/low_level/

**LangGraph**는 에이전트 실행 흐름을 명시적인 상태 스키마(`StudyState`), 처리 함수 노드(Node), 채점 결과나 재시도 횟수에 따라 다음 노드를 결정하는 조건부 엣지(Conditional Edge)로 모델링한다. 자유 대화 루프와 달리 `drilldown_level >= 2` 같은 종료 가드를 그래프 엣지에 명시해 무한 루프와 토큰 폭증을 결정적으로 차단한다.
사용자의 답변 입력을 기다려야 하는 지점에서는 `interrupt()`로 그래프 실행을 일시 중단하고 `langgraph-checkpoint-postgres`(`AsyncPostgresSaver`)를 통해 현재 `thread_id`의 전체 상태를 PostgreSQL에 직렬화해 저장한다. 이후 사용자가 CLI나 웹 어느 클라이언트에서든 답변을 제출하면 저장된 체크포인트에서 직전 상태를 복원해 다음 노드(`grade_answer` 등)부터 정확히 이어서 실행한다.

## LLM SSE 토큰 스트리밍(stream=true) 청크 파싱과 폴백·절단 감지
Source: https://platform.openai.com/docs/api-reference/streaming

OpenAI 호환 Chat Completions API에 `stream=true`와 `stream_options={"include_usage": true}`를 전달하면 모델은 최종 응답을 기다리지 않고 생성된 토큰 조각(`choices[0].delta.content`)을 SSE `data: {...}` 프레임으로 순차 전송하며, 마지막 청크에 `finish_reason`과 총 토큰 사용량(`usage`)을 담아 `[DONE]`으로 종료한다. 프록시나 특정 모델이 스트리밍 파라미터를 거부(`400`/`422`)하거나 중간 연결이 끊길 수 있으므로 비스트리밍 `complete()` 폴백 경로를 유지해야 하며, 스트리밍 완료 후에도 반드시 `finish_reason == "length"` 여부를 확인해 출력 절단 시 상향 토큰 한도로 재요청해야 한다.

## 문서 청킹 전략(섹션 경계 보존·중첩 오프셋·코드 균등 배분)과 검색 품질
Source: https://www.postgresql.org/docs/16/textsearch-controls.html

임베딩 및 키워드 색인 전 문서를 고정 글자 수로 무작정 자르면 제목·정의·예외 조건이 서로 다른 청크로 분리되어 검색 재현율과 문맥 정확도가 크게 떨어진다. 마크다운 헤딩(`##`) 단위로 의미 섹션을 우선 분리하고, 장문 섹션만 단락 경계 기준으로 분할하면서 인접 청크 간에 일정 문자 중첩(`overlap_chars`)을 두면 경계 문맥 손실을 줄일 수 있다. 다중 파일 코드 diff를 LLM 컨텍스트에 넣을 때도 앞쪽 파일 하나가 전체 예산을 독점하지 않도록 파일 티어 우선순위와 균등 배분(Water-Filling) 및 개념별 스코프 필터링을 적용해야 한다.

## RAG 및 루브릭 채점 정량 평가 지표(Recall@K · MRR · 혼동 행렬 · FPR)
Source: https://en.wikipedia.org/wiki/Mean_reciprocal_rank

검색 품질 평가에서 **Recall@K**는 전체 평가 질의 중 정답 문서가 상위 `K`개 안에 포함된 비율이고, **MRR(Mean Reciprocal Rank)**은 각 질의에서 정답이 처음 등장한 순위 `r`의 역수 `1/r`을 평균한 지표로 상위 1~2위 정확도를 민감하게 반영한다. LLM 채점 품질은 기대 등급(`pass`/`partial`/`fail`)과 예측 등급의 **혼동 행렬(Confusion Matrix)**로 분해해 점검해야 하며, 특히 오개념이 포함된 `fail` 답안을 `pass`로 잘못 통과시키는 **오탐률(FPR, False Positive Rate)**을 별도 상한(예: 5% 미만)으로 통제해야 전체 일치율 수치에 가려진 치명적 오채점을 막을 수 있다.
