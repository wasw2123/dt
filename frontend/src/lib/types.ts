/** Strictly typed API contracts mirroring FastAPI Pydantic models (zero `any`). */

export type MasteryStatus = "unknown" | "fail" | "partial" | "pass";

export type QueueStatus = "pending" | "in_progress" | "completed" | "skipped";

export type TurnType =
  | "brief_explain"
  | "question"
  | "user_answer"
  | "grade_feedback"
  | "deep_explain_code"
  | "deep_explain_fundamental"
  | "tradeoff_extra"
  | "followup_qa";

export interface DemoQuotaInfo {
  hourly_limit: number;
  hourly_remaining: number;
  daily_limit: number;
  daily_remaining: number;
}

export interface CurrentUser {
  id: string;
  email: string | null;
  auth_provider: string;
  external_sub: string | null;
  is_demo: boolean;
  expires_at: string | null;
  demo_quota?: DemoQuotaInfo | null;
}

export interface AuthSessionResponse {
  user_id: string;
  email: string | null;
  auth_provider: string;
  is_demo: boolean;
  expires_at: string | null;
  preview_session_id: string | null;
  ready_item_ids: string[];
}

export interface MaskingReport {
  original_file_count: number;
  kept_file_count: number;
  excluded_files: string[];
  dropped_by_file_limit: string[];
  dropped_by_line_limit?: string[];
  truncated_files?: string[];
  original_line_count: number;
  final_line_count: number;
  max_lines_limit?: number;
  truncated_lines: boolean;
  masked_secret_count: number;
}

export interface ExtractedConceptBrief {
  concept_id: string;
  slug: string;
  name: string;
  domain: string;
  mastery_status: MasteryStatus;
  regression_detected: boolean;
}

export interface FileContextSnippet {
  file_path: string;
  language: string;
  symbol_name: string | null;
  start_line: number;
  end_line: number;
  content: string;
}

export interface IngestResponse {
  ingested_item_id: string;
  already_ingested: boolean;
  queue_status: QueueStatus;
  priority_score: number;
  skip_reason: string | null;
  extracted_concepts: ExtractedConceptBrief[];
  masking_report: MaskingReport;
}

export interface CuratedSampleDiff {
  sample_id: string;
  title: string;
  domain: string;
  description: string;
  user_note: string;
  repo_name: string;
  diff_text: string;
}

export interface QueueItemSummary {
  id: string;
  source_type: string;
  repo_name: string | null;
  commit_sha: string | null;
  commit_message: string | null;
  user_note: string | null;
  queue_status: string;
  priority_score: number;
  skip_reason: string | null;
  extracted_concepts: ExtractedConceptBrief[];
  masking_report: MaskingReport;
  latest_session_id: string | null;
  created_at: string;
}

export interface QueueItemDetail extends QueueItemSummary {
  sanitized_diff: string;
  file_contexts: FileContextSnippet[];
}

export interface QueueListResponse {
  items: QueueItemSummary[];
  pending_count: number;
  skipped_count: number;
  skipped_by_reason: Record<string, number>;
}

export interface DomainMasterySummary {
  domain: string;
  total: number;
  pass_count: number;
  partial_count: number;
  fail_count: number;
  unknown_count: number;
  regression_count: number;
  review_due_count: number;
}

export interface ConceptMasteryItem {
  concept_id: string;
  slug: string;
  domain: string;
  name: string;
  summary: string;
  status: MasteryStatus;
  pass_streak: number;
  last_verified_at: string | null;
  next_review_at: string | null;
  regression_flagged: boolean;
  review_due: boolean;
  last_note: string | null;
  recent_feedback_count: number;
}

export interface MasteryOverview {
  total_concepts: number;
  pass_count: number;
  partial_count: number;
  fail_count: number;
  unknown_count: number;
  regression_alert_count: number;
  review_due_count: number;
  domains: DomainMasterySummary[];
  weak_concepts: ConceptMasteryItem[];
  alerts: ConceptMasteryItem[];
  concepts: ConceptMasteryItem[];
}

export interface CitationRef {
  chunk_id: string;
  source_name: string;
  section_title: string;
  source_url: string;
}

