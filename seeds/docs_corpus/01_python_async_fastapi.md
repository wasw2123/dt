---
source_name: Python asyncio & FastAPI Official Docs
domain: python-async
default_url: https://fastapi.tiangolo.com/async/
---

## OS 프로세스 격리와 Uvicorn 멀티 워커 메모리 모델
Source: https://www.uvicorn.org/deployment/

운영체제(OS)는 실행 중인 각 프로세스에 독립된 가상 주소 공간(Virtual Address Space)을 할당한다. `uvicorn main:app --workers 4` 명령은 마스터 프로세스 아래에 4개의 독립된 Python 워커 프로세스를 포크(fork)/스폰(spawn)한다. 각 워커 프로세스는 자체 Python 인터프리터와 전역 메모리를 가지므로, 파이썬 모듈 전역 변수(`count = 0`, 인메모리 `dict` 캐시, `asyncio.Lock`)는 워커 간에 절대 공유되지 않는다. 멀티 워커 환경에서 공유 상태나 잠금이 필요하면 PostgreSQL이나 Redis 같은 외부 프로세스 간 저장소를 사용해야 한다.

## 스레드(Thread)와 단일 스레드 asyncio 이벤트 루프
Source: https://docs.python.org/3/library/asyncio-eventloop.html

스레드는 하나의 프로세스 메모리 공간을 공유하는 실행 흐름 단위다. 반면 Python `asyncio` 이벤트 루프는 **단일 스레드(Single Thread)** 위에서 동작하는 협력적 멀티태스킹(Cooperative Multitasking) 스케줄러다. 코루틴(`async def`)이 네트워크·디스크 비동기 I/O를 만나 `await` 표현식에 도달하면 이벤트 루프에 실행 제어권을 반환하고, 이벤트 루프는 I/O 완료 통지(epoll/kqueue)가 올 때까지 대기 중인 다른 코루틴을 실행한다.

## FastAPI async def vs def 엔드포인트 실행 규칙과 블로킹 방지
Source: https://fastapi.tiangolo.com/async/

FastAPI는 엔드포인트 선언 방식에 따라 실행 경로를 다르게 처리한다.
1. `async def` 엔드포인트: 워커 프로세스의 **메인 이벤트 루프 스레드에서 직접 실행**된다. 따라서 내부에서 `time.sleep()`, `requests.get()`, 동기 DB 드라이버 등 `await`를 지원하지 않는 동기 블로킹 함수를 호출하면 그 함수가 끝날 때까지 **해당 워커 프로세스의 이벤트 루프 전체가 멈추며**, 다른 사용자의 `/health` 요청까지 모두 지연된다.
2. 일반 `def` 엔드포인트: FastAPI(Starlette)가 외부 스레드 풀(`anyio.to_thread.run_sync`, 기본 최대 40개 워커 스레드)에 위임해 실행하므로 이벤트 루프를 막지 않는다. 동기 라이브러리를 호출해야 할 때는 `def`로 선언하거나, `async def` 내부에서 해당 호출만 `await asyncio.to_thread(sync_func, ...)`로 감싸야 한다.

## FastAPI Lifespan과 Depends(yield) 자원 생애주기
Source: https://fastapi.tiangolo.com/advanced/events/

ASGI `lifespan` 컨텍스트 매니저는 워커 프로세스가 기동될 때 `yield` 이전 코드를 1회 실행해 비동기 DB 엔진(`AsyncEngine`)이나 HTTP 커넥션 풀을 초기화하고, 프로세스 종료 신호 시 `yield` 이후 블록에서 `await engine.dispose()`로 자원을 정리한다. 요청 단위 자원(예: `AsyncSession`)은 `Depends(get_db_session)` 내부에서 `async with session_factory() as session: yield session`으로 주입해 응답 직후 세션이 누수 없이 반환되게 한다.

## 멀티 워커 인프로세스 스케줄러 중복 실행과 구조적 해결
Source: https://docs.celeryq.dev/en/stable/userguide/periodic-tasks.html

웹 애플리케이션의 `lifespan` 내부에서 `APScheduler` 같은 인프로세스 타이머를 시작하면, `--workers 4`로 기동했을 때 4개 프로세스가 각각 독립된 스케줄러를 띄워 동일한 정각 작업(푸시 알림 발송, 정산 등)이 4번 중복 실행된다. 작업 본문을 큐에 넣더라도 스케줄러가 각 워커 안에 있으면 큐 메시지가 4번 발행된다. 해결 방법은 스케줄러 역할을 웹 워커에서 분리해 **단일 프로세스 1개**(예: Celery Beat 단일 컨테이너, 시스템 Cron, 또는 별도 단일 스케줄러 프로세스)만 기동하거나, 실행 직전 DB Advisory Lock(`pg_try_advisory_lock`) / Redis 원자적 잠금(`SET key val NX EX`)으로 단일 실행을 보장하는 것이다.

## Request ID 바인딩과 structlog 구조화 로깅
Source: https://www.structlog.org/en/stable/contextvars.html

비동기 웹 서버에서는 단일 스레드에서 수십 개의 요청 코루틴이 교차 실행되므로 일반 텍스트 로그만으로는 특정 요청의 전후 흐름을 분리할 수 없다. 미들웨어에서 요청 진입 시 `X-Request-ID`(UUID)를 생성해 `contextvars`(`structlog.contextvars.bind_contextvars`)에 바인딩하면, 해당 코루틴 체인에서 남기는 모든 JSON 로그와 예외 추적 이벤트에 동일한 `request_id`가 자동 기록되어 간헐 오류 발생 시 단일 요청 단위로 즉시 필터링할 수 있다.
