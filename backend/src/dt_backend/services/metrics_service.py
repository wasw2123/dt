"""Per-session and per-user LLM token, latency, and estimated cost aggregation service."""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dt_backend.models import StudySession, StudyTurn, User

# Reference USD per 1M tokens (input, output) for cost visibility; configurable by model prefix.
_MODEL_UNIT_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-5.4-mini": (0.40, 1.60),
    "gpt-5-mini": (0.40, 1.60),
    "gpt-5.5": (2.50, 10.00),
    "gpt-5": (2.50, 10.00),
}
_DEFAULT_PRICING_PER_1M: tuple[float, float] = (1.00, 4.00)


class MetricsNotFoundError(ValueError):
    """Raised when the requested session does not exist or belongs to another user."""


class TurnStageMetrics(BaseModel):
    turn_type: str
    turn_count: int
    llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    total_latency_ms: int
    avg_latency_ms: int
    estimated_usd: float


class ModelUsageMetrics(BaseModel):
    model: str
    llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    total_latency_ms: int
    estimated_usd: float


class SessionMetricsResponse(BaseModel):
    session_id: uuid.UUID
    ingested_item_id: uuid.UUID
    status: str
    turn_count: int
    llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    total_latency_ms: int
    estimated_usd: float
    by_stage: list[TurnStageMetrics] = Field(default_factory=list)
    by_model: list[ModelUsageMetrics] = Field(default_factory=list)


class UserUsageMetricsResponse(BaseModel):
    window_days: int
    session_count: int
    completed_session_count: int
    turn_count: int
    llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    total_latency_ms: int
    estimated_usd: float
    by_model: list[ModelUsageMetrics] = Field(default_factory=list)


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    """Estimate USD cost for a model call from prompt/completion token counts."""
    lowered = model.strip().lower()
    in_rate, out_rate = _DEFAULT_PRICING_PER_1M
    for prefix, rates in _MODEL_UNIT_PRICING_PER_1M.items():
        if lowered.startswith(prefix):
            in_rate, out_rate = rates
            break
    cost = (max(0, prompt_tokens) * in_rate + max(0, completion_tokens) * out_rate) / 1_000_000.0
    return round(cost, 6)


def _safe_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    return default


def _aggregate_turn_rows(
    turns: Sequence[StudyTurn],
) -> tuple[
    int,
    int,
    int,
    int,
    float,
    list[TurnStageMetrics],
    list[ModelUsageMetrics],
]:
    stage_acc: dict[str, list[int]] = {}
    stage_cost: dict[str, float] = {}
    model_acc: dict[str, list[int]] = {}
    model_cost: dict[str, float] = {}

    total_calls = 0
    total_prompt = 0
    total_completion = 0
    total_latency = 0
    total_cost = 0.0

    for turn in turns:
        usage = turn.token_usage
        if not isinstance(usage, dict):
            continue
        model = str(usage.get("model") or "unknown").strip() or "unknown"
        p_tok = _safe_int(usage.get("prompt_tokens"))
        c_tok = _safe_int(usage.get("completion_tokens"))
        calls = _safe_int(usage.get("call_count"), default=1)
        latency = _safe_int(usage.get("latency_ms"))
        cost = estimate_cost_usd(model, p_tok, c_tok)

        total_calls += calls
        total_prompt += p_tok
        total_completion += c_tok
        total_latency += latency
        total_cost += cost

        s_bucket = stage_acc.setdefault(turn.turn_type, [0, 0, 0, 0, 0])
        s_bucket[0] += 1  # turn_count
        s_bucket[1] += calls
        s_bucket[2] += p_tok
        s_bucket[3] += c_tok
        s_bucket[4] += latency
        stage_cost[turn.turn_type] = stage_cost.get(turn.turn_type, 0.0) + cost

        m_bucket = model_acc.setdefault(model, [0, 0, 0, 0])
        m_bucket[0] += calls
        m_bucket[1] += p_tok
        m_bucket[2] += c_tok
        m_bucket[3] += latency
        model_cost[model] = model_cost.get(model, 0.0) + cost

    by_stage = [
        TurnStageMetrics(
            turn_type=ttype,
            turn_count=vals[0],
            llm_calls=vals[1],
            prompt_tokens=vals[2],
            completion_tokens=vals[3],
            total_tokens=vals[2] + vals[3],
            total_latency_ms=vals[4],
            avg_latency_ms=int(vals[4] / vals[0]) if vals[0] > 0 else 0,
            estimated_usd=round(stage_cost[ttype], 6),
        )
        for ttype, vals in sorted(stage_acc.items())
    ]

    by_model = [
        ModelUsageMetrics(
            model=model_name,
            llm_calls=vals[0],
            prompt_tokens=vals[1],
            completion_tokens=vals[2],
            total_tokens=vals[1] + vals[2],
            total_latency_ms=vals[3],
            estimated_usd=round(model_cost[model_name], 6),
        )
        for model_name, vals in sorted(model_acc.items())
    ]

    return (
        total_calls,
        total_prompt,
        total_completion,
        total_latency,
        round(total_cost, 6),
        by_stage,
        by_model,
    )


async def get_session_metrics(
    db: AsyncSession,
    user: User,
    session_id: uuid.UUID,
) -> SessionMetricsResponse:
    """Return stage-by-stage and model-by-model LLM metrics for a user-owned study session."""
    session = await db.scalar(
        select(StudySession).where(
            StudySession.id == session_id,
            StudySession.user_id == user.id,
        )
    )
    if session is None:
        raise MetricsNotFoundError("해당 학습 세션을 찾을 수 없습니다.")

    turns = (
        await db.scalars(
            select(StudyTurn)
            .where(StudyTurn.session_id == session.id)
            .order_by(StudyTurn.turn_index.asc())
        )
    ).all()

    calls, p_tok, c_tok, latency, cost, by_stage, by_model = _aggregate_turn_rows(turns)
    return SessionMetricsResponse(
        session_id=session.id,
        ingested_item_id=session.ingested_item_id,
        status=session.status,
        turn_count=len(turns),
        llm_calls=calls,
        prompt_tokens=p_tok,
        completion_tokens=c_tok,
        total_tokens=p_tok + c_tok,
        total_latency_ms=latency,
        estimated_usd=cost,
        by_stage=by_stage,
        by_model=by_model,
    )


async def get_user_usage_metrics(
    db: AsyncSession,
    user: User,
    *,
    window_days: int = 30,
) -> UserUsageMetricsResponse:
    """Return strictly tenant-isolated LLM token, latency, and cost metrics for current user."""
    cutoff = datetime.now(UTC) - timedelta(days=window_days)
    sessions = (
        await db.scalars(
            select(StudySession).where(
                StudySession.user_id == user.id,
                StudySession.started_at >= cutoff,
            )
        )
    ).all()

    session_ids = [s.id for s in sessions]
    turns: list[StudyTurn] = []
    if session_ids:
        turns = list(
            (
                await db.scalars(
                    select(StudyTurn).where(StudyTurn.session_id.in_(session_ids))
                )
            ).all()
        )

    calls, p_tok, c_tok, latency, cost, _, by_model = _aggregate_turn_rows(turns)
    completed_count = sum(1 for s in sessions if s.status == "completed")
    return UserUsageMetricsResponse(
        window_days=window_days,
        session_count=len(sessions),
        completed_session_count=completed_count,
        turn_count=len(turns),
        llm_calls=calls,
        prompt_tokens=p_tok,
        completion_tokens=c_tok,
        total_tokens=p_tok + c_tok,
        total_latency_ms=latency,
        estimated_usd=cost,
        by_model=by_model,
    )