export interface RubricResultData {
  grade?: "pass" | "partial" | "fail";
  matched_points?: string[];
  missing_points?: string[];
  misconceptions?: string[];
  feedback_summary?: string;
  citations_unverified?: boolean;
  stripped_hallucinated_ids?: string[];
  question?: string;
}

export interface TokenUsageData {
  model?: string;
  prompt_tokens?: number;
  completion_tokens?: number;
  call_count?: number;
  latency_ms?: number;
}

export interface StudyTurnItem {
  id: string;
  concept_id: string;
  turn_index: number;
  turn_type: TurnType;
  drilldown_level: number;
  content: string;
  rubric_result: RubricResultData | null;
  citations: CitationRef[];
  token_usage: TokenUsageData | null;
  created_at: string;
}

export interface SessionConceptSummary {
  concept_id: string;
  slug: string;
  domain: string;
  name: string;
  current_status: MasteryStatus;
  code_evidence?: string;
}

export interface SessionState {
  session_id: string;
  ingested_item_id: string;
  status: "active" | "completed" | "abandoned";
  resumed: boolean;
  current_concept_index: number;
  total_concepts: number;
  target_concepts: SessionConceptSummary[];
  current_question: string | null;
  new_turns: StudyTurnItem[];
  turns: StudyTurnItem[];
  started_at: string;
  completed_at: string | null;
}

export interface ConceptCommitHistoryItem {
  ingested_item_id: string;
  source_type: string;
  repo_name: string | null;
  commit_sha: string | null;
  commit_message: string | null;
  user_note: string | null;
  queue_status: string;
  priority_score: number;
  created_at: string;
}

export interface ConceptTurnHistoryItem {
  turn_id: string;
  session_id: string;
  turn_type: string;
  drilldown_level: number;
  content: string;
  rubric_result: RubricResultData | null;
  citations: CitationRef[];
  created_at: string;
}

export interface ConceptHistoryResponse {
  concept: ConceptMasteryItem;
  prerequisites: string[];
  related_commits: ConceptCommitHistoryItem[];
  recent_turns: ConceptTurnHistoryItem[];
}

export interface WebIngestPayload {
  sample_id?: string;
  github_commit_url?: string;
  raw_text?: string;
  file_name?: string;
  user_note?: string;
}

export interface ApiTokenSummary {
  id: string;
  name: string;
  token_prefix: string;
  last_used_at: string | null;
  expires_at: string | null;
  revoked_at: string | null;
  created_at: string;
  is_current: boolean;
}

export interface CreatedApiTokenResponse extends ApiTokenSummary {
  api_token: string;
}

export interface TurnStageMetrics {
  turn_type: string;
  turn_count: number;
  llm_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  total_latency_ms: number;
  avg_latency_ms: number;
  estimated_usd: number;
}

export interface ModelUsageMetrics {
  model: string;
  llm_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  total_latency_ms: number;
  estimated_usd: number;
}

export interface SessionMetricsResponse {
  session_id: string;
  ingested_item_id: string;
  status: string;
  turn_count: number;
  llm_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  total_latency_ms: number;
  estimated_usd: number;
  by_stage: TurnStageMetrics[];
  by_model: ModelUsageMetrics[];
}

export interface UserUsageMetricsResponse {
  window_days: number;
  session_count: number;
  completed_session_count: number;
  turn_count: number;
  llm_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  total_latency_ms: number;
  estimated_usd: number;
  by_model: ModelUsageMetrics[];
}

export type StreamStageEvent = {
  event: "stage";
  data: { stage: string; message: string };
};

export type StreamDeltaEvent = {
  event: "delta";
  data: { turn_type: string; concept_id: string; chunk: string };
};

export type StreamTurnEvent = {
  event: "turn";
  data: StudyTurnItem;
};

export type StreamSessionEvent = {
  event: "session";
  data: SessionState;
};

export type StreamDoneEvent = {
  event: "done";
  data: { status: string };
};

export type StreamErrorEvent = {
  event: "error";
  data: { status_code: number; detail: string; request_id?: string | null };
};

export type StudySSEEvent =
  | StreamStageEvent
  | StreamDeltaEvent
  | StreamTurnEvent
  | StreamSessionEvent
  | StreamDoneEvent
  | StreamErrorEvent;
