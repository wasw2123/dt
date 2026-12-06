"""Per-request ContextVar bridge for live LangGraph SSE stage and token-delta streaming."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

StreamEventCallback = Callable[[str, dict[str, object]], Awaitable[None]]

_STREAM_CALLBACK: ContextVar[StreamEventCallback | None] = ContextVar(
    "dt_study_stream_callback",
    default=None,
)


def is_stream_active() -> bool:
    """Return True when the current async task is executing inside an SSE stream request."""
    return _STREAM_CALLBACK.get() is not None


async def emit_stream_event(event: str, payload: dict[str, object]) -> None:
    """Emit an SSE event (`stage`, `delta`) if a stream sink is bound to the current context."""
    cb = _STREAM_CALLBACK.get()
    if cb is not None:
        await cb(event, payload)


@contextmanager
def bind_stream_callback(callback: StreamEventCallback) -> Iterator[None]:
    """Bind an async SSE callback for the duration of a streaming study turn."""
    token = _STREAM_CALLBACK.set(callback)
    try:
        yield
    finally:
        _STREAM_CALLBACK.reset(token)
