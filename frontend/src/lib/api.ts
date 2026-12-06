/** Typed REST and SSE client with SameSite=Lax cookie compatibility and URL XSS guards. */

import type {
  ApiTokenSummary,
  AuthSessionResponse,
  ConceptHistoryResponse,
  CreatedApiTokenResponse,
  CuratedSampleDiff,
  CurrentUser,
  IngestResponse,
  MasteryOverview,
  MasteryStatus,
  QueueItemDetail,
  QueueItemSummary,
  QueueListResponse,
  SessionMetricsResponse,
  SessionState,
  StudySSEEvent,
  StudyTurnItem,
  UserUsageMetricsResponse,
  WebIngestPayload,
} from "./types";

export class DTClientError extends Error {
  public readonly status: number;
  public readonly retryAfterSeconds: number | null;

  constructor(status: number, message: string, retryAfterSeconds: number | null = null) {
    super(message);
    this.name = "DTClientError";
    this.status = status;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

export function resolveApiBaseUrl(): string {
  const configured = process.env.NEXT_PUBLIC_API_URL?.trim();
  if (configured === "same-origin" || configured === "/") {
    return "";
  }
  if (configured) {
    return configured.replace(/\/+$/, "");
  }
  if (typeof window !== "undefined") {
    const host = window.location.hostname || "localhost";
    return `http://${host}:8000`;
  }
  return "http://localhost:8000";
}

/** Reject javascript:, data:, or non-http(s) URLs before rendering citation anchor hrefs. */
export function isSafeHttpUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === "https:" || parsed.protocol === "http:";
  } catch {
    return false;
  }
}

async function parseErrorResponse(resp: Response): Promise<DTClientError> {
  const retryHeader = resp.headers.get("retry-after");
  const retrySeconds = retryHeader ? Number.parseInt(retryHeader, 10) : null;
  const safeRetry =
    retrySeconds !== null && Number.isFinite(retrySeconds) ? retrySeconds : null;

  let detail = `HTTP ${resp.status} 오류가 발생했습니다.`;
  try {
    const body = (await resp.json()) as { detail?: unknown };
    if (typeof body.detail === "string" && body.detail.trim()) {
      detail = body.detail;
    }
  } catch {
    // Keep generic HTTP error detail
  }
  return new DTClientError(resp.status, detail, safeRetry);
}

async function requestJson<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const resp = await fetch(`${resolveApiBaseUrl()}${path}`, {
    ...init,
    headers,
    credentials: "include",
    cache: "no-store",
  });

  if (!resp.ok) {
    throw await parseErrorResponse(resp);
  }
  return (await resp.json()) as T;
}

export async function getCurrentUser(): Promise<CurrentUser | null> {
  try {
    return await requestJson<CurrentUser>("/api/v1/me");
  } catch (err) {
    if (err instanceof DTClientError && err.status === 401) {
      return null;
    }
    throw err;
  }
}

export async function startDemoSession(): Promise<AuthSessionResponse> {
  return requestJson<AuthSessionResponse>("/api/v1/auth/demo", {
    method: "POST",
  });
}

export async function loginWithPassword(
  email: string,
  password: string,
): Promise<AuthSessionResponse> {
  return requestJson<AuthSessionResponse>("/api/v1/auth/login", {
    method: "POST",
    body: JSON.stringify({ email, password }),
  });
}

export async function loginWithApiToken(apiToken: string): Promise<AuthSessionResponse> {
  return requestJson<AuthSessionResponse>("/api/v1/auth/token-login", {
    method: "POST",
    body: JSON.stringify({ api_token: apiToken }),
  });
}

export async function logoutSession(): Promise<void> {
  await requestJson<{ status: string }>("/api/v1/auth/logout", {
    method: "POST",
  });
}

export async function listCuratedSamples(): Promise<CuratedSampleDiff[]> {
  return requestJson<CuratedSampleDiff[]>("/api/v1/ingest/samples");
}

