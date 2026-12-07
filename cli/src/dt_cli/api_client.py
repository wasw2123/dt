"""Typed HTTP client for 03-deep_teaching backend REST API (zero Any)."""

import uuid
from datetime import datetime
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from dt_cli.config import CLIConfig
from dt_shared.schemas import (
    CodeIngestRequest,
    CommitIngestRequest,
    ExtractedConceptBrief,
    IngestResponse,
    MaskingReport,
)

MasteryStatus = Literal["unknown", "fail", "partial", "pass"]
TurnType = Literal[
    "brief_explain",
    "question",
    "user_answer",
    "grade_feedback",
    "deep_explain_code",
    "deep_explain_fundamental",
    "tradeoff_extra",
    "followup_qa",
]


class DTAPIError(RuntimeError):
    """Raised on HTTP or network errors communicating with the dt backend."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class QueueItemSummary(BaseModel):
    id: uuid.UUID
    source_type: str
    repo_name: str | None = None
    commit_sha: str | None = None
    commit_message: str | None = None
    user_note: str | None = None
    queue_status: str
    priority_score: int
    skip_reason: str | None = None
    extracted_concepts: list[ExtractedConceptBrief] = Field(default_factory=list)
    masking_report: MaskingReport
    created_at: datetime


class QueueItemDetail(QueueItemSummary):
    sanitized_diff: str = ""


class QueueListResponse(BaseModel):
    items: list[QueueItemSummary]
    pending_count: int
    skipped_count: int
    skipped_by_reason: dict[str, int] = Field(default_factory=dict)


class CitationRef(BaseModel):
    chunk_id: str
    source_name: str
    section_title: str
    source_url: str


class SessionConceptSummary(BaseModel):
    concept_id: uuid.UUID
    slug: str
    domain: str
    name: str
    current_status: MasteryStatus


class StudyTurnItem(BaseModel):
    id: uuid.UUID
    concept_id: uuid.UUID
    turn_index: int
    turn_type: TurnType
    drilldown_level: int
    content: str
    rubric_result: dict[str, object] | None = None
    citations: list[CitationRef] = Field(default_factory=list)
    token_usage: dict[str, object] | None = None
    created_at: datetime


class SessionState(BaseModel):
    session_id: uuid.UUID
    ingested_item_id: uuid.UUID
    status: Literal["active", "completed", "abandoned"]
    resumed: bool
    current_concept_index: int
    total_concepts: int
    target_concepts: list[SessionConceptSummary]
    current_question: str | None = None
    new_turns: list[StudyTurnItem] = Field(default_factory=list)
    turns: list[StudyTurnItem] = Field(default_factory=list)
    started_at: datetime
    completed_at: datetime | None = None


class DomainMasterySummary(BaseModel):
    domain: str
    total: int
    pass_count: int
    partial_count: int
    fail_count: int
    unknown_count: int
    regression_count: int
    review_due_count: int


class ConceptMasteryItem(BaseModel):
    concept_id: uuid.UUID
    slug: str
    domain: str
    name: str
    summary: str
    status: MasteryStatus
    pass_streak: int
    last_verified_at: datetime | None = None
    next_review_at: datetime | None = None
    regression_flagged: bool = False
    review_due: bool = False
    last_note: str | None = None
    recent_feedback_count: int = 0


class MasteryOverview(BaseModel):
    total_concepts: int
    pass_count: int
    partial_count: int
    fail_count: int
    unknown_count: int
    regression_alert_count: int
    review_due_count: int
    domains: list[DomainMasterySummary]
    weak_concepts: list[ConceptMasteryItem]
    alerts: list[ConceptMasteryItem]
    concepts: list[ConceptMasteryItem]


class CurrentUserProfile(BaseModel):
    id: str
    email: str | None = None
    auth_provider: str
    is_demo: bool = False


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


def _extract_error_detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict) and isinstance(body.get("detail"), str):
            return body["detail"]
    except ValueError:
        pass
    return f"HTTP {resp.status_code}"


class DTAPIClient:
    """Synchronous httpx client for local `dt` CLI commands."""

    def __init__(
        self,
        config: CLIConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._config = config
        self._token = config.require_token()
        self._client = httpx.Client(
            base_url=config.api_url,
            timeout=httpx.Timeout(config.timeout_seconds),
            headers={
                "Authorization": f"Bearer {self._token}",
                "User-Agent": "dt-cli/0.1.0",
            },
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "DTAPIClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, object] | None = None,
        params: dict[str, str | int] | None = None,
    ) -> httpx.Response:
        try:
            resp = self._client.request(method, path, json=json_body, params=params)
        except httpx.ConnectError as exc:
            raise DTAPIError(
                f"백엔드 서버({self._config.api_url})에 연결할 수 없습니다. "
                "서버가 실행 중인지 확인하세요."
            ) from exc
        except httpx.TimeoutException as exc:
            raise DTAPIError(
                f"백엔드 서버 응답 시간이 초과되었습니다({self._config.timeout_seconds:.0f}초)."
            ) from exc
        except httpx.HTTPError as exc:
            raise DTAPIError(f"HTTP 요청 중 오류가 발생했습니다: {exc}") from exc

        if resp.status_code >= 400:
            detail = _extract_error_detail(resp)
            if resp.status_code == 401:
                raise DTAPIError(
                    "인증에 실패했습니다(401). DT_API_TOKEN 값을 확인하세요.",
                    status_code=401,
                )
            raise DTAPIError(
                f"API 오류({resp.status_code}): {detail}",
                status_code=resp.status_code,
            )
        return resp

    def ingest_commit(self, req: CommitIngestRequest) -> IngestResponse:
        resp = self._request("POST", "/api/v1/ingest/commit", json_body=req.model_dump(mode="json"))
        return IngestResponse.model_validate(resp.json())

    def ingest_code(self, req: CodeIngestRequest) -> IngestResponse:
        resp = self._request("POST", "/api/v1/ingest/code", json_body=req.model_dump(mode="json"))
        return IngestResponse.model_validate(resp.json())

    def list_queue(
        self,
        *,
        status_filter: Literal["pending", "in_progress", "completed", "skipped", "all"] = "pending",
        limit: int = 20,
    ) -> QueueListResponse:
        resp = self._request(
            "GET",
            "/api/v1/queue",
            params={"status": status_filter, "limit": limit},
        )
        return QueueListResponse.model_validate(resp.json())

    def get_queue_item_detail(self, ingested_item_id: uuid.UUID) -> QueueItemDetail:
        resp = self._request("GET", f"/api/v1/queue/{ingested_item_id}")
        return QueueItemDetail.model_validate(resp.json())

    def start_or_resume_session(self, ingested_item_id: uuid.UUID) -> SessionState:
        resp = self._request(
            "POST",
            "/api/v1/sessions",
            json_body={"ingested_item_id": str(ingested_item_id)},
        )
        return SessionState.model_validate(resp.json())

    def get_session(self, session_id: uuid.UUID) -> SessionState:
        resp = self._request("GET", f"/api/v1/sessions/{session_id}")
        return SessionState.model_validate(resp.json())

    def submit_answer(self, session_id: uuid.UUID, answer: str) -> SessionState:
        resp = self._request(
            "POST",
            f"/api/v1/sessions/{session_id}/answer",
            json_body={"answer": answer},
        )
        return SessionState.model_validate(resp.json())

    def request_reveal(self, session_id: uuid.UUID) -> SessionState:
        resp = self._request("POST", f"/api/v1/sessions/{session_id}/reveal")
        return SessionState.model_validate(resp.json())

    def get_mastery(
        self,
        *,
        domain: str | None = None,
        status_filter: MasteryStatus | None = None,
    ) -> MasteryOverview:
        params: dict[str, str | int] = {}
        if domain:
            params["domain"] = domain
        if status_filter:
            params["status"] = status_filter
        resp = self._request("GET", "/api/v1/mastery", params=params or None)
        return MasteryOverview.model_validate(resp.json())

    def get_me(self) -> CurrentUserProfile:
        resp = self._request("GET", "/api/v1/me")
        return CurrentUserProfile.model_validate(resp.json())

    def skip_queue_item(self, item_id: uuid.UUID) -> QueueItemSummary:
        resp = self._request("POST", f"/api/v1/queue/{item_id}/skip")
        return QueueItemSummary.model_validate(resp.json())

    def restore_queue_item(self, item_id: uuid.UUID) -> QueueItemSummary:
        resp = self._request("POST", f"/api/v1/queue/{item_id}/restore")
        return QueueItemSummary.model_validate(resp.json())

    def abandon_session(self, session_id: uuid.UUID) -> SessionState:
        resp = self._request("POST", f"/api/v1/sessions/{session_id}/abandon")
        return SessionState.model_validate(resp.json())

    def ask_followup(
        self,
        session_id: uuid.UUID,
        question: str,
        *,
        concept_id: uuid.UUID | None = None,
    ) -> SessionState:
        body: dict[str, object] = {"question": question}
        if concept_id is not None:
            body["concept_id"] = str(concept_id)
        resp = self._request("POST", f"/api/v1/sessions/{session_id}/ask", json_body=body)
        return SessionState.model_validate(resp.json())

    def request_tradeoff(
        self,
        session_id: uuid.UUID,
        *,
        concept_id: uuid.UUID | None = None,
    ) -> SessionState:
        body: dict[str, object] | None = (
            {"concept_id": str(concept_id)} if concept_id is not None else None
        )
        resp = self._request("POST", f"/api/v1/sessions/{session_id}/tradeoff", json_body=body)
        return SessionState.model_validate(resp.json())

    def get_usage_metrics(self, *, days: int = 30) -> UserUsageMetricsResponse:
        resp = self._request("GET", "/api/v1/metrics/usage", params={"days": days})
        return UserUsageMetricsResponse.model_validate(resp.json())

    def get_session_metrics(self, session_id: uuid.UUID) -> SessionMetricsResponse:
        resp = self._request("GET", f"/api/v1/metrics/sessions/{session_id}")
        return SessionMetricsResponse.model_validate(resp.json())
