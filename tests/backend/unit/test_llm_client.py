"""Unit tests for OpenAICompatibleLLMClient (tier routing, truncation, retries, fallback)."""

import json

import httpx
import pytest
import structlog
from pydantic import BaseModel

from dt_backend.core.logging import configure_logging
from dt_backend.services.llm_client import LLMClientError, OpenAICompatibleLLMClient


class _SamplePayload(BaseModel):
    grade: str
    score: int


def _ok_json(
    content: str,
    *,
    model: str = "gpt-5.4-mini",
    finish_reason: str = "stop",
) -> dict[str, object]:
    return {
        "model": model,
        "choices": [
            {
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 40},
    }


async def test_tier_routing_and_bearer_auth_header() -> None:
    seen_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-secret-key"
        body = json.loads(request.content.decode("utf-8"))
        seen_models.append(body["model"])
        return httpx.Response(200, json=_ok_json("ok", model=body["model"]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://copa.codyssey.kr/v1",
            api_key="test-secret-key",
            light_model="gpt-5.4-mini",
            strong_model="gpt-5.5",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        r_light = await client.complete("sys", "usr", tier="light")
        r_strong = await client.complete("sys", "usr", tier="strong")

    assert seen_models == ["gpt-5.4-mini", "gpt-5.5"]
    assert r_light.prompt_tokens == 100
    assert r_strong.model == "gpt-5.5"


async def test_truncation_finish_reason_retries_once_and_blocks_if_still_truncated() -> None:
    seen_max_tokens: list[int] = []

    def recover_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_max_tokens.append(body["max_tokens"])
        if len(seen_max_tokens) == 1:
            return httpx.Response(200, json=_ok_json("partial...", finish_reason="length"))
        return httpx.Response(200, json=_ok_json("complete text", finish_reason="stop"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(recover_handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        res = await client.complete("sys", "usr", max_tokens=500)
        assert res.content == "complete text"
        assert res.call_count == 2
        assert res.prompt_tokens == 200
        assert seen_max_tokens == [500, 900]

    def always_truncated(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_json("cut...", finish_reason="length"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(always_truncated)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        with pytest.raises(LLMClientError) as exc_info:
            await client.complete("sys", "usr", max_tokens=500)
        assert exc_info.value.truncated is True


async def test_structured_output_feeds_validation_error_back_and_fails_after_budget() -> None:
    prompts_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompts_seen.append(body["messages"][1]["content"])
        if len(prompts_seen) == 1:
            return httpx.Response(
                200,
                json=_ok_json('```json\n{"grade": "pass", "score": "not-an-int"}\n```'),
            )
        return httpx.Response(
            200,
            json=_ok_json('```json\n{"grade": "pass", "score": 95}\n```'),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        parsed, meta = await client.complete_structured("sys", "grade this", _SamplePayload)
        assert parsed == _SamplePayload(grade="pass", score=95)
        assert meta.call_count == 2
        assert "score" in prompts_seen[1]  # Validation error fed back to the model

    # Exhausting retry budget must raise LLMClientError instead of silently succeeding
    def bad_json_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_json("not json at all"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_json_handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        with pytest.raises(LLMClientError, match="연속 실패"):
            await client.complete_structured(
                "sys",
                "grade this",
                _SamplePayload,
                max_validation_retries=1,
            )


async def test_gateway_parameter_rejection_falls_back_and_401_does_not_retry() -> None:
    payloads: list[dict[str, object]] = []

    def param_reject_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        payloads.append(body)
        if "temperature" in body:
            return httpx.Response(
                502,
                json={"error": {"message": "provider_error: unsupported parameter temperature"}},
            )
        return httpx.Response(200, json=_ok_json("compat-ok"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(param_reject_handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        res = await client.complete("sys", "usr", tier="strong", max_tokens=600)
        assert res.content == "compat-ok"
        assert "temperature" not in payloads[1]
        assert payloads[1]["max_completion_tokens"] == 600

    auth_calls = 0

    def unauth_handler(_: httpx.Request) -> httpx.Response:
        nonlocal auth_calls
        auth_calls += 1
        return httpx.Response(401, json={"error": "invalid api key"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(unauth_handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="bad-key",
            backoff_seconds=(0.0, 0.0),
            http_client=http,
        )
        with pytest.raises(LLMClientError) as exc_info:
            await client.complete("sys", "usr")
        assert exc_info.value.status_code == 401
        assert auth_calls == 1


async def test_gateway_unsupported_response_format_and_reasoning_fallback_cached() -> None:
    payloads: list[dict[str, object]] = []

    def combined_reject_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        payloads.append(body)
        if "response_format" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Requested feature is not supported.",
                        "code": "unsupported_feature",
                    }
                },
            )
        if "temperature" in body:
            return httpx.Response(
                502,
                json={
                    "error": {
                        "message": "Provider returned an error.",
                        "code": "provider_error",
                    }
                },
            )
        return httpx.Response(200, json=_ok_json('{"grade": "pass", "score": 99}'))

    async with httpx.AsyncClient(transport=httpx.MockTransport(combined_reject_handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        # 1st call probes: drops response_format -> switches to reasoning_compat -> succeeds
        parsed1, resp1 = await client.complete_structured(
            "sys", "usr", _SamplePayload, tier="strong", max_tokens=500
        )
        assert parsed1.grade == "pass" and parsed1.score == 99
        assert resp1.call_count == 3
        assert len(payloads) == 3

        # 2nd call reuses learned gateway capabilities in a single HTTP request!
        parsed2, resp2 = await client.complete_structured(
            "sys", "usr2", _SamplePayload, tier="strong", max_tokens=500
        )
        assert parsed2.score == 99
        assert resp2.call_count == 1
        assert len(payloads) == 4
        assert "response_format" not in payloads[3]
        assert "temperature" not in payloads[3]
        assert payloads[3]["max_completion_tokens"] == 500


async def test_reasoning_model_truncation_bumps_completion_budget_to_at_least_4096() -> None:
    seen_limits: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if "temperature" in body:
            return httpx.Response(
                502,
                json={"error": {"message": "provider_error", "code": "provider_error"}},
            )
        limit = int(body["max_completion_tokens"])
        seen_limits.append(limit)
        if len(seen_limits) == 1:
            return httpx.Response(200, json=_ok_json("잘린 해설...", finish_reason="length"))
        return httpx.Response(200, json=_ok_json("완전한 심화 해설입니다.", finish_reason="stop"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        res = await client.complete("sys", "usr", tier="strong", max_tokens=1100)
        assert res.content == "완전한 심화 해설입니다."
        assert seen_limits == [1100, 4096]


async def test_llm_client_accumulates_latency_and_emits_scrubbed_structlog(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging(log_format="json", log_level="INFO")
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id="req-llm-obs-001")

    call_idx = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return httpx.Response(200, json=_ok_json("partial...", finish_reason="length"))
        if call_idx == 2:
            return httpx.Response(
                200,
                json=_ok_json('{"grade": "pass", "score": "bad-int"}', finish_reason="stop"),
            )
        return httpx.Response(
            200,
            json=_ok_json('{"grade": "pass", "score": 98}', finish_reason="stop"),
        )

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = OpenAICompatibleLLMClient(
                base_url="https://example.test/v1",
                api_key="sk-never-log-this-llm-secret-123456",
                backoff_seconds=(0.0,),
                http_client=http,
            )
            parsed, meta = await client.complete_structured(
                "sys", "usr", _SamplePayload, tier="strong", max_tokens=500
            )
            assert parsed == _SamplePayload(grade="pass", score=98)
            assert meta.call_count == 3
            assert isinstance(meta.latency_ms, int)
            assert meta.latency_ms >= 0
    finally:
        structlog.contextvars.clear_contextvars()

    raw_output = capsys.readouterr().out
    assert "sk-never-log-this-llm-secret-123456" not in raw_output

    completed_events = [
        json.loads(line)
        for line in raw_output.splitlines()
        if line.strip().startswith("{") and '"llm_call_completed"' in line
    ]
    assert len(completed_events) == 2
    first_ev, second_ev = completed_events
    assert first_ev["request_id"] == "req-llm-obs-001"
    assert first_ev["tier"] == "strong"
    assert first_ev["model"] == "gpt-5.4-mini"
    assert first_ev["call_count"] == 2
    assert first_ev["retried_truncation"] is True
    assert first_ev["prompt_tokens"] == 200
    assert first_ev["completion_tokens"] == 80
    assert isinstance(first_ev["latency_ms"], int) and first_ev["latency_ms"] >= 0
    assert second_ev["retried_truncation"] is False
    assert second_ev["call_count"] == 1
    assert isinstance(second_ev["latency_ms"], int) and second_ev["latency_ms"] >= 0


async def test_stream_complete_emits_token_deltas_and_falls_back_on_unsupported_stream() -> None:
    sse_payload = (
        'data: {"model":"gpt-5.5","choices":[{"delta":{"content":"첫 번째 "},'
        '"finish_reason":null}]}\n\n'
        'data: {"model":"gpt-5.5","choices":[{"delta":{"content":"토큰 해설입니다."},'
        '"finish_reason":"stop"}],'
        '"usage":{"prompt_tokens":120,"completion_tokens":35}}\n\n'
        "data: [DONE]\n\n"
    )

    def stream_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["stream"] is True
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=sse_payload.encode("utf-8"),
        )

    deltas: list[str] = []

    async def collect(piece: str) -> None:
        deltas.append(piece)

    async with httpx.AsyncClient(transport=httpx.MockTransport(stream_handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        res = await client.stream_complete("sys", "usr", tier="strong", on_delta=collect)
        assert deltas == ["첫 번째 ", "토큰 해설입니다."]
        assert res.content == "첫 번째 토큰 해설입니다."
        assert res.prompt_tokens == 120
        assert res.completion_tokens == 35
        assert res.latency_ms >= 0

    # Fallback check when gateway rejects stream=True with HTTP 400
    seen_stream_flags: list[bool] = []

    def fallback_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        is_stream = bool(body.get("stream", False))
        seen_stream_flags.append(is_stream)
        if is_stream:
            return httpx.Response(400, json={"error": "stream unsupported"})
        return httpx.Response(200, json=_ok_json("폴백 완성 응답", model="gpt-5.5"))

    fallback_deltas: list[str] = []

    async def collect_fallback(piece: str) -> None:
        fallback_deltas.append(piece)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fallback_handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        res_fb = await client.stream_complete(
            "sys", "usr", tier="strong", on_delta=collect_fallback
        )
        assert seen_stream_flags == [True, False]
        assert res_fb.content == "폴백 완성 응답"
        assert fallback_deltas == ["폴백 완성 응답"]


async def test_stream_complete_recovers_from_http_200_empty_sse_and_caches_fallback() -> None:
    calls: list[bool] = []

    def empty_sse_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        is_stream = bool(body.get("stream", False))
        calls.append(is_stream)
        if is_stream:
            # Simulates a reasoning-model proxy returning HTTP 200 with inline error / empty SSE
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=b'data: {"error":{"message":"stream unsupported for reasoning"}}\n\n',
            )
        return httpx.Response(200, json=_ok_json("복구된 트레이드오프 해설", model="gpt-5.5"))

    deltas_1: list[str] = []
    deltas_2: list[str] = []

    async def collect_1(piece: str) -> None:
        deltas_1.append(piece)

    async def collect_2(piece: str) -> None:
        deltas_2.append(piece)

    async with httpx.AsyncClient(transport=httpx.MockTransport(empty_sse_handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        r1 = await client.stream_complete("sys", "usr1", tier="strong", on_delta=collect_1)
        assert r1.content == "복구된 트레이드오프 해설"
        assert r1.prompt_tokens == 100
        assert r1.completion_tokens == 40
        assert deltas_1 == ["복구된 트레이드오프 해설"]
        assert calls == [True, False]

        # 2nd call skips broken stream probe directly and uses non-streaming fallback
        r2 = await client.stream_complete("sys", "usr2", tier="strong", on_delta=collect_2)
        assert r2.content == "복구된 트레이드오프 해설"
        assert deltas_2 == ["복구된 트레이드오프 해설"]
        assert calls == [True, False, False]


async def test_stream_complete_rejects_midstream_error_and_abrupt_eof_and_retries_429() -> None:
    # 1) Mid-stream inline error chunk after emitting partial text MUST raise (never save as stop)
    mid_err_sse = (
        'data: {"model":"gpt-5.4-mini","choices":[{"delta":{"content":"부분 텍스트"},'
        '"finish_reason":null}]}\n\n'
        'data: {"error":{"message":"upstream reset mid-stream"}}\n\n'
    )

    def mid_err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=mid_err_sse.encode("utf-8"),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(mid_err_handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        with pytest.raises(LLMClientError):
            await client.stream_complete("sys", "usr", tier="light")

    # 2) Abrupt clean EOF mid-stream (neither [DONE] nor finish_reason) MUST raise
    eof_sse = (
        'data: {"model":"gpt-5.4-mini","choices":[{"delta":{"content":"잘린 문장"},'
        '"finish_reason":null}]}\n\n'
    )

    def eof_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=eof_sse.encode("utf-8"),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(eof_handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        with pytest.raises(LLMClientError):
            await client.stream_complete("sys", "usr", tier="light")

    # 3) Transient HTTP 429 before any delta falls back to complete() WITHOUT poisoning stream cache
    seen_flags: list[bool] = []

    def transient_429_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        is_stream = bool(body.get("stream", False))
        seen_flags.append(is_stream)
        if len(seen_flags) == 1:
            return httpx.Response(429, json={"error": "rate_limit_exceeded"})
        if is_stream:
            ok_sse = (
                'data: {"model":"gpt-5.4-mini","choices":[{"delta":{"content":"정상 스트림"},'
                '"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=ok_sse.encode("utf-8"),
            )
        return httpx.Response(200, json=_ok_json("429 폴백 응답"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(transient_429_handler)) as http:
        client = OpenAICompatibleLLMClient(
            base_url="https://example.test/v1",
            api_key="k",
            backoff_seconds=(0.0,),
            http_client=http,
        )
        r_fb = await client.stream_complete("sys", "usr1", tier="light")
        assert r_fb.content == "429 폴백 응답"
        # Next call MUST still attempt streaming (not permanently disabled by transient 429)
        r_ok = await client.stream_complete("sys", "usr2", tier="light")
        assert r_ok.content == "정상 스트림"
        assert seen_flags == [True, False, True]
