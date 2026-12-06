---
source_name: Redis & Celery Official Documentation
domain: cache-queue
default_url: https://redis.io/docs/latest/develop/use/patterns/
---

## Cache-Aside 읽기 패턴과 수정 시 키 삭제(Invalidate) + TTL 전략
Source: https://redis.io/docs/latest/develop/use/patterns/

**Cache-Aside(Lazy Loading)** 패턴에서 애플리케이션은 읽기 요청 시 먼저 Redis를 조회해 히트(Cache Hit)면 즉시 반환하고, 미스(Cache Miss)면 DB를 조회한 뒤 결과를 TTL(Time To Live)과 함께 Redis에 저장하고 반환한다.
데이터가 수정될 때 캐시 값을 새 값으로 직접 덮어쓰기(Update)하면 동시 요청 A(값 100)와 B(값 200)에서 DB 반영 순서(`A -> B`, 최종 200)와 캐시 쓰기 순서(`B -> A`, 캐시 100)가 역전되어 **오래된 데이터(Stale Data)가 만료 전까지 캐시에 고착**될 수 있다. 따라서 표준 전략은 **1) DB 트랜잭션을 먼저 커밋한 뒤, 2) 해당 Redis 캐시 키를 삭제(`DEL`, Invalidate)**하여 다음 읽기 요청이 DB의 최신 값을 다시 채우게 하는 것이다. 네트워크 순단으로 캐시 삭제가 실패하거나 외부 배치 도구가 DB를 직접 수정하는 상황에 대비해 모든 캐시 키에는 반드시 만료 시간(**TTL**)을 안전망으로 설정한다.

## 멀티 워커 환경의 외부 공유 캐시(Redis)와 원자적 분산 잠금(SET NX EX)
Source: https://redis.io/docs/latest/commands/set/

`uvicorn --workers 4` 또는 다중 컨테이너 배포에서 파이썬 전역 `dict`에 캐시를 두고 수정 API에서 `cache.pop(key, None)`을 호출하면, 요청을 처리한 워커 1개의 메모리에서만 삭제되고 나머지 3개 워커의 `dict`에는 구버전 값이 그대로 남아 응답할 때마다 다른 값이 반환된다. 모든 워커가 일관된 캐시 상태와 Rate Limit 카운터를 보려면 외부 공유 인메모리 저장소인 Redis를 사용해야 한다.
또한 여러 워커 중 단 하나만 특정 작업을 수행하도록 상호 배제할 때는 `SET lock_key unique_owner_token NX EX 30` 명령으로 키 부재 확인(`NX`)과 크래시 대비 자동 만료(`EX`)를 단일 원자적 연산으로 처리하고, 해제 시에는 Lua 스크립트로 `unique_owner_token` 일치 여부를 확인한 뒤 삭제해 타 워커의 잠금을 잘못 지우지 않게 한다.

## Celery 비동기 작업 큐와 컨테이너 볼륨 영속성
Source: https://docs.celeryq.dev/en/stable/getting-started/introduction.html

LLM 다단계 분석이나 외부 GitHub API 호출처럼 수 초 이상 걸리는 작업을 웹 요청 핸들러 안에서 동기 대기하면 응답 지연과 타임아웃이 발생한다. 웹 서버는 서명 검증과 요청 적재 후 Redis 브로커에 작업 메시지만 발행하고 즉시 `202 Accepted`를 반환하며, 별도 **Celery Worker** 프로세스가 백그라운드에서 작업을 소비한다. 브로커 재전송으로 같은 작업이 2회 실행될 수 있으므로 워커 태스크는 항상 커밋 해시나 작업 키 기준으로 **멱등(Idempotent)**하게 작성해야 한다.
한편 Docker 컨테이너는 별도의 게스트 OS 커널을 부팅하는 가상머신과 달리 **호스트 OS 커널을 공유**하면서 네임스페이스(Namespace)와 cgroups로 격리된 사용자 영역 프로세스다. 컨테이너 내부 쓰기 가능 레이어는 컨테이너 삭제·재생성 시 함께 소멸하므로 PostgreSQL 데이터 디렉터리(`/var/lib/postgresql/data`)는 반드시 명명된 볼륨(Named Volume)에 마운트해 보존한다.

## Redis Lua 스크립트 원자적 슬라이딩 윈도우 Rate Limiting(ZSET)
Source: https://redis.io/docs/latest/develop/interact/programmability/eval-intro/

멀티 워커 환경에서 요청 횟수 제한(Rate Limit)을 구현할 때 `ZREMRANGEBYSCORE`, `ZCARD`, `ZADD`를 개별 명령으로 호출하면 두 요청이 동시에 한도 미만으로 판정되어 상한을 초과하는 TOCTOU 경쟁 조건이 발생한다. Redis는 Lua 스크립트(`EVAL`/`EVALSHA`)를 단일 스레드 이벤트 루프에서 **원자적(Atomic)**으로 실행하므로, 정렬 집합(ZSET)에서 만료 타임스탬프 제거 → 현재 창 내 요청 수 검사 → 허용 시 고유 멤버 추가 및 `EXPIRE` 갱신, 거부 시 남은 대기 시간(`Retry-After`) 계산까지를 중간 끼어들기 없이 1회 왕복으로 처리할 수 있다.

## 캐시 스탬피드(Cache Stampede)와 지터 TTL · 싱글플라이트 방어
Source: https://redis.io/docs/latest/develop/use/patterns/

트래픽이 집중되는 인기 키의 TTL이 만료되는 순간 수많은 동시 요청이 모두 캐시 미스를 겪고 동시에 원본 DB로 몰려 부하 급증과 장애를 유발하는 현상을 **캐시 스탬피드(Cache Stampede / Thundering Herd)**라 한다. 이를 완화하려면 대량 키가 동일 시각에 만료되지 않도록 TTL에 무작위 오차(**Jitter**)를 더하고, 만료 시점에는 분산 잠금 또는 단일 비행(Singleflight) 패턴으로 단 1개의 요청만 원본 DB에서 재계산해 캐시를 채우도록 제한한다.

## Celery JSON 직렬화 강제, acks_late 및 지수 백오프 재시도 설계
Source: https://docs.celeryq.dev/en/stable/userguide/tasks.html

Celery 작업 직렬화 포맷으로 `pickle`을 허용하면 Redis 브로커가 침해되었을 때 역직렬화 과정에서 임의 코드 실행(RCE)이 가능해지므로 `task_serializer="json"`과 `accept_content=["json"]`을 반드시 강제해야 한다. 작업 도중 워커 프로세스가 강제 종료되었을 때 메시지 유실을 막으려면 작업 완료 후 브로커에 확인 응답을 보내는 `acks_late=True`를 사용하고, 외부 API 일시 오류(`5xx`/네트워크 타임아웃)는 즉시 무한 재시도하지 않고 **지수 백오프(Exponential Backoff) + 최대 재시도 횟수 상한**으로 제어해 외부 장애가 큐 폭주로 번지지 않게 격리한다.
