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

## asyncio.TaskGroup · create_task 예외 전파 및 CancelledError 처리
Source: https://docs.python.org/3/library/asyncio-task.html

`asyncio.create_task()`로 백그라운드 태스크를 생성한 뒤 참조를 변수에 보관하지 않으면 실행 도중 가비지 컬렉션에 의해 태스크가 예기치 않게 취소될 수 있으며, `await`하지 않은 태스크의 예외는 호출자 흐름으로 전파되지 않아 장애가 은폐된다. Python 3.11+의 `async with asyncio.TaskGroup() as tg:` 구조적 동시성(Structured Concurrency)을 사용하면 하위 태스크 중 하나가 실패할 때 나머지 형제 태스크를 자동 취소하고 `ExceptionGroup`으로 모아 전파한다. 또한 `asyncio.CancelledError`는 `Exception`이 아닌 `BaseException`을 상속하므로 `except Exception:`으로 삼켜지지 않으며, `except BaseException:`으로 잡은 경우에는 정리 후 반드시 다시 `raise`해야 정상적인 태스크 취소가 동작한다.

## httpx.AsyncClient 커넥션 풀 재사용과 타임아웃(connect/read/pool) 설계
Source: https://www.python-httpx.org/async/

외부 API 호출마다 `httpx.AsyncClient`를 새로 생성·폐기하면 매 요청마다 TCP 3-way 핸드셰이크와 TLS 협상을 반복해 지연과 소켓 고갈(TIME_WAIT)이 발생한다. 애플리케이션 `lifespan`에서 장기 수명 `AsyncClient`를 1회 생성해 연결 풀(`Limits(max_connections, max_keepalive_connections)`)을 재사용하고 종료 시 `await client.aclose()`로 정리한다. 타임아웃은 단일 값 대신 `httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)`처럼 단계별로 분리해 지정해야 외부 서버가 응답 본문을 무한 지연할 때 워커 슬롯이 고갈되는 연쇄 장애를 차단한다.

## FastAPI SSE 스트리밍과 asyncio.Queue 백프레셔·종료 정리
Source: https://fastapi.tiangolo.com/advanced/custom-response/

Server-Sent Events(`text/event-stream`)는 단일 HTTP 응답 연결을 유지한 채 서버가 `event:` / `data:` 프레임을 단방향으로 푸시하는 프로토콜이다. FastAPI `StreamingResponse` 내부 비동기 제너레이터에서 생산자 코루틴과 `asyncio.Queue`로 분리하면 LLM 토큰 생성과 HTTP 전송을 병렬 처리할 수 있다. 클라이언트가 연결을 조기 종료하면 제너레이터의 `finally` 블록에서 생산자 태스크를 `cancel()`하고 `contextlib.suppress(BaseException)`으로 `await` 정리해야 백그라운드 LLM 호출 및 DB 세션 누수가 발생하지 않으며, 리버스 프록시 버퍼링을 끄기 위해 `Cache-Control: no-cache`와 `X-Accel-Buffering: no` 헤더를 함께 전송한다.

## Python 정적 타입(TypedDict·Protocol·Pydantic)과 런타임 경계 검증
Source: https://docs.python.org/3/library/typing.html

정적 타입 힌트에서 `Any`나 무타입 `dict`를 남용하면 타입 검사기(mypy/pyright)가 누락 키나 잘못된 반환 타입을 전혀 탐지하지 못한다. 내부 구조화 딕셔너리에는 `TypedDict`를, 구현체 교체와 테스트 목(Mock) 주입을 위한 인터페이스에는 구조적 서브타이핑인 `Protocol`을 사용한다. 단, Python 타입 힌트는 기본적으로 런타임 강제력이 없으므로 HTTP 요청 본문, 환경 변수, LLM JSON 응답처럼 신뢰할 수 없는 외부 입력 경계에서는 반드시 Pydantic `BaseModel.model_validate()`로 런타임 스키마·길이·열거형 검증을 수행해야 한다.
