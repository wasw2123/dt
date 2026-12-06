---
source_name: PostgreSQL 16 & SQLAlchemy 2.0 Official Docs
domain: db-sql
default_url: https://www.postgresql.org/docs/16/indexes.html
---

## B-tree 인덱스와 복합 인덱스(Multicolumn Index) 컬럼 순서 규칙
Source: https://www.postgresql.org/docs/16/indexes-multicolumn.html

PostgreSQL의 기본 인덱스인 B-tree는 키 값을 정렬된 균형 트리로 저장한다. 복합 인덱스 `(A, B)`는 **먼저 선행 컬럼 `A` 기준으로 정렬되고, 동일한 `A` 값을 가진 행들 내부에서만 후행 컬럼 `B` 기준으로 정렬**된다.
따라서 `WHERE user_id = 100 AND created_at >= '2026-11-01' ORDER BY created_at DESC` 쿼리에서는 동등(`=`) 조건 컬럼인 `user_id`를 앞에 둔 `(user_id, created_at)` 인덱스가 유리하다. DB가 `user_id = 100` 리프 구간으로 즉시 이동한 뒤 이미 `created_at` 순으로 정렬된 엔트리를 추가 정렬(Sort) 없이 범위 스캔할 수 있기 때문이다. 반대로 `(created_at, user_id)` 인덱스는 전체 기간에 `user_id = 100`이 흩어져 있어 불필요한 인덱스 엔트리를 넓게 읽어야 한다. 또한 인덱스를 과도하게 추가하면 `INSERT`/`UPDATE`/`DELETE` 때마다 모든 인덱스 트리를 갱신하는 쓰기 증폭(Write Amplification)과 디스크·버퍼 풀 점유가 증가한다.

## EXPLAIN ANALYZE 실행 계획 검증과 부분 유니크 인덱스
Source: https://www.postgresql.org/docs/16/using-explain.html

쿼리가 실제로 인덱스를 사용하는지는 추측하지 않고 `EXPLAIN ANALYZE <SQL>`로 검증한다. `EXPLAIN`만 실행하면 통계 추정치만 보여주지만, `EXPLAIN ANALYZE`는 쿼리를 실제 실행해 선택된 노드(`Seq Scan` 전체 테이블 스캔 vs `Index Scan` / `Index Only Scan`), 실제 소요 시간(`actual time`), 읽고 버린 행 수(`Rows Removed by Filter`)를 반환한다. 데이터 변경 쿼리를 `EXPLAIN ANALYZE`로 측정할 때는 `BEGIN; EXPLAIN ANALYZE ...; ROLLBACK;`으로 감싸 부작용을 막는다.
한편 PostgreSQL의 부분 유니크 인덱스(`CREATE UNIQUE INDEX ... ON ingested_items (user_id, repo_name, commit_sha) WHERE commit_sha IS NOT NULL`)는 `WHERE` 조건을 만족하는 행에만 유일성을 강제하므로, 커밋 해시가 있는 요청의 중복 삽입은 DB 레벨에서 멱등하게 차단하면서 `commit_sha IS NULL`인 행은 다중 저장을 허용한다.

## 트랜잭션 ACID 정의와 PostgreSQL 격리 수준(Isolation Levels)
Source: https://www.postgresql.org/docs/16/transaction-iso.html

트랜잭션의 ACID 4속성은 다음을 의미한다.
- **Atomicity (원자성)**: 트랜잭션 내 모든 SQL 문이 전부 반영(Commit)되거나 전부 취소(Rollback)된다.
- **Consistency (일관성)**: 트랜잭션 전후로 기본키·외래키·유니크·`CHECK` 제약과 도메인 무결성 불변식(예: 잔액 ≥ 0)이 항상 성립한다. ("동일 요청에 동일 응답"은 멱등성의 정의이며 ACID의 일관성이 아니다.)
- **Isolation (격리성)**: 동시에 실행 중인 트랜잭션들이 서로 커밋 전 중간 상태를 노출하거나 간섭하지 않도록 제어한다. PostgreSQL의 기본 격리 수준은 **Read Committed**로, 커밋된 데이터만 읽지만 한 트랜잭션 안에서도 다른 트랜잭션이 방금 커밋한 변경은 다음 `SELECT`에서 보일 수 있다.
- **Durability (지속성)**: 커밋 완료 응답이 반환된 트랜잭션은 직후 서버 전원이 차단되더라도 WAL(Write-Ahead Log) 디스크 기록을 통해 영구 보존된다.

## 갱신 손실(Lost Update) 방지 — 원자적 UPDATE · 비관적 잠금 · 낙관적 잠금
Source: https://www.postgresql.org/docs/16/explicit-locking.html

두 요청이 동시에 `SELECT remaining FROM coupons WHERE id = 1`(값 10)을 읽고 파이썬 메모리에서 `10 - 1`을 계산해 `UPDATE SET remaining = 9`를 실행하면 2장이 발급되었는데 수량은 1만 줄어드는 **갱신 손실(Lost Update)** 및 초과 발급이 발생한다. 애플리케이션 메모리의 `asyncio.Lock`은 단일 워커 프로세스 안에서만 유효하므로 반드시 DB 레벨에서 제어해야 한다.
1. **단일 원자적 UPDATE**: `UPDATE coupons SET remaining = remaining - 1 WHERE id = :id AND remaining > 0`을 실행하고 영향받은 행 수(`rowcount == 1`)로 성공 여부를 판정한다. 행 단위 배타 잠금이 자동 적용되어 가장 간결하고 빠르다.
2. **비관적 잠금(Pessimistic Lock)**: 트랜잭션 내에서 `SELECT ... FROM coupons WHERE id = :id FOR UPDATE`로 행 배타 잠금을 먼저 획득해 다른 트랜잭션의 수정을 커밋 전까지 대기시킨다. 충돌이 빈번하고 복합 검증 로직이 필요한 재고·결제 처리에 적합하다.
3. **낙관적 잠금(Optimistic Lock)**: 잠금을 미리 걸지 않고 `UPDATE ... SET ..., version = version + 1 WHERE id = :id AND version = :read_version`을 실행해 `rowcount == 0`이면 동시 수정 충돌로 판단하고 재시도하거나 `409 Conflict`를 반환한다. 읽기가 대부분이고 실제 수정 충돌이 드문 문서·프로필 편집에 유리하다.

