"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { DTClientError, getConceptHistory, isSafeHttpUrl } from "@/lib/api";
import type { ConceptHistoryResponse } from "@/lib/types";
import { InlineMarkdown, MarkdownContent } from "./MarkdownContent";
import { formatShortDate, StatusBadge } from "./StatusBadge";

interface ConceptHistoryDrawerProps {
  conceptId: string | null;
  onClose: () => void;
}

const TURN_TYPE_LABELS: Record<string, string> = {
  grade_feedback: "채점 피드백",
  deep_explain_code: "1차 심화 (코드 맥락)",
  deep_explain_fundamental: "2차 심화 (선행 기본기)",
};

export function ConceptHistoryDrawer({ conceptId, onClose }: ConceptHistoryDrawerProps) {
  const [data, setData] = useState<ConceptHistoryResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  useEffect(() => {
    if (!conceptId) {
      return;
    }
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        onClose();
      }
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [conceptId, onClose]);

  useEffect(() => {
    if (!conceptId) {
      setData(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setErrorMsg(null);
    getConceptHistory(conceptId)
      .then((res) => {
        if (!cancelled) {
          setData(res);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setErrorMsg(
            err instanceof DTClientError ? err.message : "개념 이력을 불러오지 못했습니다.",
          );
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [conceptId]);

  if (!conceptId) {
    return null;
  }

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-slate-900/40"
      role="dialog"
      aria-modal="true"
      aria-label="개념 이해도 및 과거 오답·커밋 이력"
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          onClose();
        }
      }}
    >
      <div className="flex h-full w-full max-w-xl flex-col bg-white shadow-xl">
        <div className="flex items-center justify-between border-b border-slate-200 px-6 py-4">
          <h2 className="text-base font-semibold text-slate-900">개념 상세 · 과거 이력</h2>
          <button
            type="button"
            onClick={onClose}
            className="cursor-pointer rounded-md border border-slate-200 px-2.5 py-1 text-xs font-medium text-slate-600 hover:bg-slate-50"
          >
            닫기
          </button>
        </div>

        <div className="flex-1 overflow-y-auto px-6 py-5">
          {loading && <p className="text-sm text-slate-500">이력을 조회하는 중...</p>}
          {errorMsg && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800">
              {errorMsg}
            </div>
          )}

          {data && (
            <div className="space-y-6">
              <div className="rounded-lg border border-slate-200 bg-slate-50 p-4">
                <div className="flex flex-wrap items-center gap-2">
                  <StatusBadge status={data.concept.status} />
                  <span className="rounded bg-white px-2 py-0.5 font-mono text-xs text-slate-600">
                    {data.concept.domain}
                  </span>
                  {data.concept.regression_flagged && (
                    <span className="rounded bg-rose-100 px-2 py-0.5 text-xs font-semibold text-rose-800">
                      위험 패턴 재발
                    </span>
                  )}
                  {data.concept.review_due && (
                    <span className="rounded bg-amber-100 px-2 py-0.5 text-xs font-semibold text-amber-800">
                      복습 주기 도래
                    </span>
                  )}
                </div>
                <h3 className="mt-2 text-base font-bold text-slate-900">{data.concept.name}</h3>
                <p className="font-mono text-xs text-slate-500">{data.concept.slug}</p>
                <p className="mt-2 text-sm leading-6 text-slate-700">{data.concept.summary}</p>

                <dl className="mt-3 grid grid-cols-3 gap-2 border-t border-slate-200 pt-3 text-xs">
                  <div>
                    <dt className="text-slate-500">연속 통과</dt>
                    <dd className="font-mono font-semibold text-slate-900">
                      {data.concept.pass_streak}회
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-500">최근 검증</dt>
                    <dd className="font-mono text-slate-900">
                      {formatShortDate(data.concept.last_verified_at)}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-slate-500">다음 복습</dt>
                    <dd className="font-mono text-slate-900">
                      {formatShortDate(data.concept.next_review_at)}
                    </dd>
                  </div>
                </dl>

                {data.concept.last_note && (
                  <p className="mt-3 rounded border border-slate-200 bg-white px-3 py-2 text-xs leading-5 text-slate-700">
                    <span className="font-semibold text-slate-900">최근 요약 메모: </span>
                    {data.concept.last_note}
                  </p>
                )}

                {data.prerequisites.length > 0 && (
                  <div className="mt-3">
                    <span className="text-xs font-medium text-slate-500">선행 개념: </span>
                    <span className="font-mono text-xs text-slate-700">
                      {data.prerequisites.join(", ")}
                    </span>
                  </div>
                )}
              </div>

              <section>
                <h4 className="text-sm font-semibold text-slate-900">
                  연관 커밋 · 수집 항목 ({data.related_commits.length}건)
                </h4>
                {data.related_commits.length === 0 ? (
                  <p className="mt-2 text-xs text-slate-500">연관된 수집 항목이 아직 없습니다.</p>
                ) : (
                  <ul className="mt-2 space-y-2">
                    {data.related_commits.map((c) => (
                      <li
                        key={c.ingested_item_id}
                        className="flex items-center justify-between gap-3 rounded-lg border border-slate-200 p-3"
                      >
                        <div className="min-w-0">
                          <div className="flex items-center gap-2 text-xs text-slate-500">
                            <span className="font-mono">{c.source_type}</span>
                            {c.repo_name && <span className="truncate">{c.repo_name}</span>}
                            <span>·</span>
                            <span>{formatShortDate(c.created_at)}</span>
                          </div>
                          <p className="mt-1 truncate text-sm font-medium text-slate-900">
                            {c.user_note || c.commit_message || "코드 스니펫"}
                          </p>
                        </div>
                        <Link
                          href={`/study/${c.ingested_item_id}`}
                          onClick={onClose}
                          className="shrink-0 rounded-md border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                        >
                          {c.queue_status === "completed" ? "기록 보기" : "학습 시작"}
                        </Link>
                      </li>
                    ))}
                  </ul>
                )}
              </section>

              <section>
                <h4 className="text-sm font-semibold text-slate-900">
                  최근 채점 · 심화 해설 이력 ({data.recent_turns.length}건)
                </h4>
                {data.recent_turns.length === 0 ? (
                  <p className="mt-2 text-xs text-slate-500">
                    아직 이 개념으로 진행된 채점·심화 턴이 없습니다.
                  </p>
                ) : (
                  <div className="mt-2 space-y-3">
                    {data.recent_turns.map((turn) => (
                      <article
                        key={turn.turn_id}
                        className="rounded-lg border border-slate-200 p-3 text-xs"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-semibold text-slate-800">
                            {TURN_TYPE_LABELS[turn.turn_type] ?? turn.turn_type}
                          </span>
                          <div className="flex items-center gap-2">
                            {turn.rubric_result?.grade && (
                              <StatusBadge status={turn.rubric_result.grade} />
                            )}
                            <span className="font-mono text-slate-400">
                              {formatShortDate(turn.created_at)}
                            </span>
                          </div>
                        </div>
                        <MarkdownContent content={turn.content} className="mt-2 text-xs leading-5" />

                        {turn.rubric_result?.missing_points &&
                          turn.rubric_result.missing_points.length > 0 && (
                            <p className="mt-2 break-words text-amber-800">
                              <span className="font-semibold">누락: </span>
                              <InlineMarkdown
                                content={turn.rubric_result.missing_points.join("; ")}
                              />
                            </p>
                          )}
                        {turn.rubric_result?.misconceptions &&
                          turn.rubric_result.misconceptions.length > 0 && (
                            <p className="mt-1 break-words text-rose-800">
                              <span className="font-semibold">오개념: </span>
                              <InlineMarkdown
                                content={turn.rubric_result.misconceptions.join("; ")}
                              />
                            </p>
                          )}

                        {turn.citations.length > 0 && (
                          <div className="mt-2 border-t border-slate-100 pt-2">
                            <span className="font-semibold text-slate-600">공식 문서 근거:</span>
                            <ul className="mt-1 space-y-0.5">
                              {turn.citations.map((cite) => (
                                <li key={`${turn.turn_id}-${cite.chunk_id}`}>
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
                      </article>
                    ))}
                  </div>
                )}
              </section>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