export async function ingestWebInput(payload: WebIngestPayload): Promise<IngestResponse> {
  return requestJson<IngestResponse>("/api/v1/ingest/web", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function listQueue(
  statusFilter: "pending" | "in_progress" | "completed" | "skipped" | "all" = "pending",
  limit = 20,
): Promise<QueueListResponse> {
  const params = new URLSearchParams({
    status: statusFilter,
    limit: String(limit),
  });
  return requestJson<QueueListResponse>(`/api/v1/queue?${params.toString()}`);
}

export async function getQueueItemDetail(itemId: string): Promise<QueueItemDetail> {
  return requestJson<QueueItemDetail>(`/api/v1/queue/${encodeURIComponent(itemId)}`);
}

export async function skipQueueItem(itemId: string): Promise<QueueItemSummary> {
  return requestJson<QueueItemSummary>(`/api/v1/queue/${encodeURIComponent(itemId)}/skip`, {
    method: "POST",
  });
}

export async function restoreQueueItem(itemId: string): Promise<QueueItemSummary> {
  return requestJson<QueueItemSummary>(`/api/v1/queue/${encodeURIComponent(itemId)}/restore`, {
    method: "POST",
  });
}

export async function listApiTokens(): Promise<ApiTokenSummary[]> {
  return requestJson<ApiTokenSummary[]>("/api/v1/auth/tokens");
}

export async function createApiToken(
  name: string,
  expiresInDays?: number | null,
): Promise<CreatedApiTokenResponse> {
  return requestJson<CreatedApiTokenResponse>("/api/v1/auth/tokens", {
    method: "POST",
    body: JSON.stringify({
      name,
      ...(expiresInDays !== undefined && expiresInDays !== null
        ? { expires_in_days: expiresInDays }
        : {}),
    }),
  });
}

export async function revokeApiToken(tokenId: string): Promise<ApiTokenSummary> {
  return requestJson<ApiTokenSummary>(`/api/v1/auth/tokens/${encodeURIComponent(tokenId)}`, {
    method: "DELETE",
  });
}

export async function getSessionMetrics(sessionId: string): Promise<SessionMetricsResponse> {
  return requestJson<SessionMetricsResponse>(
    `/api/v1/metrics/sessions/${encodeURIComponent(sessionId)}`,
  );
}

export async function getUserUsageMetrics(days = 30): Promise<UserUsageMetricsResponse> {
  const params = new URLSearchParams({ days: String(days) });
  return requestJson<UserUsageMetricsResponse>(`/api/v1/metrics/usage?${params.toString()}`);
}

export async function getMasteryOverview(
  domain?: string,
  statusFilter?: MasteryStatus,
): Promise<MasteryOverview> {
  const params = new URLSearchParams();
  if (domain) {
    params.set("domain", domain);
  }
  if (statusFilter) {
    params.set("status", statusFilter);
  }
  const qs = params.toString();
  return requestJson<MasteryOverview>(`/api/v1/mastery${qs ? `?${qs}` : ""}`);
}

export async function getConceptHistory(conceptId: string): Promise<ConceptHistoryResponse> {
  return requestJson<ConceptHistoryResponse>(
    `/api/v1/mastery/${encodeURIComponent(conceptId)}/history`,
  );
}

const inFlightSessionStarts = new Map<string, Promise<SessionState>>();

export async function startOrResumeStudySession(ingestedItemId: string): Promise<SessionState> {
  const existing = inFlightSessionStarts.get(ingestedItemId);
  if (existing) {
    return existing;
  }
  const promise = requestJson<SessionState>("/api/v1/sessions", {
    method: "POST",
    body: JSON.stringify({ ingested_item_id: ingestedItemId }),
  }).finally(() => {
    inFlightSessionStarts.delete(ingestedItemId);
  });
  inFlightSessionStarts.set(ingestedItemId, promise);
  return promise;
}

export async function getStudySession(sessionId: string): Promise<SessionState> {
  return requestJson<SessionState>(`/api/v1/sessions/${encodeURIComponent(sessionId)}`);
}

export async function abandonStudySession(sessionId: string): Promise<SessionState> {
  return requestJson<SessionState>(`/api/v1/sessions/${encodeURIComponent(sessionId)}/abandon`, {
    method: "POST",
  });
}

function parseSseBlock(block: string): StudySSEEvent | null {
  let eventName = "";
  const dataLines: string[] = [];

  for (const rawLine of block.split("\n")) {
    const line = rawLine.replace(/\r$/, "");
    if (line.startsWith("event:")) {
      eventName = line.slice("event:".length).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice("data:".length).trim());
    }
  }

  if (!eventName || dataLines.length === 0) {
    return null;
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(dataLines.join("\n"));
  } catch {
    return null;
  }
  if (eventName === "stage") {
    return { event: "stage", data: parsed as { stage: string; message: string } };
  }
  if (eventName === "delta") {
    return {
      event: "delta",
      data: parsed as { turn_type: string; concept_id: string; chunk: string },
    };
  }
  if (eventName === "turn") {
    return { event: "turn", data: parsed as StudyTurnItem };
  }
  if (eventName === "session") {
    return { event: "session", data: parsed as SessionState };
  }
  if (eventName === "done") {
    return { event: "done", data: parsed as { status: string } };
  }
  if (eventName === "error") {
    return { event: "error", data: parsed as { status_code: number; detail: string } };
  }
  return null;
}

export type StreamStudyActionType = "answer" | "reveal" | "ask" | "tradeoff";

export async function* streamStudyAction(
  sessionId: string,
  action: StreamStudyActionType,
  text?: string,
  conceptId?: string,
  signal?: AbortSignal,
): AsyncGenerator<StudySSEEvent, void, void> {
  const encodedId = encodeURIComponent(sessionId);
  let path: string;
  let bodyPayload: Record<string, string> | undefined;

  if (action === "answer") {
    path = `/api/v1/sessions/${encodedId}/answer/stream`;
    bodyPayload = { answer: text ?? "" };
  } else if (action === "reveal") {
    path = `/api/v1/sessions/${encodedId}/reveal/stream`;
  } else if (action === "ask") {
    path = `/api/v1/sessions/${encodedId}/ask/stream`;
    bodyPayload = conceptId
      ? { question: text ?? "", concept_id: conceptId }
      : { question: text ?? "" };
  } else {
    path = `/api/v1/sessions/${encodedId}/tradeoff/stream`;
    bodyPayload = conceptId ? { concept_id: conceptId } : undefined;
  }

  const resp = await fetch(`${resolveApiBaseUrl()}${path}`, {
    method: "POST",
    credentials: "include",
    signal,
    headers: bodyPayload ? { "Content-Type": "application/json" } : undefined,
    body: bodyPayload ? JSON.stringify(bodyPayload) : undefined,
  });

  if (!resp.ok) {
    throw await parseErrorResponse(resp);
  }
  if (!resp.body) {
    throw new DTClientError(500, "SSE 응답 스트림을 읽을 수 없습니다.");
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let streamCompleted = false;

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        streamCompleted = true;
        break;
      }
      buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");

      let separatorIdx = buffer.indexOf("\n\n");
      while (separatorIdx !== -1) {
        const rawBlock = buffer.slice(0, separatorIdx).trim();
        buffer = buffer.slice(separatorIdx + 2);
        if (rawBlock) {
          const parsed = parseSseBlock(rawBlock);
          if (parsed !== null) {
            yield parsed;
          }
        }
        separatorIdx = buffer.indexOf("\n\n");
      }
    }

    const tail = buffer.trim();
    if (tail) {
      const parsed = parseSseBlock(tail);
      if (parsed !== null) {
        yield parsed;
      }
    }
  } finally {
    if (!streamCompleted) {
      await reader.cancel().catch(() => {});
    }
    reader.releaseLock();
  }
}
