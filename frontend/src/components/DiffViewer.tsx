"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import type { QueueItemDetail } from "@/lib/types";

interface DiffViewerProps {
  item: QueueItemDetail;
  activeConceptName?: string | null;
  activeCodeEvidence?: string | null;
}

interface ParsedDiffSection {
  filePath: string;
  lines: string[];
  added: number;
  removed: number;
  truncated: boolean;
}

const DIFF_HEADER_RE = /^diff --git a\/(.+?) b\/(.+)$/;

function normalizePath(raw: string): string {
  let cleaned = raw.trim().replace(/^"|"$/g, "").replace(/\\/g, "/");
  if (cleaned.startsWith("a/") || cleaned.startsWith("b/")) {
    cleaned = cleaned.slice(2);
  }
  while (cleaned.startsWith("./")) {
    cleaned = cleaned.slice(2);
  }
  return cleaned;
}

function splitDiffSections(sanitizedDiff: string): ParsedDiffSection[] {
  if (!sanitizedDiff.trim()) {
    return [];
  }
  const rawLines = sanitizedDiff.split("\n");
  const sections: ParsedDiffSection[] = [];
  let currentPath: string | null = null;
  let currentLines: string[] = [];

  function flushCurrent() {
    if (currentPath === null) {
      return;
    }
    let added = 0;
    let removed = 0;
    let truncated = false;
    for (const ln of currentLines) {
      if (ln.startsWith("# ... [dt: truncated ")) {
        truncated = true;
      } else if (ln.startsWith("+") && !ln.startsWith("+++")) {
        added += 1;
      } else if (ln.startsWith("-") && !ln.startsWith("---")) {
        removed += 1;
      }
    }
    sections.push({
      filePath: currentPath,
      lines: currentLines,
      added,
      removed,
      truncated,
    });
  }

  for (const line of rawLines) {
    const match = DIFF_HEADER_RE.exec(line);
    if (match) {
      flushCurrent();
      const aPath = match[1] ?? "";
      const bPath = match[2] ?? "";
      currentPath = normalizePath(bPath === "/dev/null" ? aPath : bPath);
      currentLines = [line];
    } else if (currentPath !== null) {
      currentLines.push(line);
    }
  }
  flushCurrent();
  return sections;
}

function matchesEvidence(filePath: string, evidence: string | null | undefined): boolean {
  if (!evidence || !evidence.trim()) {
    return false;
  }
  const evLower = evidence.toLowerCase().replace(/\\/g, "/");
  const pathLower = filePath.toLowerCase();
  if (evLower.includes(pathLower)) {
    return true;
  }
  const parts = pathLower.split("/");
  const basename = parts[parts.length - 1] ?? "";
  if (basename.length >= 4 && evLower.includes(basename)) {
    return true;
  }
  if (parts.length >= 2) {
    const tailTwo = parts.slice(-2).join("/");
    if (evLower.includes(tailTwo)) {
      return true;
    }
  }
  return false;
}

function classifyDiffLine(line: string): string {
  if (line.startsWith("# ... [dt: truncated ")) {
    return "bg-amber-950/70 italic text-amber-300";
  }
  if (line.startsWith("diff --git ") || line.startsWith("+++ ") || line.startsWith("--- ")) {
    return "bg-slate-800/90 font-semibold text-slate-200";
  }
  if (line.startsWith("@@ ")) {
    return "bg-sky-950/70 text-sky-300";
  }
  if (line.startsWith("+")) {
    return "bg-emerald-950/60 text-emerald-200";
  }
  if (line.startsWith("-")) {
    return "bg-rose-950/60 text-rose-200";
  }
  return "text-slate-300";
}

