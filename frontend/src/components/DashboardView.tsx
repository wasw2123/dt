"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import {
  DTClientError,
  getMasteryOverview,
  getUserUsageMetrics,
  listQueue,
  logoutSession,
  restoreQueueItem,
  skipQueueItem,
} from "@/lib/api";
import type {
  CurrentUser,
  MasteryOverview,
  MasteryStatus,
  QueueListResponse,
  UserUsageMetricsResponse,
} from "@/lib/types";
import { ConceptHistoryDrawer } from "./ConceptHistoryDrawer";
import { formatShortDate, formatSkipReason, StatusBadge } from "./StatusBadge";
import { TokenManagerModal } from "./TokenManagerModal";
import { WebIngestModal } from "./WebIngestModal";

interface DashboardViewProps {
  user: CurrentUser;
  onLoggedOut: () => void;
  onRefreshUser?: () => void;
}

export function DashboardView({ user, onLoggedOut, onRefreshUser }: DashboardViewProps) {
  const [queueTab, setQueueTab] = useState<"active" | "completed" | "skipped">("active");
  const [activeQueue, setActiveQueue] = useState<QueueListResponse | null>(null);
  const [completedQueue, setCompletedQueue] = useState<QueueListResponse | null>(null);
  const [skippedQueue, setSkippedQueue] = useState<QueueListResponse | null>(null);
  const [mastery, setMastery] = useState<MasteryOverview | null>(null);
  const [usageMetrics, setUsageMetrics] = useState<UserUsageMetricsResponse | null>(null);
  const [domainFilter, setDomainFilter] = useState<string>("all");
  const [statusFilter, setStatusFilter] = useState<MasteryStatus | "all">("all");
  const [selectedConceptId, setSelectedConceptId] = useState<string | null>(null);
  const [ingestOpen, setIngestOpen] = useState(false);
  const [tokensOpen, setTokensOpen] = useState(false);
  const [mutatingItemId, setMutatingItemId] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const loadDashboard = useCallback(async () => {
    setLoading(true);
    setErrorMsg(null);
    try {
      const [pendingRes, inProgRes, completedRes, skippedRes, masteryRes, usageRes] =
        await Promise.all([
          listQueue("pending", 30),
          listQueue("in_progress", 20),
          listQueue("completed", 15),
          listQueue("skipped", 20),
          getMasteryOverview(),
          getUserUsageMetrics(30).catch(() => null),
        ]);

      // Merge in_progress + pending sorted by priority_score DESC
      const mergedActive = [...inProgRes.items, ...pendingRes.items].sort(
        (a, b) => b.priority_score - a.priority_score,
      );
      setActiveQueue({
        items: mergedActive,
        pending_count: pendingRes.pending_count,
        skipped_count: pendingRes.skipped_count,
        skipped_by_reason: pendingRes.skipped_by_reason,
      });
      setCompletedQueue(completedRes);
      setSkippedQueue(skippedRes);
      setMastery(masteryRes);
      setUsageMetrics(usageRes);
    } catch (err) {
      setErrorMsg(
        err instanceof DTClientError
          ? err.message
          : "대시보드 데이터를 불러오는 중 오류가 발생했습니다.",
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadDashboard();
  }, [loadDashboard]);

  async function handleLogout() {
    try {
      await logoutSession();
    } finally {
      onLoggedOut();
    }
  }

  async function handleSkipItem(itemId: string) {
    setMutatingItemId(itemId);
    setErrorMsg(null);
    try {
      await skipQueueItem(itemId);
      await loadDashboard();
    } catch (err) {
      setErrorMsg(err instanceof DTClientError ? err.message : "항목을 스킵하지 못했습니다.");
    } finally {
      setMutatingItemId(null);
    }
  }

  async function handleRestoreItem(itemId: string) {
    setMutatingItemId(itemId);
    setErrorMsg(null);
    try {
      await restoreQueueItem(itemId);
      await loadDashboard();
    } catch (err) {
      setErrorMsg(err instanceof DTClientError ? err.message : "항목을 복원하지 못했습니다.");
    } finally {
      setMutatingItemId(null);
    }
  }

  const displayedQueueItems =
    queueTab === "active"
      ? (activeQueue?.items ?? [])
      : queueTab === "completed"
        ? (completedQueue?.items ?? [])
        : (skippedQueue?.items ?? []);

  const filteredConcepts = (mastery?.concepts ?? []).filter((c) => {
    if (domainFilter !== "all" && c.domain !== domainFilter) {
      return false;
    }
    if (statusFilter !== "all" && c.status !== statusFilter) {
      return false;
    }
    return true;
  });

  const previewCompletedItem = completedQueue?.items[0] ?? null;

  const handleCloseDrawer = useCallback(() => setSelectedConceptId(null), []);
  const handleCloseIngest = useCallback(() => setIngestOpen(false), []);
  const handleCloseTokens = useCallback(() => setTokensOpen(false), []);
  const handleIngested = useCallback(() => {
    void loadDashboard();
    if (user.is_demo) {
      onRefreshUser?.();
    }
  }, [loadDashboard, onRefreshUser, user.is_demo]);

  return (
    <div className="min-h-screen bg-slate-50">
      <header className="sticky top-0 z-30 border-b border-slate-200 bg-white/95 backdrop-blur">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-2.5 px-4 py-3 sm:px-6 sm:py-3.5">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-mono text-sm font-bold tracking-tight text-slate-900">
              03-deep_teaching
            </span>
            {user.is_demo ? (
              <>
                <span className="rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-0.5 text-xs font-medium text-emerald-800">
                  비로그인 데모 (격리 세션 · 만료 {formatShortDate(user.expires_at)})
                </span>
                {user.demo_quota && (
                  <span
                    title="비로그인 데모 계정의 슬라이딩 윈도우 LLM 호출 잔여 한도"
                    className="rounded-full border border-slate-200 bg-slate-50 px-2.5 py-0.5 font-mono text-[11px] text-slate-700"
                  >
                    LLM 한도 시간당 {user.demo_quota.hourly_remaining}/
                    {user.demo_quota.hourly_limit} · 일 {user.demo_quota.daily_remaining}/
                    {user.demo_quota.daily_limit}
                  </span>
                )}
              </>
            ) : (
              <span className="rounded-full border border-slate-200 bg-slate-100 px-2.5 py-0.5 text-xs font-medium text-slate-700">
                {user.email ?? "소유자 계정"}
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-1.5 sm:gap-2">
            {previewCompletedItem && (
              <Link
                href={`/study/${previewCompletedItem.id}`}
                className="rounded-lg border border-sky-200 bg-sky-50 px-3 py-1.5 text-xs font-medium text-sky-800 hover:bg-sky-100"
              >
                {user.is_demo ? "완료 샘플 미리보기" : "최근 완료 학습 보기"}
              </Link>
            )}
            {!user.is_demo && (
              <button
                type="button"
                onClick={() => setTokensOpen(true)}
                className="cursor-pointer rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
              >
                API 토큰 관리
              </button>
            )}
            <button
              type="button"
              onClick={() => setIngestOpen(true)}
              className="cursor-pointer rounded-lg bg-slate-900 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-slate-800"
            >
              + 코드·커밋 직접 추가
            </button>
            <button
              type="button"
              onClick={handleLogout}
              className="cursor-pointer rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              로그아웃
            </button>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-7xl space-y-6 px-6 py-6">
        {errorMsg && (
          <div
            role="alert"
            className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800"
          >
            {errorMsg}
          </div>
        )}

        {usageMetrics && (
          <section className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-slate-200 bg-white px-5 py-3 shadow-2xs">
            <div className="flex flex-wrap items-center gap-4 text-xs text-slate-600">
              <span className="font-semibold text-slate-900">
                최근 {usageMetrics.window_days}일 LLM 사용량
              </span>
              <span className="font-mono">
                세션 {usageMetrics.completed_session_count}/{usageMetrics.session_count}
              </span>
              <span className="font-mono">호출 {usageMetrics.llm_calls}회</span>
              <span className="font-mono">
                토큰 {usageMetrics.total_tokens.toLocaleString()} (in{" "}
                {usageMetrics.prompt_tokens.toLocaleString()} / out{" "}
                {usageMetrics.completion_tokens.toLocaleString()})
              </span>
              <span className="font-mono">
                누적 지연 {(usageMetrics.total_latency_ms / 1000).toFixed(1)}s
              </span>
              <span className="rounded bg-slate-100 px-2 py-0.5 font-mono font-semibold text-slate-900">
                추정 ${usageMetrics.estimated_usd.toFixed(4)}
              </span>
            </div>
            {usageMetrics.by_model.length > 0 && (
              <div className="flex flex-wrap gap-1.5 font-mono text-[11px] text-slate-500">
                {usageMetrics.by_model.map((m) => (
                  <span
                    key={m.model}
                    className="rounded border border-slate-200 bg-slate-50 px-2 py-0.5"
                  >
                    {m.model}: {m.llm_calls}회 · ${m.estimated_usd.toFixed(4)}
                  </span>
                ))}
              </div>
            )}
          </section>
        )}

        {loading && !mastery ? (
          <div className="rounded-xl border border-slate-200 bg-white p-10 text-center text-sm text-slate-500">
            대시보드 데이터를 불러오는 중...
          </div>
        ) : (
          <div className="grid gap-6 lg:grid-cols-12">
            {/* BLOCK 1: 우선 학습 대기열 + 자동 스킵 집계 */}
            <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-2xs lg:col-span-7">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-100 pb-3">
                <div>
                  <h2 className="text-base font-bold text-slate-900">
                    1. 우선 학습 대기열
                  </h2>
                  <p className="text-xs text-slate-500">
                    우선순위 점수(메모 100 · 재발 80 · 미학습/오답 60 · 부분 40) 순 정렬
                  </p>
                </div>

                <div className="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-xs">
                  {(
                    [
                      ["active", `대기 (${activeQueue?.items.length ?? 0})`],
                      ["completed", `완료 (${completedQueue?.items.length ?? 0})`],
                      ["skipped", `자동 스킵 (${activeQueue?.skipped_count ?? 0})`],
                    ] as const
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setQueueTab(key)}
                      className={`cursor-pointer rounded-md px-2.5 py-1 font-medium ${
                        queueTab === key
                          ? "bg-white text-slate-900 shadow-2xs"
                          : "text-slate-500 hover:text-slate-800"
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              </div>

              {activeQueue &&
                activeQueue.skipped_count > 0 &&
                (queueTab === "skipped" || displayedQueueItems.length > 0) && (
                  <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2 text-xs text-slate-600">
                    <span className="font-semibold text-slate-800">
                      스킵 집계 ({activeQueue.skipped_count}건):
                    </span>
                    {Object.entries(activeQueue.skipped_by_reason).map(([reason, count]) => (
                      <span
                        key={reason}
                        className="rounded border border-slate-200 bg-white px-2 py-0.5 font-mono text-[11px]"
                      >
                        {formatSkipReason(reason)} {count}
                      </span>
                    ))}
                  </div>
                )}

              <div className="mt-4 space-y-3">
                {displayedQueueItems.length === 0 ? (
                  <div className="rounded-lg border border-dashed border-slate-200 p-6 text-center text-xs text-slate-500">
                    <p>
                      해당 상태의 학습 항목이 없습니다. 새 코드나 커밋을 등록해 학습을 시작할 수
                      있습니다.
                    </p>
                    {queueTab === "active" && (
                      <button
                        type="button"
                        onClick={() => setIngestOpen(true)}
                        className="mt-3 cursor-pointer rounded-lg bg-slate-900 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-slate-800"
                      >
                        + 코드·커밋 직접 추가
                      </button>
                    )}
                  </div>
                ) : (
                  displayedQueueItems.map((item) => (
                    <article
                      key={item.id}
                      className="rounded-lg border border-slate-200 p-4 transition hover:border-slate-300"
                    >
                      <div className="flex flex-wrap items-start justify-between gap-3">
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-2 text-xs">
                            <span className="rounded bg-slate-900 px-2 py-0.5 font-mono font-semibold text-white">
                              P{item.priority_score}
                            </span>
                            <span className="rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 font-mono text-[11px] text-slate-600">
                              {item.source_type}
                            </span>
                            {item.queue_status === "in_progress" && (
                              <span className="rounded bg-sky-100 px-1.5 py-0.5 font-medium text-sky-800">
                                진행 중
                              </span>
                            )}
                            {item.repo_name && (
                              <span className="truncate font-mono text-slate-500">
                                {item.repo_name}
                              </span>
                            )}
                            <span className="text-slate-400">
                              {formatShortDate(item.created_at)}
                            </span>
                          </div>

                          <h3 className="mt-2 text-sm font-semibold text-slate-900">
                            {item.user_note || item.commit_message || "코드 스니펫 분석"}
                          </h3>

                          {item.skip_reason && (
                            <p className="mt-1 text-xs text-slate-500">
                              스킵 사유: {formatSkipReason(item.skip_reason)}
                            </p>
                          )}

                          {item.extracted_concepts.length > 0 && (
                            <div className="mt-2.5 flex flex-wrap gap-1.5">
                              {item.extracted_concepts.map((c) => (
                                <button
                                  key={c.concept_id}
                                  type="button"
                                  onClick={() => setSelectedConceptId(c.concept_id)}
                                  className="inline-flex cursor-pointer items-center gap-1 rounded border border-slate-200 bg-slate-50 px-2 py-0.5 text-xs text-slate-700 hover:border-slate-400"
                                >
                                  <StatusBadge status={c.mastery_status} compact />
                                  <span>{c.name}</span>
                                  {c.regression_detected && (
                                    <span className="font-semibold text-rose-700">[재발]</span>
                                  )}
                                </button>
                              ))}
                            </div>
                          )}
                        </div>

                        <div className="flex shrink-0 items-center gap-2">
                          {(item.queue_status === "pending" ||
                            item.queue_status === "in_progress") && (
                            <button
                              type="button"
                              disabled={mutatingItemId === item.id}
                              onClick={() => void handleSkipItem(item.id)}
                              className="cursor-pointer rounded-lg border border-slate-200 bg-white px-2.5 py-2 text-xs font-medium text-slate-600 transition hover:border-slate-300 hover:bg-slate-50 disabled:opacity-50"
                            >
                              넘기기
                            </button>
                          )}
                          {item.queue_status === "skipped" &&
                            item.extracted_concepts.length > 0 && (
                              <button
                                type="button"
                                disabled={mutatingItemId === item.id}
                                onClick={() => void handleRestoreItem(item.id)}
                                className="cursor-pointer rounded-lg border border-sky-200 bg-sky-50 px-3 py-2 text-xs font-semibold text-sky-800 transition hover:bg-sky-100 disabled:opacity-50"
                              >
                                대기열 복원
                              </button>
                            )}
                          {item.queue_status !== "skipped" && (
                            <Link
                              href={`/study/${item.id}`}
                              className={`shrink-0 rounded-lg px-3.5 py-2 text-xs font-semibold transition ${
                                item.queue_status === "completed"
                                  ? "border border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
                                  : "bg-slate-900 text-white hover:bg-slate-800"
                              }`}
                            >
                              {item.queue_status === "in_progress"
                                ? "학습 재개"
                                : item.queue_status === "completed"
                                  ? "결과 보기"
                                  : "학습 시작"}
                            </Link>
                          )}
                        </div>
                      </div>
                    </article>
                  ))
                )}
              </div>
            </section>

            {/* BLOCK 3: 복습 필요 · 재발 경고 */}
            <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-2xs lg:col-span-5">
              <div className="border-b border-slate-100 pb-3">
                <div className="flex items-center justify-between">
                  <h2 className="text-base font-bold text-slate-900">
                    2. 복습 필요 · 재발 경고
                  </h2>
                  <div className="flex gap-1.5 text-xs">
                    <span className="rounded bg-rose-50 px-2 py-0.5 font-mono font-semibold text-rose-700">
                      재발 {mastery?.regression_alert_count ?? 0}
                    </span>
                    <span className="rounded bg-amber-50 px-2 py-0.5 font-mono font-semibold text-amber-800">
                      복습 {mastery?.review_due_count ?? 0}
                    </span>
                  </div>
                </div>
                <p className="mt-0.5 text-xs text-slate-500">
                  위험 패턴 재감지(regression_flagged) 또는 간격 반복 복습 주기 도래 개념
                </p>
              </div>

              <div className="mt-4 space-y-2.5">
                {!mastery || mastery.alerts.length === 0 ? (
                  <p className="rounded-lg border border-dashed border-slate-200 p-6 text-center text-xs text-slate-500">
                    현재 재발 경고나 복습 도래 항목이 없습니다.
                  </p>
                ) : (
                  mastery.alerts.slice(0, 8).map((alert) => (
                    <button
                      key={alert.concept_id}
                      type="button"
                      onClick={() => setSelectedConceptId(alert.concept_id)}
                      className="block w-full cursor-pointer rounded-lg border border-slate-200 p-3 text-left transition hover:border-slate-400"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5">
                          <StatusBadge status={alert.status} compact />
                          <span className="text-xs font-semibold text-slate-900">
                            {alert.name}
                          </span>
                        </div>
                        <div className="flex gap-1">
                          {alert.regression_flagged && (
                            <span className="rounded bg-rose-100 px-1.5 py-0.5 text-[11px] font-semibold text-rose-800">
                              재발 감지
                            </span>
                          )}
                          {alert.review_due && (
                            <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[11px] font-semibold text-amber-800">
                              복습 도래
                            </span>
                          )}
                        </div>
                      </div>
                      <p className="mt-1 font-mono text-[11px] text-slate-500">
                        {alert.domain} · {alert.slug}
                      </p>
                      {alert.last_note && (
                        <p className="mt-1.5 line-clamp-2 text-xs text-slate-600">
                          {alert.last_note}
                        </p>
                      )}
                    </button>
                  ))
                )}
              </div>
            </section>

            {/* BLOCK 2: 영역·개념별 ○/△/× 이해도 현황 (클릭 시 이력 드로어) */}
            <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-2xs lg:col-span-12">
              <div className="flex flex-wrap items-end justify-between gap-4 border-b border-slate-100 pb-4">
                <div>
                  <h2 className="text-base font-bold text-slate-900">
                    3. 영역 · 개념별 이해도 현황 (○ / △ / ×)
                  </h2>
                  <p className="mt-0.5 text-xs text-slate-500">
                    개념 카드를 클릭하면 과거 오답 메모·채점 피드백·연관 커밋 이력을 확인할 수
                    있습니다.
                  </p>
                </div>

                {mastery && (
                  <div className="flex flex-wrap gap-2 font-mono text-xs">
                    <span className="rounded border border-slate-200 bg-slate-50 px-2.5 py-1 text-slate-700">
                      전체 {mastery.total_concepts}
                    </span>
                    <span className="rounded border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-emerald-800">
                      ○ {mastery.pass_count}
                    </span>
                    <span className="rounded border border-amber-200 bg-amber-50 px-2.5 py-1 text-amber-800">
                      △ {mastery.partial_count}
                    </span>
                    <span className="rounded border border-rose-200 bg-rose-50 px-2.5 py-1 text-rose-800">
                      × {mastery.fail_count}
                    </span>
                    <span className="rounded border border-slate-200 bg-slate-100 px-2.5 py-1 text-slate-600">
                      ? {mastery.unknown_count}
                    </span>
                  </div>
                )}
              </div>

              {mastery && (
                <>
                  <div className="mt-4 grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
                    {mastery.domains.map((dom) => {
                      const active = domainFilter === dom.domain;
                      const handleCloseDrawer = useCallback(() => setSelectedConceptId(null), []);
  const handleCloseIngest = useCallback(() => setIngestOpen(false), []);
  const handleCloseTokens = useCallback(() => setTokensOpen(false), []);
  const handleIngested = useCallback(() => {
    void loadDashboard();
    if (user.is_demo) {
      onRefreshUser?.();
    }
  }, [loadDashboard, onRefreshUser, user.is_demo]);

  return (
                        <button
                          key={dom.domain}
                          type="button"
                          onClick={() => setDomainFilter(active ? "all" : dom.domain)}
                          className={`cursor-pointer rounded-lg border p-3 text-left transition ${
                            active
                              ? "border-slate-900 bg-slate-900 text-white"
                              : "border-slate-200 bg-slate-50/70 text-slate-900 hover:border-slate-400"
                          }`}
                        >
                          <div className="flex items-center justify-between">
                            <span className="font-mono text-xs font-semibold">{dom.domain}</span>
                            <span
                              className={`font-mono text-xs ${
                                active ? "text-slate-300" : "text-slate-500"
                              }`}
                            >
                              {dom.total}
                            </span>
                          </div>
                          <div className="mt-2 flex gap-2 font-mono text-[11px]">
                            <span className={active ? "text-emerald-300" : "text-emerald-700"}>
                              ○{dom.pass_count}
                            </span>
                            <span className={active ? "text-amber-300" : "text-amber-700"}>
                              △{dom.partial_count}
                            </span>
                            <span className={active ? "text-rose-300" : "text-rose-700"}>
                              ×{dom.fail_count}
                            </span>
                            <span className={active ? "text-slate-300" : "text-slate-500"}>
                              ?{dom.unknown_count}
                            </span>
                          </div>
                        </button>
                      );
                    })}
                  </div>

                  <div className="mt-4 flex flex-wrap items-center gap-2 text-xs">
                    <span className="text-slate-500">상태 필터:</span>
                    {(
                      [
                        ["all", "전체"],
                        ["fail", "× fail"],
                        ["partial", "△ partial"],
                        ["pass", "○ pass"],
                        ["unknown", "? 미학습"],
                      ] as const
                    ).map(([st, label]) => (
                      <button
                        key={st}
                        type="button"
                        onClick={() => setStatusFilter(st)}
                        className={`cursor-pointer rounded-md border px-2.5 py-1 font-medium ${
                          statusFilter === st
                            ? "border-slate-900 bg-slate-900 text-white"
                            : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
                        }`}
                      >
                        {label}
                      </button>
                    ))}
                    {domainFilter !== "all" && (
                      <button
                        type="button"
                        onClick={() => setDomainFilter("all")}
                        className="cursor-pointer text-sky-700 underline"
                      >
                        도메인 필터 해제 ({domainFilter})
                      </button>
                    )}
                  </div>

                  <div className="mt-4 grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
                    {filteredConcepts.map((c) => (
                      <button
                        key={c.concept_id}
                        type="button"
                        onClick={() => setSelectedConceptId(c.concept_id)}
                        className="flex cursor-pointer flex-col justify-between rounded-lg border border-slate-200 p-3 text-left transition hover:border-slate-400 hover:bg-slate-50/60"
                      >
                        <div>
                          <div className="flex items-center justify-between gap-2">
                            <StatusBadge status={c.status} />
                            <span className="font-mono text-[11px] text-slate-400">
                              {c.domain}
                            </span>
                          </div>
                          <h3 className="mt-2 text-xs font-semibold text-slate-900">{c.name}</h3>
                          <p className="mt-0.5 font-mono text-[11px] text-slate-500">{c.slug}</p>
                        </div>
                        <div className="mt-2 flex items-center justify-between text-[11px] text-slate-500">
                          <span>채점 {c.recent_feedback_count}회</span>
                          {c.regression_flagged && (
                            <span className="font-semibold text-rose-700">재발 경고</span>
                          )}
                        </div>
                      </button>
                    ))}
                  </div>
                </>
              )}
            </section>
          </div>
        )}
      </main>

      <ConceptHistoryDrawer
        conceptId={selectedConceptId}
        onClose={handleCloseDrawer}
      />

      <WebIngestModal
        open={ingestOpen}
        onClose={handleCloseIngest}
        onIngested={handleIngested}
      />

      <TokenManagerModal open={tokensOpen} onClose={handleCloseTokens} />
    </div>
  );
}
