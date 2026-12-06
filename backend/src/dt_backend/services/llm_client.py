"""LLMClient abstraction and OpenAI-compatible gateway adapter with safety guards."""

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol, TypedDict, TypeVar

import httpx
import structlog
from pydantic import BaseModel, ValidationError

from dt_backend.core.config import Settings

logger = structlog.get_logger(__name__)

ModelTier = Literal["light", "strong"]
StreamDeltaCallback = Callable[[str], Awaitable[None]]
T = TypeVar("T", bound=BaseModel)


class _ChatMessage(TypedDict):
    role: Literal["system", "user", "assistant"]
    content: str


class _ResponseFormat(TypedDict):
    type: Literal["json_object"]


class _StreamOptions(TypedDict):
    include_usage: bool


class _ChatCompletionPayload(TypedDict, total=False):
    model: str
    messages: list[_ChatMessage]
    temperature: float
    max_tokens: int
    max_completion_tokens: int
    response_format: _ResponseFormat
    stream: bool
    stream_options: _StreamOptions


@dataclass(frozen=True)
class RecordedLLMCall:
    tier: ModelTier
    system_prompt: str
    user_prompt: str
    temperature: float
    max_tokens: int
    json_mode: bool

_CODE_FENCE_RE = re.compile(r"\A```(?:json)?\s*\n(.*?)\n```\s*\Z", re.S)
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