export function DiffViewer({
  item,
  activeConceptName = null,
  activeCodeEvidence = null,
}: DiffViewerProps) {
  const [showContexts, setShowContexts] = useState(false);
  const [collapsedFiles, setCollapsedFiles] = useState<Record<string, boolean>>({});
  const sectionRefs = useRef<Record<string, HTMLDivElement | null>>({});
  const jumpTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (jumpTimerRef.current !== null) {
        clearTimeout(jumpTimerRef.current);
      }
    };
  }, []);

  const diffLines = useMemo(
    () => (item.sanitized_diff && item.sanitized_diff.trim() ? item.sanitized_diff.split("\n") : []),
    [item.sanitized_diff],
  );
  const sections = useMemo(
    () => splitDiffSections(item.sanitized_diff || ""),
    [item.sanitized_diff],
  );

  const orderedSections = useMemo(() => {
    if (sections.length <= 1 || !activeCodeEvidence) {
      return sections;
    }
    const matched = sections.filter((s) => matchesEvidence(s.filePath, activeCodeEvidence));
    const others = sections.filter((s) => !matchesEvidence(s.filePath, activeCodeEvidence));
    return matched.length > 0 ? [...matched, ...others] : sections;
  }, [sections, activeCodeEvidence]);

  useEffect(() => {
    if (sections.length <= 2) {
      setCollapsedFiles({});
      return;
    }
    const hasMatch = sections.some((s) => matchesEvidence(s.filePath, activeCodeEvidence));
    if (!hasMatch) {
      setCollapsedFiles({});
      return;
    }
    const nextState: Record<string, boolean> = {};
    orderedSections.forEach((sec, idx) => {
      nextState[`${sec.filePath}#${idx}`] = !matchesEvidence(sec.filePath, activeCodeEvidence);
    });
    setCollapsedFiles(nextState);
  }, [orderedSections, activeCodeEvidence]);

  function toggleFile(sectionKey: string) {
    setCollapsedFiles((prev) => ({ ...prev, [sectionKey]: !prev[sectionKey] }));
  }

  function jumpToFile(sectionKey: string) {
    setShowContexts(false);
    setCollapsedFiles((prev) => ({ ...prev, [sectionKey]: false }));
    if (jumpTimerRef.current !== null) {
      clearTimeout(jumpTimerRef.current);
    }
    jumpTimerRef.current = setTimeout(() => {
      sectionRefs.current[sectionKey]?.scrollIntoView({ behavior: "smooth", block: "start" });
      jumpTimerRef.current = null;
    }, 30);
  }

  const allCollapsed =
    orderedSections.length > 0 &&
    orderedSections.every((sec, idx) => Boolean(collapsedFiles[`${sec.filePath}#${idx}`]));

  function toggleAllFiles() {
    const targetCollapsed = !allCollapsed;
    const nextState: Record<string, boolean> = {};
    orderedSections.forEach((sec, idx) => {
      nextState[`${sec.filePath}#${idx}`] = targetCollapsed;
    });
    setCollapsedFiles(nextState);
  }

  const fallbackSnippetPath =
    item.file_contexts[0]?.file_path || item.commit_message || null;

  return (
    <section className="flex max-h-[75vh] min-w-0 flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs lg:max-h-[calc(100vh-110px)]">
      <div className="border-b border-slate-200 px-4 py-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="min-w-0">
            <h2 className="text-sm font-bold text-slate-900">변경 코드 · Diff 맥락</h2>
            <p className="mt-0.5 truncate font-mono text-[11px] text-slate-500">
              {item.repo_name ?? item.source_type}
              {item.commit_sha ? ` · ${item.commit_sha.slice(0, 8)}` : ""}
              {sections.length > 0
                ? ` · 파일 ${sections.length}개`
                : fallbackSnippetPath
                  ? ` · ${fallbackSnippetPath}`
                  : ""}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-1.5 font-mono text-[11px]">
            <span className="rounded bg-slate-100 px-2 py-0.5 text-slate-700">
              P{item.priority_score}
            </span>
            <span className="rounded bg-emerald-50 px-2 py-0.5 text-emerald-800">
              마스킹 {item.masking_report.masked_secret_count}건
            </span>
            {orderedSections.length > 1 && !showContexts && (
              <button
                type="button"
                onClick={toggleAllFiles}
                className="cursor-pointer rounded border border-slate-300 bg-white px-2 py-0.5 text-slate-700 hover:bg-slate-50"
              >
                {allCollapsed ? "전체 펼치기" : "전체 접기"}
              </button>
            )}
            {item.file_contexts.length > 0 && (
              <button
                type="button"
                onClick={() => setShowContexts((v) => !v)}
                className="cursor-pointer rounded border border-slate-300 bg-white px-2 py-0.5 text-slate-700 hover:bg-slate-50"
              >
                {showContexts ? "Diff 보기" : `함수 맥락 (${item.file_contexts.length})`}
              </button>
            )}
          </div>
        </div>

        {item.user_note && (
          <p className="mt-2 rounded border border-amber-200 bg-amber-50 px-3 py-1.5 text-xs text-amber-900">
            <span className="font-semibold">학습 메모: </span>
            {item.user_note}
          </p>
        )}

        {item.masking_report.excluded_files.length > 0 && (
          <p className="mt-1.5 text-[11px] text-slate-500">
            제외 파일:{" "}
            <span className="font-mono">{item.masking_report.excluded_files.join(", ")}</span>
          </p>
        )}

        {item.masking_report.truncated_lines && (
          <p className="mt-1.5 rounded border border-amber-200 bg-amber-50/80 px-2.5 py-1 text-[11px] text-amber-900">
            줄 수 상한({item.masking_report.max_lines_limit ?? 1000}줄)으로 파일별 균등 절단됨
            {item.masking_report.truncated_files && item.masking_report.truncated_files.length > 0 && (
              <>
                {" · 부분 절단: "}
                <span className="font-mono">{item.masking_report.truncated_files.join(", ")}</span>
              </>
            )}
            {item.masking_report.dropped_by_line_limit &&
              item.masking_report.dropped_by_line_limit.length > 0 && (
                <>
                  {" · 미포함: "}
                  <span className="font-mono">
                    {item.masking_report.dropped_by_line_limit.join(", ")}
                  </span>
                </>
              )}
          </p>
        )}

        {orderedSections.length > 1 && (
          <div className="mt-2 flex flex-wrap items-center gap-1.5 border-t border-slate-100 pt-2">
            {orderedSections.map((sec, secIdx) => {
              const sectionKey = `${sec.filePath}#${secIdx}`;
              const isRelated = matchesEvidence(sec.filePath, activeCodeEvidence);
              const shortName = sec.filePath.split("/").slice(-2).join("/");
              return (
                <button
                  key={sectionKey}
                  type="button"
                  onClick={() => jumpToFile(sectionKey)}
                  title={sec.filePath}
                  className={`inline-flex cursor-pointer items-center gap-1 rounded border px-2 py-0.5 font-mono text-[10px] transition ${
                    isRelated
                      ? "border-sky-300 bg-sky-50 font-semibold text-sky-900 hover:bg-sky-100"
                      : "border-slate-200 bg-slate-50 text-slate-600 hover:border-slate-300"
                  }`}
                >
                  {isRelated && <span className="text-sky-600">★</span>}
                  <span className="max-w-40 truncate">{shortName}</span>
                  <span className="text-emerald-700">+{sec.added}</span>
                  {sec.removed > 0 && <span className="text-rose-700">-{sec.removed}</span>}
                </button>
              );
            })}
          </div>
        )}
      </div>

      <div className="flex-1 overflow-auto bg-slate-950 p-3 font-mono text-xs leading-5">
        {!showContexts ? (
          orderedSections.length > 0 ? (
            <div className="space-y-3">
              {orderedSections.map((sec, secIdx) => {
                const sectionKey = `${sec.filePath}#${secIdx}`;
                const isRelated = matchesEvidence(sec.filePath, activeCodeEvidence);
                const isCollapsed = Boolean(collapsedFiles[sectionKey]);
                return (
                  <div
                    key={sectionKey}
                    ref={(el) => {
                      sectionRefs.current[sectionKey] = el;
                    }}
                    className={`overflow-hidden rounded-lg border ${
                      isRelated ? "border-sky-500/70" : "border-slate-800"
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() => toggleFile(sectionKey)}
                      className={`flex w-full cursor-pointer items-center justify-between gap-2 px-3 py-1.5 text-left text-[11px] ${
                        isRelated
                          ? "bg-sky-950/80 text-sky-100"
                          : "bg-slate-900 text-slate-200 hover:bg-slate-800/90"
                      }`}
                    >
                      <div className="flex min-w-0 items-center gap-2">
                        <span className="text-slate-400">{isCollapsed ? "▸" : "▾"}</span>
                        <span className="truncate font-semibold">{sec.filePath}</span>
                        {isRelated && (
                          <span
                            className="shrink-0 rounded bg-sky-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-sky-200"
                            title={activeConceptName ?? undefined}
                          >
                            현재 개념 연관
                          </span>
                        )}
                        {sec.truncated && (
                          <span className="shrink-0 rounded bg-amber-500/20 px-1.5 py-0.5 text-[10px] text-amber-300">
                            부분 절단
                          </span>
                        )}
                      </div>
                      <span className="shrink-0 space-x-1.5 text-[10px]">
                        <span className="text-emerald-300">+{sec.added}</span>
                        <span className="text-rose-300">-{sec.removed}</span>
                      </span>
                    </button>

                    {!isCollapsed && (
                      <pre className="overflow-x-auto whitespace-pre py-1">
                        {sec.lines.map((line, idx) => (
                          <div key={idx} className={`min-w-max px-2 py-0.5 ${classifyDiffLine(line)}`}>
                            <span className="mr-3 inline-block w-7 select-none text-right text-slate-500">
                              {idx + 1}
                            </span>
                            <span>{line || " "}</span>
                          </div>
                        ))}
                      </pre>
                    )}
                  </div>
                );
              })}
            </div>
          ) : diffLines.length === 0 ? (
            <p className="p-4 text-slate-400">표시할 diff 내용이 없습니다.</p>
          ) : (
            <div className="overflow-hidden rounded-lg border border-slate-800">
              {fallbackSnippetPath && (
                <div className="flex items-center justify-between gap-2 border-b border-slate-800 bg-slate-900 px-3 py-1.5 text-[11px] text-slate-200">
                  <span className="truncate font-semibold">{fallbackSnippetPath}</span>
                  <span className="shrink-0 text-[10px] text-slate-400">
                    {diffLines.length}줄
                  </span>
                </div>
              )}
              <pre className="overflow-x-auto whitespace-pre py-1">
                {diffLines.map((line, idx) => (
                  <div key={idx} className={`min-w-max px-2 py-0.5 ${classifyDiffLine(line)}`}>
                    <span className="mr-3 inline-block w-7 select-none text-right text-slate-500">
                      {idx + 1}
                    </span>
                    <span>{line || " "}</span>
                  </div>
                ))}
              </pre>
            </div>
          )
        ) : (
          <div className="space-y-4">
            {item.file_contexts.map((ctx, idx) => (
              <div
                key={`${ctx.file_path}-${ctx.start_line}-${idx}`}
                className="overflow-hidden rounded border border-slate-800"
              >
                <div className="flex items-center justify-between bg-slate-900 px-3 py-1.5 text-[11px] text-slate-300">
                  <span>
                    {ctx.file_path}
                    {ctx.symbol_name ? ` — ${ctx.symbol_name}()` : ""}
                  </span>
                  <span className="text-slate-500">
                    L{ctx.start_line}-L{ctx.end_line} ({ctx.language})
                  </span>
                </div>
                <pre className="overflow-x-auto p-3 text-slate-200">{ctx.content}</pre>
              </div>
            ))}
          </div>
        )}
      </div>
    </section>
  );
}
