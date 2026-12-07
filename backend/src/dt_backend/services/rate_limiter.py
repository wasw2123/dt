"""Atomic Redis sliding-window rate limiter for isolated demo users and IPs."""

import time
import uuid
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import redis.asyncio as aioredis
from fastapi import Depends, HTTPException, Request, status

from dt_backend.core.auth import get_current_user
from dt_backend.core.config import Settings
from dt_backend.models import User

# Atomic Lua script for dual-window (hourly + daily) sliding-window sorted set check.
# Only records a hit if ALL checked keys are below their respective limits.
_SLIDING_WINDOW_LUA = """
local now_ms = tonumber(ARGV[1])
local member = ARGV[2]
local num_checks = tonumber(ARGV[3])

-- Pass 1: prune expired entries and check all limits atomically before mutating
for i = 1, num_checks do
    local key = KEYS[i]
    local window_ms = tonumber(ARGV[3 + (i - 1) * 2 + 1])
    local limit = tonumber(ARGV[3 + (i - 1) * 2 + 2])
    redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - window_ms)
    local count = redis.call('ZCARD', key)
    if count >= limit then
        local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
        local retry_ms = window_ms
        if oldest[2] then
            retry_ms = math.max(1000, window_ms - (now_ms - tonumber(oldest[2])))
        end
        return {0, math.ceil(retry_ms / 1000), 0, 0}
    end
end

-- Pass 2: all checks passed -> add member to every window and set TTL
local min_hour_rem = 999999
local min_day_rem = 999999
for i = 1, num_checks do
    local key = KEYS[i]
    local window_ms = tonumber(ARGV[3 + (i - 1) * 2 + 1])
    local limit = tonumber(ARGV[3 + (i - 1) * 2 + 2])
    redis.call('ZADD', key, now_ms, member)
    redis.call('PEXPIRE', key, window_ms + 5000)
    local new_count = redis.call('ZCARD', key)
    local rem = math.max(0, limit - new_count)
    if window_ms <= 3600000 then
        if rem < min_hour_rem then min_hour_rem = rem end
    else
        if rem < min_day_rem then min_day_rem = rem end
    end
end

return {1, 0, min_hour_rem, min_day_rem}
"""

_PEEK_WINDOW_LUA = """
local now_ms = tonumber(ARGV[1])
local num_checks = tonumber(ARGV[2])
local min_hour_rem = 999999
local min_day_rem = 999999

for i = 1, num_checks do
    local key = KEYS[i]
    local window_ms = tonumber(ARGV[2 + (i - 1) * 2 + 1])
    local limit = tonumber(ARGV[2 + (i - 1) * 2 + 2])
    local count = redis.call('ZCOUNT', key, '(' .. (now_ms - window_ms), '+inf')
    local rem = math.max(0, limit - count)
    if window_ms <= 3600000 then
        if rem < min_hour_rem then min_hour_rem = rem end
    else
        if rem < min_day_rem then min_day_rem = rem end
    end
end

return {min_hour_rem, min_day_rem}
"""


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    retry_after_seconds: int
    hourly_remaining: int
    daily_remaining: int


class DemoRateLimiter(Protocol):
    async def check_and_consume_llm(
        self,
        *,
        user_id: uuid.UUID,
        client_ip: str,
        hourly_limit: int,
        daily_limit: int,
    ) -> RateLimitDecision: ...

    async def check_and_consume_demo_create(
        self,
        *,
        client_ip: str,
        hourly_limit: int = 10,
    ) -> RateLimitDecision: ...

    async def check_and_consume_auth_attempt(
        self,
        *,
        client_ip: str,
        limit: int = 15,
        window_seconds: int = 900,
    ) -> RateLimitDecision: ...

    async def close(self) -> None: ...


@runtime_checkable
class QuotaPeekableRateLimiter(Protocol):
    async def peek_llm_quota(
        self,
        *,
        user_id: uuid.UUID,
        client_ip: str,
        hourly_limit: int,
        daily_limit: int,
    ) -> RateLimitDecision: ...