## SQLAlchemy 2.0 비동기 세션과 ORM N+1 방지
Source: https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html

ORM에서 부모 목록 100건을 `SELECT`한 뒤 루프에서 지연 로딩(Lazy Loading) 관계를 읽으면 100번의 추가 쿼리가 나가는 **N+1 문제**가 발생하며, SQLAlchemy `AsyncSession`에서는 암묵적 동기 I/O가 금지되어 `MissingGreenlet` 예외가 발생한다. 따라서 `select(User).options(selectinload(User.api_tokens))`(`IN` 절 1회 추가 쿼리, 1:N 컬렉션 권장) 또는 `joinedload`(`LEFT OUTER JOIN`, N:1 단건 관계 권장)로 명시적 즉시 로딩(Eager Loading)을 지정하고, 커밋 후 속성 접근 시 재조회가 일어나지 않도록 `expire_on_commit=False`를 설정한다.

## PostgreSQL JSONB GIN 인덱스(jsonb_path_ops)와 포함 연산자(@>) 최적화
Source: https://www.postgresql.org/docs/16/datatype-json.html

PostgreSQL `JSONB` 컬럼 내부 배열·객체를 애플리케이션으로 전체 로드해 순회하면 행 수가 증가할수록 I/O와 메모리가 선형 폭증하고 상한 제한(예: `LIMIT 100`) 시 오래된 레코드가 누락된다. `CREATE INDEX ... USING gin (col jsonb_path_ops)` 인덱스를 생성하면 JSONB 포함 연산자(`@>`)를 역색인(GIN)으로 직접 탐색할 수 있다. 기본 `jsonb_ops` 대비 `jsonb_path_ops`는 키 존재 연산자(`?`, `?|`, `?&`)를 지원하지 않는 대신 각 값의 경로 해시만 색인해 인덱스 크기가 훨씬 작고 `@>` 조회 속도가 빠르다.

## PostgreSQL MVCC(다중 버전 동시성 제어)와 Autovacuum · Dead Tuple 정리
Source: https://www.postgresql.org/docs/16/mvcc-intro.html

PostgreSQL은 읽기 트랜잭션이 쓰기를 막지 않고 쓰기가 읽기를 막지 않도록 **MVCC(Multi-Version Concurrency Control)**를 구현한다. 행을 `UPDATE`하거나 `DELETE`해도 기존 튜플을 제자리에서 덮어쓰지 않고 트랜잭션 ID(`xmin`, `xmax`)를 표시한 새 버전 튜플을 추가한다. 이전 버전의 더 이상 보이지 않는 튜플(Dead Tuple)이 누적되면 테이블·인덱스 비대화(Bloat)와 트랜잭션 ID 랩어라운드 위험이 커지므로, 백그라운드 **Autovacuum** 프로세스가 주기적으로 죽은 튜플 공간을 재사용 가능 상태로 회수하고 통계 정보(`ANALYZE`)를 갱신해 쿼리 플래너 정확도를 유지한다.

## SQLAlchemy 커넥션 풀(pool_size · max_overflow · pool_pre_ping)과 트랜잭션 경계
Source: https://docs.sqlalchemy.org/en/20/core/pooling.html

PostgreSQL은 백엔드 커넥션 1개당 별도 서버 프로세스와 메모리를 점유하므로 워커 수 × (`pool_size + max_overflow`) 합계가 PostgreSQL `max_connections`를 초과하지 않게 설계해야 한다. `pool_pre_ping=True`를 켜면 풀에서 커넥션을 꺼낼 때 경량 연결 상태 확인을 수행해 DB 재기동이나 유휴 방화벽 단절로 끊어진 소켓을 자동 폐기·재연결한다. 또한 외부 HTTP 호출이나 LLM 스트리밍 대기 시간 동안 DB 트랜잭션(`FOR UPDATE` 잠금 포함)을 길게 점유하지 않도록 필요한 최소 범위로 트랜잭션 경계를 관리해야 커넥션 풀 고갈과 잠금 대기를 방지할 수 있다.

## Alembic 스키마 마이그레이션과 트랜잭션 DDL·다운그레이드 설계
Source: https://alembic.sqlalchemy.org/en/latest/operations.html

운영 스키마 변경은 ORM `create_all()` 대신 버전 관리되는 Alembic 마이그레이션 스크립트로 적용해야 환경 간 스키마 드리프트가 발생하지 않는다. PostgreSQL은 대부분의 DDL(`CREATE TABLE`, `ALTER TABLE`, `CREATE INDEX`)을 트랜잭션 안에서 원자적으로 롤백할 수 있지만, 대규모 운영 테이블의 무중단 인덱스 생성(`CREATE INDEX CONCURRENTLY`)은 트랜잭션 블록 외부(`autocommit_block`)에서만 실행 가능하다. 모든 마이그레이션 리비전은 `upgrade()`와 대칭되는 `downgrade()`를 함께 구현해 CI에서 `upgrade -> downgrade -> upgrade` 왕복 무결성을 검증해야 한다.