class LLMClientError(RuntimeError):
    """Raised when the LLM gateway fails, truncates unrecoverably, or violates schema."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        truncated: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.truncated = truncated


@dataclass(frozen=True)
class LLMResponse:
    content: str
    model: str
    finish_reason: str | None
    prompt_tokens: int
    completion_tokens: int
    call_count: int = 1
    latency_ms: int = 0


class LLMClient(Protocol):
    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        tier: ModelTier = "light",
        temperature: float = 0.2,
        max_tokens: int = 800,
        json_mode: bool = False,
    ) -> LLMResponse: ...

    async def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        *,
        tier: ModelTier = "light",
        temperature: float = 0.2,
        max_tokens: int = 800,
        max_validation_retries: int = 2,
    ) -> tuple[T, LLMResponse]: ...

    async def stream_complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        tier: ModelTier = "light",
        temperature: float = 0.2,
        max_tokens: int = 800,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LLMResponse: ...


def strip_json_code_fence(text: str) -> str:
    stripped = text.strip()
    match = _CODE_FENCE_RE.match(stripped)
    if match:
        return match.group(1).strip()
    return stripped


def _is_response_format_rejection(status_code: int, body_text: str) -> bool:
    if status_code not in (400, 422):
        return False
    lowered = body_text.lower()
    keywords = ("unsupported_feature", "response_format", "json_object")
    return any(kw in lowered for kw in keywords)


def _is_parameter_rejection(status_code: int, body_text: str) -> bool:
    if status_code not in (400, 422, 502):
        return False
    lowered = body_text.lower()
    keywords = ("temperature", "max_tokens", "unsupported parameter", "provider_error")
    return any(kw in lowered for kw in keywords)


class OpenAICompatibleLLMClient:
    """Async OpenAI-compatible `/chat/completions` client with tier routing and safety guards."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        light_model: str = "gpt-5.4-mini",
        strong_model: str = "gpt-5.5",
        timeout_seconds: float = 45.0,
        backoff_seconds: tuple[float, ...] = (1.0, 3.0),
        max_tokens_ceiling: int = 8192,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._light_model = light_model
        self._strong_model = strong_model
        self._timeout = timeout_seconds
        self._backoff_seconds = backoff_seconds
        self._max_tokens_ceiling = max_tokens_ceiling
        self._http_client = http_client
        self._supports_response_format = True
        self._reasoning_compat_models: set[str] = set()
        self._stream_unsupported_models: set[str] = set()

    def resolve_model(self, tier: ModelTier) -> str:
        return self._light_model if tier == "light" else self._strong_model

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        tier: ModelTier = "light",
        temperature: float = 0.2,
        max_tokens: int = 800,
        json_mode: bool = False,
    ) -> LLMResponse:
        if not self._api_key:
            raise LLMClientError("AI_API_KEY가 설정되어 있지 않습니다.")

        model = self.resolve_model(tier)
        resp = await self._request_with_retries(
            model=model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=json_mode,
        )

        # Guard against truncated responses (`finish_reason == "length"`): retry once with headroom
        if resp.finish_reason == "length":
            if model in self._reasoning_compat_models:
                # Reasoning models share max_completion_tokens across thinking + output tokens
                bumped_tokens = min(max(int(max_tokens * 3), 4096), self._max_tokens_ceiling)
            else:
                bumped_tokens = min(int(max_tokens * 1.8), self._max_tokens_ceiling)
            logger.warning(
                "llm_response_truncated_retrying",
                model=model,
                previous_max_tokens=max_tokens,
                bumped_max_tokens=bumped_tokens,
            )
            if bumped_tokens <= max_tokens:
                raise LLMClientError(
                    f"응답이 최대 토큰 상한({max_tokens})에 도달해 절단되었습니다.",
                    truncated=True,
                )
            retry_resp = await self._request_with_retries(
                model=model,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=temperature,
                max_tokens=bumped_tokens,
                json_mode=json_mode,
            )
            combined = LLMResponse(
                content=retry_resp.content,
                model=retry_resp.model,
                finish_reason=retry_resp.finish_reason,
                prompt_tokens=resp.prompt_tokens + retry_resp.prompt_tokens,
                completion_tokens=resp.completion_tokens + retry_resp.completion_tokens,
                call_count=resp.call_count + retry_resp.call_count,
                latency_ms=resp.latency_ms + retry_resp.latency_ms,
            )
            if combined.finish_reason == "length":
                raise LLMClientError(
                    f"max_tokens 상향({bumped_tokens}) 재요청 후에도 응답이 절단되었습니다.",
                    truncated=True,
                )
            logger.info(
                "llm_call_completed",
                tier=tier,
                model=combined.model,
                prompt_tokens=combined.prompt_tokens,
                completion_tokens=combined.completion_tokens,
                call_count=combined.call_count,
                latency_ms=combined.latency_ms,
                json_mode=json_mode,
                retried_truncation=True,
            )
            return combined

        logger.info(
            "llm_call_completed",
            tier=tier,
            model=resp.model,
            prompt_tokens=resp.prompt_tokens,
            completion_tokens=resp.completion_tokens,
            call_count=resp.call_count,
            latency_ms=resp.latency_ms,
            json_mode=json_mode,
            retried_truncation=False,
        )
        return resp

    async def stream_complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        tier: ModelTier = "light",
        temperature: float = 0.2,
        max_tokens: int = 800,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LLMResponse:
        """Stream token deltas via OpenAI SSE with safe fallback to non-streaming complete()."""
        if not self._api_key:
            raise LLMClientError("AI_API_KEY가 설정되어 있지 않습니다.")

        model = self.resolve_model(tier)
        resp = await self._stream_request_or_fallback(
            tier=tier,
            model=model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            on_delta=on_delta,
        )
        if resp.finish_reason == "length":
            if model in self._reasoning_compat_models:
                bumped_tokens = min(max(int(max_tokens * 3), 4096), self._max_tokens_ceiling)
            else:
                bumped_tokens = min(int(max_tokens * 1.8), self._max_tokens_ceiling)
            if bumped_tokens <= max_tokens:
                raise LLMClientError(
                    f"응답이 최대 토큰 상한({max_tokens})에 도달해 절단되었습니다.",
                    truncated=True,
                )
            retry_resp = await self.complete(
                system_prompt,
                user_prompt,
                tier=tier,
                temperature=temperature,
                max_tokens=bumped_tokens,
                json_mode=False,
            )
            return LLMResponse(
                content=retry_resp.content,
                model=retry_resp.model,
                finish_reason=retry_resp.finish_reason,
                prompt_tokens=resp.prompt_tokens + retry_resp.prompt_tokens,
                completion_tokens=resp.completion_tokens + retry_resp.completion_tokens,
                call_count=resp.call_count + retry_resp.call_count,
                latency_ms=resp.latency_ms + retry_resp.latency_ms,
            )
        return resp

    async def _stream_request_or_fallback(
        self,
        *,
        tier: ModelTier,
        model: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
        on_delta: StreamDeltaCallback | None,
    ) -> LLMResponse:
        if model in self._stream_unsupported_models:
            fallback_resp = await self.complete(
                system_prompt,
                user_prompt,
                tier=tier,
                temperature=temperature,
                max_tokens=max_tokens,
                json_mode=False,
            )
            if on_delta is not None and fallback_resp.content:
                await on_delta(fallback_resp.content)
            return fallback_resp

        url = f"{self._base_url}/chat/completions"
        headers = {"Authorization": f"Bearer {self._api_key}"}
        reasoning_compat = model in self._reasoning_compat_models
        payload: _ChatCompletionPayload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if reasoning_compat:
            payload["max_completion_tokens"] = max_tokens
        else:
            payload["temperature"] = temperature
            payload["max_tokens"] = max_tokens

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self._timeout)
        started = time.perf_counter()
        emitted_any = False

        try:
            async with client.stream("POST", url, headers=headers, json=payload) as response:
                if response.status_code != 200:
                    body_bytes = await response.aread()
                    body_text = body_bytes.decode("utf-8", errors="replace")[:400]
                    if response.status_code in (400, 422) or (
                        response.status_code in _RETRYABLE_STATUS_CODES and not emitted_any
                    ):
                        lowered_body = body_text.lower()
                        if response.status_code in (400, 422) and (
                            "stream" in lowered_body or "unsupported" in lowered_body
                        ):
                            self._stream_unsupported_models.add(model)
                        logger.warning(
                            "llm_stream_fallback_to_non_stream",
                            model=model,
                            status_code=response.status_code,
                        )
                        fallback_resp = await self.complete(
                            system_prompt,
                            user_prompt,
                            tier=tier,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            json_mode=False,
                        )
                        if on_delta is not None and fallback_resp.content:
                            await on_delta(fallback_resp.content)
                        return fallback_resp
                    raise LLMClientError(
                        f"LLM 스트리밍 게이트웨이 오류 (HTTP {response.status_code}): {body_text}",
                        status_code=response.status_code,
                    )

                parts: list[str] = []
                resolved_model = model
                finish_reason: str | None = None
                prompt_tokens = 0
                completion_tokens = 0
                had_error_chunk = False
                error_chunk_msg = ""
                saw_done = False

                async for raw_line in response.aiter_lines():
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data_part = line.removeprefix("data:").strip()
                    if data_part == "[DONE]":
                        saw_done = True
                        break
                    try:
                        chunk_obj = json.loads(data_part)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk_obj, dict):
                        continue
                    err_val = chunk_obj.get("error")
                    if err_val:
                        had_error_chunk = True
                        error_chunk_msg = str(err_val)[:200]
                        break
                    if isinstance(chunk_obj.get("model"), str):
                        resolved_model = str(chunk_obj["model"])
                    usage = chunk_obj.get("usage")
                    if isinstance(usage, dict):
                        prompt_tokens = int(usage.get("prompt_tokens", prompt_tokens) or 0)
                        completion_tokens = int(
                            usage.get("completion_tokens", completion_tokens) or 0
                        )
                    choices = chunk_obj.get("choices")
                    if isinstance(choices, list) and choices:
                        first_choice = choices[0]
                        if isinstance(first_choice, dict):
                            if first_choice.get("finish_reason") is not None:
                                finish_reason = str(first_choice["finish_reason"])
                            delta = first_choice.get("delta")
                            if isinstance(delta, dict):
                                piece = delta.get("content")
                                if isinstance(piece, str) and piece:
                                    parts.append(piece)
                                    emitted_any = True
                                    if on_delta is not None:
                                        await on_delta(piece)

                full_content = "".join(parts)
                if not full_content.strip():
                    logger.warning(
                        "llm_stream_empty_fallback_to_non_stream",
                        model=model,
                        had_error_chunk=had_error_chunk,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                    )
                    lowered_err = error_chunk_msg.lower()
                    transient_markers = ("rate_limit", "429", "overloaded", "timeout", "503")
                    is_transient_err = any(m in lowered_err for m in transient_markers)
                    if (
                        prompt_tokens == 0
                        and completion_tokens == 0
                        and not is_transient_err
                        and (
                            not had_error_chunk
                            or "unsupported" in lowered_err
                            or "stream" in lowered_err
                        )
                    ):
                        self._stream_unsupported_models.add(model)
                    fallback_resp = await self.complete(
                        system_prompt,
                        user_prompt,
                        tier=tier,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        json_mode=False,
                    )
                    if on_delta is not None and fallback_resp.content:
                        await on_delta(fallback_resp.content)
                    return fallback_resp

                if had_error_chunk or (finish_reason is None and not saw_done):
                    logger.warning(
                        "llm_stream_interrupted_mid_response",
                        model=model,
                        had_error_chunk=had_error_chunk,
                        saw_done=saw_done,
                        emitted_chars=len(full_content),
                    )
                    raise LLMClientError(
                        "LLM 스트리밍 응답이 완료 전에 중단되었습니다. 다시 시도하세요."
                    )

                elapsed_ms = int((time.perf_counter() - started) * 1000)
                stream_resp = LLMResponse(
                    content=full_content,
                    model=resolved_model,
                    finish_reason=finish_reason or "stop",
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    call_count=1,
                    latency_ms=elapsed_ms,
                )
                logger.info(
                    "llm_call_completed",
                    tier=tier,
                    model=stream_resp.model,
                    prompt_tokens=stream_resp.prompt_tokens,
                    completion_tokens=stream_resp.completion_tokens,
                    call_count=1,
                    latency_ms=stream_resp.latency_ms,
                    json_mode=False,
                    retried_truncation=False,
                    streamed=True,
                )
                return stream_resp
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            if not emitted_any:
                fallback_resp = await self.complete(
                    system_prompt,
                    user_prompt,
                    tier=tier,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    json_mode=False,
                )
                if on_delta is not None and fallback_resp.content:
                    await on_delta(fallback_resp.content)
                return fallback_resp
            raise LLMClientError(
                f"LLM 스트리밍 중 네트워크/타임아웃 오류: {exc.__class__.__name__}"
            ) from exc
        finally:
            if owns_client:
                await client.aclose()

    async def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        *,
        tier: ModelTier = "light",
        temperature: float = 0.2,
        max_tokens: int = 800,
        max_validation_retries: int = 2,
    ) -> tuple[T, LLMResponse]:
        current_prompt = user_prompt
        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_calls = 0
        total_latency_ms = 0
        last_error = ""

        for attempt in range(max_validation_retries + 1):
            resp = await self.complete(
                system_prompt,
                current_prompt,
                tier=tier,
                temperature=temperature,
                max_tokens=max_tokens,
                json_mode=True,
            )
            total_prompt_tokens += resp.prompt_tokens
            total_completion_tokens += resp.completion_tokens
            total_calls += resp.call_count
            total_latency_ms += resp.latency_ms

            cleaned = strip_json_code_fence(resp.content)
            try:
                parsed_json = json.loads(cleaned)
                validated = response_model.model_validate(parsed_json)
                return validated, LLMResponse(
                    content=cleaned,
                    model=resp.model,
                    finish_reason=resp.finish_reason,
                    prompt_tokens=total_prompt_tokens,
                    completion_tokens=total_completion_tokens,
                    call_count=total_calls,
                    latency_ms=total_latency_ms,
                )
            except (json.JSONDecodeError, ValidationError) as exc:
                last_error = str(exc)
                logger.warning(
                    "llm_structured_validation_failed",
                    attempt=attempt + 1,
                    schema=response_model.__name__,
                    error=last_error[:300],
                )
                current_prompt = (
                    f"{user_prompt}\n\n"
                    "[이전 응답 형식 오류 — 반드시 수정하여 유효한 JSON 객체만 출력하세요]\n"
                    f"{last_error[:600]}"
                )

        raise LLMClientError(
            f"구조화 출력({response_model.__name__}) 검증이 "
            f"{max_validation_retries + 1}회 연속 실패했습니다: {last_error[:300]}"
        )

    async def _request_with_retries(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
        json_mode: bool,
    ) -> LLMResponse:
        url = f"{self._base_url}/chat/completions"
        headers = {"Authorization": f"Bearer {self._api_key}"}

        def build_payload(
            *,
            reasoning_compat: bool,
            use_json_mode: bool,
        ) -> _ChatCompletionPayload:
            payload: _ChatCompletionPayload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
            if reasoning_compat:
                payload["max_completion_tokens"] = max_tokens
            else:
                payload["temperature"] = temperature
                payload["max_tokens"] = max_tokens
            if use_json_mode:
                payload["response_format"] = {"type": "json_object"}
            return payload

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self._timeout)
        calls = 0
        started = time.perf_counter()

        try:
            max_attempts = len(self._backoff_seconds) + 1
            attempt = 0
            compat_probes = 0
            while attempt < max_attempts:
                reasoning_compat = model in self._reasoning_compat_models
                use_json_mode = json_mode and self._supports_response_format
                calls += 1
                try:
                    response = await client.post(
                        url,
                        headers=headers,
                        json=build_payload(
                            reasoning_compat=reasoning_compat,
                            use_json_mode=use_json_mode,
                        ),
                    )
                except (httpx.TimeoutException, httpx.RequestError) as exc:
                    if attempt < len(self._backoff_seconds):
                        await asyncio.sleep(self._backoff_seconds[attempt])
                        attempt += 1
                        continue
                    raise LLMClientError(
                        f"LLM 게이트웨이 네트워크/타임아웃 오류: {exc.__class__.__name__}"
                    ) from exc

                if response.status_code == 200:
                    data = response.json()
                    choice = data["choices"][0]
                    usage = data.get("usage") or {}
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    return LLMResponse(
                        content=str(choice["message"].get("content") or ""),
                        model=str(data.get("model") or model),
                        finish_reason=choice.get("finish_reason"),
                        prompt_tokens=int(usage.get("prompt_tokens", 0)),
                        completion_tokens=int(usage.get("completion_tokens", 0)),
                        call_count=calls,
                        latency_ms=elapsed_ms,
                    )

                body_text = response.text[:400]

                # Compatibility fallback 1: gateway does not support response_format=json_object
                if (
                    compat_probes < 2
                    and use_json_mode
                    and _is_response_format_rejection(response.status_code, body_text)
                ):
                    compat_probes += 1
                    self._supports_response_format = False
                    logger.warning(
                        "llm_response_format_unsupported_disabling",
                        model=model,
                        status_code=response.status_code,
                    )
                    continue

                # Compatibility fallback 2: model rejects temperature / max_tokens (reasoning mode)
                if (
                    compat_probes < 2
                    and not reasoning_compat
                    and _is_parameter_rejection(response.status_code, body_text)
                ):
                    compat_probes += 1
                    self._reasoning_compat_models.add(model)
                    logger.warning(
                        "llm_parameter_fallback_to_reasoning_mode",
                        model=model,
                        status_code=response.status_code,
                    )
                    continue

                if (
                    response.status_code in _RETRYABLE_STATUS_CODES
                    and attempt < len(self._backoff_seconds)
                ):
                    await asyncio.sleep(self._backoff_seconds[attempt])
                    attempt += 1
                    continue

                raise LLMClientError(
                    f"LLM 게이트웨이 오류 (HTTP {response.status_code}): {body_text}",
                    status_code=response.status_code,
                )

            raise LLMClientError("LLM 게이트웨이 재시도 한도를 초과했습니다.")
        finally:
            if owns_client:
                await client.aclose()