class RedisSlidingWindowRateLimiter:
    """Production sliding-window rate limiter backed by atomic Redis Lua script."""

    def __init__(self, redis_url: str, *, key_prefix: str = "dt:rl") -> None:
        self._redis = aioredis.from_url(redis_url, decode_responses=True)
        self._prefix = key_prefix

    async def check_and_consume_llm(
        self,
        *,
        user_id: uuid.UUID,
        client_ip: str,
        hourly_limit: int,
        daily_limit: int,
    ) -> RateLimitDecision:
        now_ms = int(time.time() * 1000)
        member = f"{now_ms}-{uuid.uuid4().hex[:12]}"
        hour_ms = 3_600_000
        day_ms = 86_400_000
        keys = [
            f"{self._prefix}:llm:u:{user_id}:1h",
            f"{self._prefix}:llm:u:{user_id}:24h",
            f"{self._prefix}:llm:ip:{client_ip}:1h",
            f"{self._prefix}:llm:ip:{client_ip}:24h",
        ]
        args: list[str | int] = [
            now_ms,
            member,
            4,
            hour_ms,
            hourly_limit,
            day_ms,
            daily_limit,
            hour_ms,
            hourly_limit,
            day_ms,
            daily_limit,
        ]
        raw = await self._redis.eval(_SLIDING_WINDOW_LUA, len(keys), *keys, *args)
        allowed = int(raw[0]) == 1
        return RateLimitDecision(
            allowed=allowed,
            retry_after_seconds=int(raw[1]),
            hourly_remaining=int(raw[2]),
            daily_remaining=int(raw[3]),
        )

    async def peek_llm_quota(
        self,
        *,
        user_id: uuid.UUID,
        client_ip: str,
        hourly_limit: int,
        daily_limit: int,
    ) -> RateLimitDecision:
        """Read current remaining hourly/daily demo quota without consuming a hit."""
        now_ms = int(time.time() * 1000)
        hour_ms = 3_600_000
        day_ms = 86_400_000
        keys = [
            f"{self._prefix}:llm:u:{user_id}:1h",
            f"{self._prefix}:llm:u:{user_id}:24h",
            f"{self._prefix}:llm:ip:{client_ip}:1h",
            f"{self._prefix}:llm:ip:{client_ip}:24h",
        ]
        args: list[int] = [
            now_ms,
            4,
            hour_ms,
            hourly_limit,
            day_ms,
            daily_limit,
            hour_ms,
            hourly_limit,
            day_ms,
            daily_limit,
        ]
        raw = await self._redis.eval(_PEEK_WINDOW_LUA, len(keys), *keys, *args)
        hour_rem = int(raw[0])
        day_rem = int(raw[1])
        return RateLimitDecision(
            allowed=hour_rem > 0 and day_rem > 0,
            retry_after_seconds=0,
            hourly_remaining=hour_rem,
            daily_remaining=day_rem,
        )

    async def check_and_consume_demo_create(
        self,
        *,
        client_ip: str,
        hourly_limit: int = 10,
    ) -> RateLimitDecision:
        now_ms = int(time.time() * 1000)
        member = f"{now_ms}-{uuid.uuid4().hex[:12]}"
        hour_ms = 3_600_000
        keys = [f"{self._prefix}:demo_create:ip:{client_ip}:1h"]
        args: list[str | int] = [now_ms, member, 1, hour_ms, hourly_limit]
        raw = await self._redis.eval(_SLIDING_WINDOW_LUA, 1, *keys, *args)
        allowed = int(raw[0]) == 1
        return RateLimitDecision(
            allowed=allowed,
            retry_after_seconds=int(raw[1]),
            hourly_remaining=int(raw[2]),
            daily_remaining=int(raw[2]),
        )

    async def check_and_consume_auth_attempt(
        self,
        *,
        client_ip: str,
        limit: int = 15,
        window_seconds: int = 900,
    ) -> RateLimitDecision:
        now_ms = int(time.time() * 1000)
        member = f"{now_ms}-{uuid.uuid4().hex[:12]}"
        window_ms = max(1, window_seconds) * 1000
        keys = [f"{self._prefix}:auth:ip:{client_ip}:{window_seconds}s"]
        args: list[str | int] = [now_ms, member, 1, window_ms, limit]
        raw = await self._redis.eval(_SLIDING_WINDOW_LUA, len(keys), *keys, *args)
        return RateLimitDecision(
            allowed=int(raw[0]) == 1,
            retry_after_seconds=int(raw[1]),
            hourly_remaining=int(raw[2]),
            daily_remaining=int(raw[2]),
        )

    async def ping(self) -> bool:
        try:
            return bool(await self._redis.ping())
        except Exception:
            return False

    async def close(self) -> None:
        await self._redis.aclose()


def extract_client_ip(request: Request) -> str:
    """Return direct peer IP (never trust spoofable X-Forwarded-For without trusted proxy)."""
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


async def enforce_demo_llm_rate_limit(
    request: Request,
    current_user: User = Depends(get_current_user),  # noqa: B008
) -> User:
    """FastAPI dependency enforcing hourly/daily LLM quota for demo sessions only."""
    if not current_user.is_demo:
        return current_user

    settings: Settings = request.app.state.settings
    limiter: DemoRateLimiter = request.app.state.rate_limiter
    client_ip = extract_client_ip(request)
    decision = await limiter.check_and_consume_llm(
        user_id=current_user.id,
        client_ip=client_ip,
        hourly_limit=settings.demo_rate_limit_per_hour,
        daily_limit=settings.demo_rate_limit_per_day,
    )
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                "비로그인 데모 호출 한도(시간당 "
                f"{settings.demo_rate_limit_per_hour}회, 일 "
                f"{settings.demo_rate_limit_per_day}회)를 초과했습니다. "
                "대시보드의 사전 생성 샘플 세션 미리보기를 이용해 주세요."
            ),
            headers={"Retry-After": str(max(1, decision.retry_after_seconds))},
        )
    return current_user
