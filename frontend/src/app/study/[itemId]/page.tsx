"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { DiffViewer } from "@/components/DiffViewer";
import { InlineMarkdown, MarkdownContent } from "@/components/MarkdownContent";
import { StatusBadge } from "@/components/StatusBadge";
import {
  abandonStudySession,
  DTClientError,
  getQueueItemDetail,
  getSessionMetrics,
  getStudySession,
  isSafeHttpUrl,
  startOrResumeStudySession,
  streamStudyAction,
} from "@/lib/api";
import type {
  QueueItemDetail,
  SessionMetricsResponse,
  SessionState,
  StudyTurnItem,
} from "@/lib/types";

const TURN_STYLE: Record<
  string,
  { title: string; cardClass: string; badgeClass: string }
> = {
  brief_explain: {
    title: "핵심 원리 요약",
    cardClass: "border-cyan-200 bg-cyan-50/40",
    badgeClass: "bg-cyan-100 text-cyan-900",
  },
  question: {
    title: "확인 질문",
    cardClass: "border-slate-300 bg-white",
    badgeClass: "bg-slate-900 text-white",
  },
  grade_feedback: {
    title: "채점 피드백",
    cardClass: "border-slate-200 bg-slate-50",
    badgeClass: "bg-slate-200 text-slate-800",
  },
  deep_explain_code: {
    title: "1차 심화 — 코드 맥락 상세 해설",
    cardClass: "border-amber-200 bg-amber-50/40",
    badgeClass: "bg-amber-100 text-amber-900",
  },
  deep_explain_fundamental: {
    title: "2차 심화 — 선행 기본기 원리 분해",
    cardClass: "border-rose-200 bg-rose-50/40",
    badgeClass: "bg-rose-100 text-rose-900",
  },
  tradeoff_extra: {
    title: "실무 트레이드오프 보충",
    cardClass: "border-sky-200 bg-sky-50/40",
    badgeClass: "bg-sky-100 text-sky-900",
  },
  followup_qa: {
    title: "자유 질문 · 답변 (/ask)",
    cardClass: "border-emerald-200 bg-emerald-50/40",
    badgeClass: "bg-emerald-100 text-emerald-900",
  },
};

function drilldownLabel(level: number): string {
  if (level === 0) {
    return "초기 단계";
  }
  if (level === 1) {
    return "1차 심화 후 보완";
  }
  return "2차 선행 원리 확인 (최종)";
}