class MockLLMClient:
    """Deterministic mock LLM client recording every call for unit/integration assertions."""

    def __init__(
        self,
        responder: Callable[[str, str, ModelTier], str] | None = None,
        *,
        queued_responses: list[str] | None = None,
    ) -> None:
        self._responder = responder
        self._queue = list(queued_responses or [])
        self.calls: list[RecordedLLMCall] = []

    async def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        tier: ModelTier = "light",
        temperature: float = 0.2,
        max_tokens: int = 800,
        json_mode: bool = False,
    ) -> LLMResponse:
        self.calls.append(
            RecordedLLMCall(
                tier=tier,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                json_mode=json_mode,
            )
        )
        if self._queue:
            content = self._queue.pop(0)
        elif self._responder is not None:
            content = self._responder(system_prompt, user_prompt, tier)
        else:
            raise LLMClientError("MockLLMClient에 준비된 응답이 없습니다.")

        return LLMResponse(
            content=content,
            model=f"mock-{tier}",
            finish_reason="stop",
            prompt_tokens=50,
            completion_tokens=30,
            call_count=1,
        )

    async def complete_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        response_model: type[T],
        *,
        tier: ModelTier = "light",
        temperature: float = 0.2,
        max_tokens: int = 800,
        max_validation_retries: int = 2,
    ) -> tuple[T, LLMResponse]:
        current_prompt = user_prompt
        total_calls = 0
        last_error = ""
        for _ in range(max_validation_retries + 1):
            resp = await self.complete(
                system_prompt,
                current_prompt,
                tier=tier,
                temperature=temperature,
                max_tokens=max_tokens,
                json_mode=True,
            )
            total_calls += resp.call_count
            cleaned = strip_json_code_fence(resp.content)
            try:
                validated = response_model.model_validate(json.loads(cleaned))
                return validated, LLMResponse(
                    content=cleaned,
                    model=resp.model,
                    finish_reason=resp.finish_reason,
                    prompt_tokens=resp.prompt_tokens * total_calls,
                    completion_tokens=resp.completion_tokens * total_calls,
                    call_count=total_calls,
                )
            except (json.JSONDecodeError, ValidationError) as exc:
                last_error = str(exc)
                current_prompt = f"{user_prompt}\n\n[Validation Error]\n{last_error}"
        raise LLMClientError(f"Mock structured validation failed: {last_error}")

    async def stream_complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        tier: ModelTier = "light",
        temperature: float = 0.2,
        max_tokens: int = 800,
        on_delta: StreamDeltaCallback | None = None,
    ) -> LLMResponse:
        resp = await self.complete(
            system_prompt,
            user_prompt,
            tier=tier,
            temperature=temperature,
            max_tokens=max_tokens,
            json_mode=False,
        )
        if on_delta is not None and resp.content:
            mid = max(1, len(resp.content) // 2)
            for piece in (resp.content[:mid], resp.content[mid:]):
                if piece:
                    await on_delta(piece)
        return resp


def build_llm_client(settings: Settings) -> OpenAICompatibleLLMClient:
    return OpenAICompatibleLLMClient(
        base_url=settings.ai_api_base_url,
        api_key=settings.ai_api_key,
        light_model=settings.ai_light_model,
        strong_model=settings.ai_strong_model,
        timeout_seconds=settings.ai_timeout_seconds,
    )
