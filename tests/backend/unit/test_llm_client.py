"""Unit tests for OpenAICompatibleLLMClient (tier routing, truncation, retries, fallback)."""

import json

import httpx
import pytest
from pydantic import BaseModel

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
