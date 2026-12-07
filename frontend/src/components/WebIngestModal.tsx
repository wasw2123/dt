"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { DTClientError, ingestWebInput, listCuratedSamples } from "@/lib/api";
import type { CuratedSampleDiff, IngestResponse } from "@/lib/types";

interface WebIngestModalProps {
  open: boolean;
  onClose: () => void;
  onIngested: (resp: IngestResponse) => void;
}

export function WebIngestModal({ open, onClose, onIngested }: WebIngestModalProps) {
  const router = useRouter();
  const [tab, setTab] = useState<"sample" | "github" | "paste">("sample");
  const [samples, setSamples] = useState<CuratedSampleDiff[]>([]);
  const samplesRef = useRef<CuratedSampleDiff[]>([]);
  const [selectedSampleId, setSelectedSampleId] = useState<string>("");
  const [githubUrl, setGithubUrl] = useState("");
  const [fileName, setFileName] = useState("snippet.py");
  const [rawText, setRawText] = useState("");
  const [userNote, setUserNote] = useState("");
  const [submittingMode, setSubmittingMode] = useState<"study" | "queue" | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const submitting = submittingMode !== null;

  useEffect(() => {
    if (!open) {
      setErrorMsg(null);
      return;
    }
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && !submitting) {
        onClose();
      }
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [open, submitting, onClose]);

  useEffect(() => {
    if (!open) {
      setErrorMsg(null);
      return;
    }
    let cancelled = false;
    listCuratedSamples()
      .then((list) => {
        if (cancelled) {
          return;
        }
        setSamples(list);
        samplesRef.current = list;
        if (list.length > 0) {
          setSelectedSampleId((prev) => prev || list[0]?.sample_id || "");
        }
      })
      .catch(() => {
        // Ignore non-fatal sample list fetch error
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  if (!open) {
    return null;
  }

  function resetForm() {
    setTab("sample");
    setSelectedSampleId(samplesRef.current[0]?.sample_id || "");
    setGithubUrl("");
    setFileName("snippet.py");
    setRawText("");
    setUserNote("");
    setErrorMsg(null);
  }

  async function runIngest(mode: "study" | "queue") {
    if (submitting) {
      return;
    }
    if (tab === "github" && !githubUrl.trim()) {
      setErrorMsg("공개 GitHub 커밋 URL을 입력하세요.");
      return;
    }
    if (tab === "paste" && !rawText.trim()) {
      setErrorMsg("분석할 코드 또는 unified diff를 입력하세요.");
      return;
    }
    setErrorMsg(null);
    setSubmittingMode(mode);
    try {
      const resp =
        tab === "sample"
          ? await ingestWebInput({
              sample_id: selectedSampleId,
              user_note: userNote.trim() || undefined,
            })
          : tab === "github"
            ? await ingestWebInput({
                github_commit_url: githubUrl.trim(),
                user_note: userNote.trim() || undefined,
              })
            : await ingestWebInput({
                raw_text: rawText,
                file_name: fileName.trim() || "snippet.py",
                user_note: userNote.trim() || undefined,
              });

      resetForm();
      onIngested(resp);
      onClose();
      if (mode === "study" && resp.queue_status !== "skipped") {
        router.push(`/study/${resp.ingested_item_id}`);
      }
    } catch (err) {
      if (err instanceof DTClientError) {
        const retryHint =
          err.status === 429 && err.retryAfterSeconds
            ? ` (${err.retryAfterSeconds}초 후 재시도 가능)`
            : "";
        setErrorMsg(`${err.message}${retryHint}`);
      } else {
        setErrorMsg("코드 수집 처리 중 오류가 발생했습니다.");
      }
    } finally {
      setSubmittingMode(null);
    }
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void runIngest("study");
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
      role="dialog"
      aria-modal="true"
      aria-label="코드 또는 커밋 직접 추가"
      onClick={(e) => {
        if (e.target === e.currentTarget && !submitting) {
          onClose();
        }
      }}
    >
      <div className="w-full max-w-2xl rounded-xl border border-slate-200 bg-white shadow-xl">
        <div className="flex items-center justify-between border-b border-slate-200 px-6 py-4">
          <h2 className="text-base font-semibold text-slate-900">코드 · 커밋 직접 등록</h2>
          <button
            type="button"
            disabled={submitting}
            onClick={onClose}
            className="cursor-pointer rounded-md border border-slate-200 px-2.5 py-1 text-xs font-medium text-slate-600 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50"
          >
            닫기
          </button>
        </div>

        <div className="border-b border-slate-200 px-6 pt-3">
          <div className="flex gap-4 text-sm" role="tablist" aria-label="코드 입력 방식">
            {(
              [
                ["sample", "샘플 diff 선택"],
                ["github", "공개 GitHub 커밋 URL"],
                ["paste", "코드·Diff 붙여넣기"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                role="tab"
                aria-selected={tab === key}
                onClick={() => {
                  setTab(key);
                  setErrorMsg(null);
                }}
                className={`cursor-pointer border-b-2 pb-2.5 font-medium transition ${
                  tab === key
                    ? "border-slate-900 text-slate-900"
                    : "border-transparent text-slate-500 hover:text-slate-800"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>

        <form onSubmit={handleSubmit} className="space-y-4 px-6 py-5">
          {errorMsg && (
            <div
              role="alert"
              className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-2.5 text-xs text-rose-800"
            >
              {errorMsg}
            </div>
          )}

          {tab === "sample" && (
            <div className="space-y-2.5">
              {samples.map((s) => (
                <label
                  key={s.sample_id}
                  className={`block cursor-pointer rounded-lg border p-3 transition ${
                    selectedSampleId === s.sample_id
                      ? "border-slate-900 bg-slate-50"
                      : "border-slate-200 hover:border-slate-300"
                  }`}
                >
                  <div className="flex items-start gap-3">
                    <input
                      type="radio"
                      name="sample_id"
                      value={s.sample_id}
                      checked={selectedSampleId === s.sample_id}
                      onChange={() => setSelectedSampleId(s.sample_id)}
                      className="mt-1"
                    />
                    <div>
                      <div className="flex items-center gap-2">
                        <span className="text-sm font-semibold text-slate-900">{s.title}</span>
                        <span className="rounded bg-slate-200/70 px-1.5 py-0.5 font-mono text-[11px] text-slate-700">
                          {s.domain}
                        </span>
                      </div>
                      <p className="mt-1 text-xs text-slate-600">{s.description}</p>
                    </div>
                  </div>
                </label>
              ))}
            </div>
          )}

          {tab === "github" && (
            <div>
              <label
                htmlFor="github-commit-url"
                className="block text-xs font-medium text-slate-700"
              >
                공개 GitHub 커밋 URL
              </label>
              <input
                id="github-commit-url"
                type="url"
                required
                value={githubUrl}
                onChange={(e) => setGithubUrl(e.target.value)}
                placeholder="https://github.com/owner/repo/commit/<40자리_SHA>"
                className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm text-slate-900 focus:border-slate-900 focus:outline-none"
              />
              <p className="mt-1 text-xs text-slate-500">
                보안을 위해 https://github.com 도메인의 공개 커밋 URL만 허용되며, 수집 전 2차
                민감정보 마스킹이 적용됩니다.
              </p>
            </div>
          )}

          {tab === "paste" && (
            <div className="space-y-3">
              <div>
                <label htmlFor="paste-filename" className="block text-xs font-medium text-slate-700">
                  파일명 (언어 추론용)
                </label>
                <input
                  id="paste-filename"
                  type="text"
                  value={fileName}
                  onChange={(e) => setFileName(e.target.value)}
                  className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-1.5 font-mono text-sm text-slate-900 focus:border-slate-900 focus:outline-none"
                />
              </div>
              <div>
                <label htmlFor="paste-code" className="block text-xs font-medium text-slate-700">
                  코드 또는 unified diff
                </label>
                <textarea
                  id="paste-code"
                  required
                  rows={8}
                  value={rawText}
                  onChange={(e) => setRawText(e.target.value)}
                  placeholder="분석할 코드 또는 git diff를 붙여넣으세요. 민감정보(API 키·DB 비밀번호 등)는 백엔드에서 자동 치환됩니다."
                  className="mt-1 w-full rounded-lg border border-slate-300 p-3 font-mono text-xs text-slate-900 focus:border-slate-900 focus:outline-none"
                />
              </div>
            </div>
          )}

          <div>
            <label htmlFor="web-user-note" className="block text-xs font-medium text-slate-700">
              학습 초점 메모 (선택 — 입력 시 우선순위 100 부여)
            </label>
            <input
              id="web-user-note"
              type="text"
              maxLength={500}
              value={userNote}
              onChange={(e) => setUserNote(e.target.value)}
              placeholder="예: 이 쿼리에 복합 인덱스 순서가 맞는지 확인하고 싶음"
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-slate-900 focus:outline-none"
            />
          </div>

          <div className="flex flex-wrap justify-end gap-2 pt-2">
            <button
              type="button"
              disabled={submitting}
              onClick={onClose}
              className="cursor-pointer rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              취소
            </button>
            <button
              type="button"
              disabled={submitting || (tab === "sample" && !selectedSampleId)}
              onClick={() => void runIngest("queue")}
              className="cursor-pointer rounded-lg border border-slate-300 bg-white px-4 py-2 text-sm font-semibold text-slate-800 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-60"
            >
              {submittingMode === "queue" ? "대기열 등록 중..." : "대기열에만 추가"}
            </button>
            <button
              type="submit"
              disabled={submitting || (tab === "sample" && !selectedSampleId)}
              className="cursor-pointer rounded-lg bg-slate-900 px-4 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-60"
            >
              {submittingMode === "study" ? "분석 · 개념 추출 중..." : "등록 후 학습 시작"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