export default function StudySessionPage() {
  const router = useRouter();
  const params = useParams<{ itemId: string }>();
  const itemId = typeof params.itemId === "string" ? params.itemId : "";

  const [item, setItem] = useState<QueueItemDetail | null>(null);
  const [session, setSession] = useState<SessionState | null>(null);
  const [sessionMetrics, setSessionMetrics] = useState<SessionMetricsResponse | null>(null);
  const [answer, setAnswer] = useState("");
  const [loadingInit, setLoadingInit] = useState(true);
  const [streamingStage, setStreamingStage] = useState<string | null>(null);
  const [streamingDraft, setStreamingDraft] = useState<{
    turn_type: string;
    concept_id: string;
    text: string;
  } | null>(null);
  const [confirmAbandon, setConfirmAbandon] = useState(false);
  const [abandoning, setAbandoning] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [rateLimitedInfo, setRateLimitedInfo] = useState<string | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const streamAbortRef = useRef<AbortController | null>(null);
  const prevTurnCountRef = useRef<number>(0);

  useEffect(() => {
    return () => {
      streamAbortRef.current?.abort();
    };
  }, []);

  const loadStudySession = useCallback(async (isCancelled: () => boolean) => {
    if (!itemId) {
      return;
    }
    setLoadingInit(true);
    setErrorMsg(null);
    setRateLimitedInfo(null);
    try {
      const detail = await getQueueItemDetail(itemId);
      if (isCancelled()) {
        return;
      }
      setItem(detail);

      if (detail.queue_status === "completed" && detail.latest_session_id) {
        const completed = await getStudySession(detail.latest_session_id);
        if (!isCancelled()) {
          setSession(completed);
        }
      } else {
        const active = await startOrResumeStudySession(detail.id);
        if (!isCancelled()) {
          setSession(active);
        }
      }
    } catch (err) {
      if (isCancelled()) {
        return;
      }
      if (err instanceof DTClientError && err.status === 429) {
        setRateLimitedInfo(err.message);
      } else if (err instanceof DTClientError) {
        setErrorMsg(err.message);
      } else {
        setErrorMsg("학습 세션을 불러오는 중 오류가 발생했습니다.");
      }
    } finally {
      if (!isCancelled()) {
        setLoadingInit(false);
      }
    }
  }, [itemId]);

  useEffect(() => {
    let cancelled = false;
    streamAbortRef.current?.abort();
    streamAbortRef.current = null;
    prevTurnCountRef.current = 0;
    setItem(null);
    setSession(null);
    setSessionMetrics(null);
    setConfirmAbandon(false);
    setAnswer("");
    setStreamingDraft(null);
    setStreamingStage(null);
    void loadStudySession(() => cancelled);
    return () => {
      cancelled = true;
      streamAbortRef.current?.abort();
    };
  }, [loadStudySession]);

  useEffect(() => {
    const curCount = session?.turns.length ?? 0;
    const grewAfterLoad = prevTurnCountRef.current > 0 && curCount > prevTurnCountRef.current;
    prevTurnCountRef.current = curCount;

    if (streamingStage !== null || streamingDraft !== null || grewAfterLoad) {
      bottomRef.current?.scrollIntoView({ behavior: "smooth" });
    }
  }, [session?.turns.length, streamingStage, streamingDraft?.text]);

  useEffect(() => {
    if (!session || session.status !== "completed") {
      setSessionMetrics(null);
      return;
    }
    let cancelled = false;
    getSessionMetrics(session.session_id)
      .then((metrics) => {
        if (!cancelled) {
          setSessionMetrics(metrics);
        }
      })
      .catch(() => {
        // Non-fatal observability panel error
      });
    return () => {
      cancelled = true;
    };
  }, [session?.session_id, session?.status, session?.turns.length]);

  async function handleAbandonSession() {
    if (!session || session.status !== "active" || abandoning) {
      return;
    }
    if (!confirmAbandon) {
      setConfirmAbandon(true);
      return;
    }
    setAbandoning(true);
    setErrorMsg(null);
    try {
      await abandonStudySession(session.session_id);
      router.push("/");
    } catch (err) {
      setErrorMsg(err instanceof DTClientError ? err.message : "세션 중단 처리에 실패했습니다.");
      setConfirmAbandon(false);
    } finally {
      setAbandoning(false);
    }
  }

  async function executeStreamAction(
    action: "answer" | "reveal" | "ask" | "tradeoff",
    text?: string,
    conceptId?: string,
  ) {
    if (!session || streamingStage) {
      return;
    }
    setErrorMsg(null);
    setRateLimitedInfo(null);
    setConfirmAbandon(false);
    setStreamingDraft(null);
    const initialLabels: Record<"answer" | "reveal" | "ask" | "tradeoff", string> = {
      answer: "답변 전송 중...",
      reveal: "심화 해설 요청 중...",
      ask: "자유 질문 답변 생성 중 (채점 미반영)...",
      tradeoff: "실무 트레이드오프 보충 생성 중...",
    };
    setStreamingStage(initialLabels[action]);

    let hadError = false;
    let receivedSession = false;
    streamAbortRef.current?.abort();
    const controller = new AbortController();
    streamAbortRef.current = controller;
    try {
      for await (const ev of streamStudyAction(
        session.session_id,
        action,
        text,
        conceptId,
        controller.signal,
      )) {
        if (ev.event === "stage") {
          setStreamingStage(ev.data.message);
        } else if (ev.event === "delta") {
          setStreamingDraft((prev) => {
            if (
              prev &&
              prev.turn_type === ev.data.turn_type &&
              prev.concept_id === ev.data.concept_id
            ) {
              return { ...prev, text: prev.text + ev.data.chunk };
            }
            return {
              turn_type: ev.data.turn_type,
              concept_id: ev.data.concept_id,
              text: ev.data.chunk,
            };
          });
        } else if (ev.event === "turn") {
          setStreamingDraft(null);
          setSession((prev) => {
            if (!prev) {
              return prev;
            }
            const exists = prev.turns.some((t) => t.id === ev.data.id);
            if (exists) {
              return prev;
            }
            return { ...prev, turns: [...prev.turns, ev.data] };
          });
        } else if (ev.event === "session") {
          receivedSession = true;
          setStreamingDraft(null);
          setSession(ev.data);
        } else if (ev.event === "error") {
          hadError = true;
          setStreamingDraft(null);
          setErrorMsg(ev.data.detail);
        }
      }
      if (!receivedSession && !hadError) {
        setErrorMsg("스트리밍 연결이 완료 전에 중단되었습니다. 입력 내용은 유지되었으니 다시 시도하세요.");
      } else if ((action === "answer" || action === "ask") && receivedSession && !hadError) {
        setAnswer("");
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        return;
      }
      if (err instanceof DTClientError && err.status === 429) {
        setRateLimitedInfo(err.message);
      } else if (err instanceof DTClientError) {
        setErrorMsg(err.message);
      } else {
        setErrorMsg("스트리밍 처리 중 통신 오류가 발생했습니다.");
      }
    } finally {
      if (streamAbortRef.current === controller) {
        streamAbortRef.current = null;
      }
      setStreamingDraft(null);
      setStreamingStage(null);
    }
  }

  function submitTextAsAnswerOrAsk(raw: string) {
    const cleaned = raw.trim();
    if (!cleaned) {
      return;
    }
    const askMatch = /^\/ask(?:\s+([\s\S]+))?$/i.exec(cleaned);
    if (askMatch) {
      const q = (askMatch[1] ?? "").trim();
      if (q) {
        void executeStreamAction("ask", q);
      }
      return;
    }
    void executeStreamAction("answer", cleaned);
  }

  function handleAnswerSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    submitTextAsAnswerOrAsk(answer);
  }

  function handleAskFollowup() {
    const raw = answer.trim();
    const askMatch = /^\/ask(?:\s+([\s\S]+))?$/i.exec(raw);
    const cleaned = askMatch ? (askMatch[1] ?? "").trim() : raw;
    if (!cleaned) {
      return;
    }
    void executeStreamAction("ask", cleaned);
  }

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      if (session?.status === "completed") {
        handleAskFollowup();
      } else {
        submitTextAsAnswerOrAsk(answer);
      }
    }
  }

  const conceptNameById: Record<string, string> = {};
  for (const c of session?.target_concepts ?? []) {
    conceptNameById[c.concept_id] = `${c.name} (${c.slug})`;
  }
  const activeConcept =
    session && session.target_concepts.length > 0
      ? (session.target_concepts[
          Math.min(session.current_concept_index, session.target_concepts.length - 1)
        ] ?? null)
      : null;

  const tradeoffConceptIds = new Set<string>(
    (session?.turns ?? [])
      .filter((t) => t.turn_type === "tradeoff_extra")
      .map((t) => t.concept_id),
  );

  function renderTurn(turn: StudyTurnItem) {
    if (turn.turn_type === "user_answer") {
      return (
        <div key={turn.id} className="flex justify-end">
          <div className="max-w-[85%] rounded-xl bg-slate-900 px-4 py-3 text-sm leading-6 text-white">
            <div className="mb-1 text-[11px] text-slate-300">내 답변</div>
            <p className="whitespace-pre-wrap">{turn.content}</p>
          </div>
        </div>
      );
    }

    const style = TURN_STYLE[turn.turn_type] ?? {
      title: turn.turn_type,
      cardClass: "border-slate-200 bg-white",
      badgeClass: "bg-slate-100 text-slate-800",
    };

    const conceptTitle = conceptNameById[turn.concept_id] ?? turn.concept_id.slice(0, 8);

    return (
      <article
        key={turn.id}
        className={`min-w-0 rounded-xl border p-4 text-sm leading-6 shadow-2xs ${style.cardClass}`}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <span className={`rounded px-2 py-0.5 text-xs font-semibold ${style.badgeClass}`}>
              {style.title}
            </span>
            {turn.turn_type === "question" && (
              <span className="rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 font-mono text-[11px] text-slate-600">
                {drilldownLabel(turn.drilldown_level)}
              </span>
            )}
            {turn.turn_type === "grade_feedback" && turn.rubric_result?.grade && (
              <StatusBadge status={turn.rubric_result.grade} />
            )}
          </div>
          <span className="font-mono text-[11px] text-slate-500">{conceptTitle}</span>
        </div>

        {turn.turn_type === "followup_qa" && turn.rubric_result?.question && (
          <div className="mt-3 rounded-lg border border-emerald-200 bg-white px-3 py-2 text-xs text-slate-800">
            <span className="font-semibold text-emerald-900">질문: </span>
            <InlineMarkdown
              content={turn.rubric_result.question}
              className="whitespace-pre-wrap break-words"
            />
          </div>
        )}

        <MarkdownContent content={turn.content} className="mt-3" />

        {turn.turn_type === "grade_feedback" &&
          turn.rubric_result?.grade === "pass" &&
          session &&
          session.status !== "abandoned" &&
          !tradeoffConceptIds.has(turn.concept_id) && (
            <div className="mt-3">
              <button
                type="button"
                disabled={streamingStage !== null}
                onClick={() => void executeStreamAction("tradeoff", undefined, turn.concept_id)}
                className="cursor-pointer rounded-md border border-sky-300 bg-sky-50 px-3 py-1.5 text-xs font-semibold text-sky-900 transition hover:bg-sky-100 disabled:cursor-not-allowed disabled:opacity-50"
              >
                실무 트레이드오프 더 보기
              </button>
            </div>
          )}

        {turn.turn_type === "grade_feedback" && turn.rubric_result && (
          <div className="mt-3 space-y-1.5 rounded-lg border border-slate-200 bg-white p-3 text-xs">
            {turn.rubric_result.matched_points && turn.rubric_result.matched_points.length > 0 && (
              <p className="break-words text-emerald-800">
                <span className="font-semibold">정확히 설명한 요소: </span>
                <InlineMarkdown content={turn.rubric_result.matched_points.join("; ")} />
              </p>
            )}
            {turn.rubric_result.missing_points && turn.rubric_result.missing_points.length > 0 && (
              <p className="break-words text-amber-800">
                <span className="font-semibold">누락된 요소: </span>
                <InlineMarkdown content={turn.rubric_result.missing_points.join("; ")} />
              </p>
            )}
            {turn.rubric_result.misconceptions && turn.rubric_result.misconceptions.length > 0 && (
              <p className="break-words text-rose-800">
                <span className="font-semibold">오개념: </span>
                <InlineMarkdown content={turn.rubric_result.misconceptions.join("; ")} />
              </p>
            )}
            {turn.rubric_result.citations_unverified && (
              <p className="font-medium text-amber-800">
                [출처 미검증] 검색된 공식 문서 청크와 일치하는 인용이 확인되지 않았습니다.
              </p>
            )}
          </div>
        )}

        {turn.citations.length > 0 && (
          <div className="mt-3 border-t border-slate-200/80 pt-2.5 text-xs">
            <div className="font-semibold text-slate-700">공식 문서 근거 (Citation)</div>
            <ul className="mt-1 space-y-1">
              {turn.citations.map((cite) => (
                <li key={`${turn.id}-${cite.chunk_id}`} className="flex items-center gap-1.5">
                  <span className="font-mono text-[10px] text-slate-400">
                    [{cite.chunk_id.slice(0, 8)}]
                  </span>
                  {isSafeHttpUrl(cite.source_url) ? (
                    <a
                      href={cite.source_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-sky-700 underline hover:text-sky-900"
                    >
                      {cite.source_name} — {cite.section_title}
                    </a>
                  ) : (
                    <span className="text-slate-600">
                      {cite.source_name} — {cite.section_title}
                    </span>
                  )}
                </li>
              ))}
            </ul>
          </div>
        )}

        {turn.token_usage?.model && (
          <div className="mt-2 text-right font-mono text-[10px] text-slate-400">
            {turn.token_usage.model} · in {turn.token_usage.prompt_tokens ?? 0} / out{" "}
            {turn.token_usage.completion_tokens ?? 0}
            {typeof turn.token_usage.latency_ms === "number" && turn.token_usage.latency_ms > 0
              ? ` · ${(turn.token_usage.latency_ms / 1000).toFixed(1)}s`
              : ""}
          </div>
        )}
      </article>
    );
  }

  return (
    <div className="flex min-h-screen flex-col overflow-x-clip bg-slate-50">
      <header className="sticky top-0 z-20 border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
          <div className="flex min-w-0 items-center gap-3">
            <Link
              href="/"
              className="shrink-0 rounded-lg border border-slate-300 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              ← 대시보드로 돌아가기
            </Link>
            <h1 className="min-w-0 truncate text-sm font-bold text-slate-900">
              {item?.user_note || item?.commit_message || "적응형 2단계 심화 학습 세션"}
            </h1>
          </div>

          {session && (
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className="font-mono text-slate-500">
                개념 진행 {Math.min(session.current_concept_index + (session.status === "active" ? 1 : 0), session.total_concepts)} / {session.total_concepts}
              </span>
              {session.target_concepts.map((c) => (
                <span
                  key={c.concept_id}
                  title={c.name}
                  className="inline-flex max-w-full items-center gap-1 rounded border border-slate-200 bg-slate-50 px-2 py-0.5 text-xs"
                >
                  <StatusBadge status={c.current_status} compact />
                  <span className="max-w-56 truncate text-slate-700 sm:max-w-xs">{c.name}</span>
                </span>
              ))}
              {session.status === "active" && (
                <div className="inline-flex items-center gap-1.5">
                  <button
                    type="button"
                    disabled={abandoning || streamingStage !== null}
                    onClick={() => void handleAbandonSession()}
                    title="세션을 포기해도 항목은 삭제되지 않고 대기열(pending)로 복원됩니다."
                    className={`cursor-pointer rounded-md border px-2.5 py-1 text-xs font-semibold transition disabled:opacity-50 ${
                      confirmAbandon
                        ? "border-rose-400 bg-rose-600 text-white hover:bg-rose-700"
                        : "border-slate-300 bg-white text-slate-600 hover:bg-slate-50"
                    }`}
                  >
                    {abandoning ? "중단 중..." : confirmAbandon ? "세션 포기 확인" : "세션 중단"}
                  </button>
                  {confirmAbandon && !abandoning && (
                    <button
                      type="button"
                      onClick={() => setConfirmAbandon(false)}
                      className="cursor-pointer rounded-md border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-600 hover:bg-slate-50"
                    >
                      취소
                    </button>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </header>

      <main className="mx-auto grid w-full max-w-7xl flex-1 gap-6 px-4 py-5 sm:px-6 lg:grid-cols-12">
        {/* Left Pane: Diff & AST Function Context Viewer */}
        <div className="min-w-0 lg:col-span-5 lg:self-start lg:sticky lg:top-20">
          {item ? (
            <DiffViewer
              item={item}
              activeConceptName={activeConcept?.name ?? null}
              activeCodeEvidence={activeConcept?.code_evidence ?? null}
            />
          ) : (
            <div className="rounded-xl border border-slate-200 bg-white p-6 text-sm text-slate-500">
              {loadingInit ? "코드 변경 내역을 불러오는 중..." : "항목 정보를 찾을 수 없습니다."}
            </div>
          )}
        </div>

        {/* Right Pane: SSE Adaptive Study Session */}
        <section className="flex min-w-0 flex-col rounded-xl border border-slate-200 bg-white shadow-2xs lg:col-span-7">
          <div className="min-w-0 flex-1 space-y-4 overflow-y-auto p-4 sm:p-5">
            {loadingInit && (
              <div className="rounded-lg border border-slate-200 bg-slate-50 p-6 text-center text-sm text-slate-600">
                하이브리드 RAG 공식 문서 검색 및 학습 세션을 준비하고 있습니다...
              </div>
            )}

            {rateLimitedInfo && (
              <div
                role="alert"
                className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-sm text-amber-900"
              >
                <p className="font-semibold">데모 호출 한도 도달 (429 Too Many Requests)</p>
                <p className="mt-1 text-xs leading-5">{rateLimitedInfo}</p>
                <Link
                  href="/"
                  className="mt-3 inline-block rounded-md bg-amber-900 px-3 py-1.5 text-xs font-semibold text-white hover:bg-amber-800"
                >
                  대시보드에서 완료된 샘플 미리보기 보기
                </Link>
              </div>
            )}

            {errorMsg && (
              <div
                role="alert"
                className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800"
              >
                {errorMsg}
              </div>
            )}

            {session?.resumed && session.status === "active" && (
              <div className="rounded-lg border border-sky-200 bg-sky-50 px-4 py-2 text-xs text-sky-900">
                PostgreSQL LangGraph 체크포인트에서 직전 질문 상태를 복원했습니다.
              </div>
            )}

            {session?.turns.map((turn) => renderTurn(turn))}

            {streamingDraft && (
              <article className="rounded-xl border border-sky-200 bg-sky-50/40 p-4 text-sm leading-6 shadow-2xs">
                <div className="flex items-center justify-between gap-2">
                  <span className="rounded bg-sky-100 px-2 py-0.5 text-xs font-semibold text-sky-900">
                    {TURN_STYLE[streamingDraft.turn_type]?.title ?? streamingDraft.turn_type} (실시간
                    생성 중)
                  </span>
                  <span className="inline-block h-2 w-2 animate-pulse rounded-full bg-sky-600" />
                </div>
                <MarkdownContent content={streamingDraft.text} className="mt-3" />
              </article>
            )}

            {streamingStage && (
              <div className="flex items-center gap-2 rounded-lg border border-slate-200 bg-slate-50 px-4 py-3 text-xs font-medium text-slate-700">
                <span className="inline-block h-2 w-2 animate-pulse rounded-full bg-slate-900" />
                <span>{streamingStage}</span>
              </div>
            )}

            {session?.status === "completed" && (
              <div className="rounded-xl border border-emerald-200 bg-emerald-50 p-4 text-sm text-emerald-950">
                <div className="font-bold">학습 세션이 완료되었습니다.</div>
                <p className="mt-1 text-xs text-emerald-800">
                  각 개념의 이해도 상태와 간격 반복 복습 주기가 DB에 반영되었습니다.
                </p>
                <div className="mt-3 flex flex-wrap gap-2">
                  {session.target_concepts.map((c) => (
                    <span
                      key={c.concept_id}
                      className="inline-flex items-center gap-1.5 rounded border border-emerald-200 bg-white px-2.5 py-1 text-xs"
                    >
                      <StatusBadge status={c.current_status} />
                      <span className="font-medium text-slate-900">{c.name}</span>
                      {!tradeoffConceptIds.has(c.concept_id) && (
                        <button
                          type="button"
                          disabled={streamingStage !== null}
                          onClick={() =>
                            void executeStreamAction("tradeoff", undefined, c.concept_id)
                          }
                          className="ml-1 cursor-pointer rounded border border-sky-200 bg-sky-50 px-1.5 py-0.5 text-[10px] font-semibold text-sky-900 hover:bg-sky-100 disabled:opacity-50"
                        >
                          트레이드오프+
                        </button>
                      )}
                    </span>
                  ))}
                </div>
                {sessionMetrics && sessionMetrics.llm_calls > 0 ? (
                  <div className="mt-3 rounded-lg border border-emerald-200/80 bg-white p-3 text-xs text-slate-700">
                    <div className="flex flex-wrap items-center justify-between gap-2 font-mono text-[11px]">
                      <span className="font-semibold text-slate-900">세션 관측성 요약</span>
                      <span>
                        호출 {sessionMetrics.llm_calls}회 · 총{" "}
                        {sessionMetrics.total_tokens.toLocaleString()} tok ·{" "}
                        {(sessionMetrics.total_latency_ms / 1000).toFixed(1)}s · 추정 $
                        {sessionMetrics.estimated_usd.toFixed(4)}
                      </span>
                    </div>
                    {sessionMetrics.by_stage.length > 0 && (
                      <div className="mt-2 flex flex-wrap gap-1.5 font-mono text-[10px] text-slate-600">
                        {sessionMetrics.by_stage.map((st) => (
                          <span
                            key={st.turn_type}
                            className="rounded border border-slate-200 bg-slate-50 px-2 py-0.5"
                          >
                            {TURN_STYLE[st.turn_type]?.title ?? st.turn_type}: {st.total_tokens} tok
                            {" · "}
                            {(st.avg_latency_ms / 1000).toFixed(1)}s
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                ) : (
                  sessionMetrics && (
                    <p className="mt-3 font-mono text-[11px] text-emerald-800">
                      사전 생성된 미리보기 세션 (실시간 LLM 호출 0회)
                    </p>
                  )
                )}
                <div className="mt-4">
                  <Link
                    href="/"
                    className="inline-block rounded-lg bg-slate-900 px-4 py-2 text-xs font-semibold text-white hover:bg-slate-800"
                  >
                    대시보드에서 갱신된 이해도 확인하기
                  </Link>
                </div>
              </div>
            )}

            <div ref={bottomRef} />
          </div>

          {session && (session.status === "active" || session.status === "completed") && (
            <form
              onSubmit={
                session.status === "completed"
                  ? (e) => {
                      e.preventDefault();
                      handleAskFollowup();
                    }
                  : handleAnswerSubmit
              }
              className="border-t border-slate-200 bg-slate-50/70 p-4"
            >
              <label htmlFor="study-answer" className="block text-xs font-semibold text-slate-700">
                {session.status === "completed" ? (
                  <>
                    추가 자유 질문 (
                    <code className="rounded bg-slate-200/70 px-1 py-0.5 font-mono text-[11px]">
                      /ask
                    </code>{" "}
                    — 이해도·채점 변경 없음, Cmd/Ctrl + Enter)
                  </>
                ) : (
                  <>
                    답변 또는 자유 질문 입력 (Cmd/Ctrl + Enter로 제출,{" "}
                    <code className="rounded bg-slate-200/70 px-1 py-0.5 font-mono text-[11px]">
                      /ask
                    </code>{" "}
                    접두사는 채점 없이 질문)
                  </>
                )}
              </label>
              <textarea
                id="study-answer"
                rows={session.status === "completed" ? 2 : 4}
                disabled={streamingStage !== null}
                value={answer}
                onChange={(e) => setAnswer(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder={
                  session.status === "completed"
                    ? "완료된 코드·개념에 대해 추가로 궁금한 점을 질문해 보세요."
                    : "핵심 동작 원리, 예외 조건, 트레이드오프를 본인 말로 직접 설명해 보세요. 궁금한 점은 '질문하기 (/ask)'로 채점 없이 물어볼 수 있습니다."
                }
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white p-3 text-sm text-slate-900 focus:border-slate-900 focus:outline-none disabled:bg-slate-100"
              />
              <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
                {session.status === "active" ? (
                  <button
                    type="button"
                    disabled={streamingStage !== null}
                    onClick={() => void executeStreamAction("reveal")}
                    className="cursor-pointer rounded-lg border border-amber-300 bg-amber-50 px-3.5 py-2 text-xs font-semibold text-amber-900 transition hover:bg-amber-100 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    모름 / 해설 먼저 보기 (/reveal)
                  </button>
                ) : (
                  <span className="text-[11px] text-slate-500">
                    세션이 완료되었습니다. 자유 질문은 이해도에 영향을 주지 않습니다.
                  </span>
                )}
                <div className="flex flex-wrap items-center gap-2">
                  <button
                    type="button"
                    disabled={streamingStage !== null || !answer.trim()}
                    onClick={handleAskFollowup}
                    className="cursor-pointer rounded-lg border border-emerald-300 bg-emerald-50 px-3.5 py-2 text-xs font-semibold text-emerald-900 transition hover:bg-emerald-100 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    질문하기 (/ask)
                  </button>
                  {session.status === "active" && (
                    <button
                      type="submit"
                      disabled={streamingStage !== null || !answer.trim()}
                      className="cursor-pointer rounded-lg bg-slate-900 px-5 py-2 text-xs font-semibold text-white transition hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      {streamingStage ? "처리 중..." : "답변 제출"}
                    </button>
                  )}
                </div>
              </div>
            </form>
          )}
        </section>
      </main>
    </div>
  );
}
