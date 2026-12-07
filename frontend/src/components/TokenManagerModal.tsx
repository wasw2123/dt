"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { createApiToken, DTClientError, listApiTokens, revokeApiToken } from "@/lib/api";
import type { ApiTokenSummary } from "@/lib/types";
import { formatShortDate } from "./StatusBadge";

interface TokenManagerModalProps {
  open: boolean;
  onClose: () => void;
}

export function TokenManagerModal({ open, onClose }: TokenManagerModalProps) {
  const [tokens, setTokens] = useState<ApiTokenSummary[]>([]);
  const [name, setName] = useState("");
  const [expiresDays, setExpiresDays] = useState("");
  const [newlyIssuedToken, setNewlyIssuedToken] = useState<{
    id: string;
    token: string;
  } | null>(null);
  const [copiedNewToken, setCopiedNewToken] = useState(false);
  const [confirmRevokeId, setConfirmRevokeId] = useState<string | null>(null);
  const [revokingId, setRevokingId] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const busy = submitting || revokingId !== null;

  function clearCopyTimer() {
    if (copyTimerRef.current !== null) {
      clearTimeout(copyTimerRef.current);
      copyTimerRef.current = null;
    }
  }

  useEffect(() => {
    return () => clearCopyTimer();
  }, []);

  useEffect(() => {
    if (!open) {
      return;
    }
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && !busy) {
        onClose();
      }
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [open, busy, onClose]);

  useEffect(() => {
    if (!open) {
      clearCopyTimer();
      setNewlyIssuedToken(null);
      setCopiedNewToken(false);
      setConfirmRevokeId(null);
      setErrorMsg(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    listApiTokens()
      .then((rows) => {
        if (!cancelled) {
          setTokens(rows);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setErrorMsg(
            err instanceof DTClientError ? err.message : "토큰 목록을 불러오지 못했습니다.",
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
  }, [open]);

  if (!open) {
    return null;
  }

  async function handleCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const cleanedName = name.trim();
    if (!cleanedName) {
      return;
    }
    setErrorMsg(null);
    let resolvedDays: number | null = null;
    if (expiresDays.trim()) {
      const parsedDays = Number.parseInt(expiresDays.trim(), 10);
      if (!Number.isInteger(parsedDays) || parsedDays < 1 || parsedDays > 365) {
        setErrorMsg("만료일(일)은 1~365 사이의 정수이거나 비워 두어야 합니다.");
        return;
      }
      resolvedDays = parsedDays;
    }
    setSubmitting(true);
    try {
      const created = await createApiToken(cleanedName, resolvedDays);
      clearCopyTimer();
      setNewlyIssuedToken({ id: created.id, token: created.api_token });
      setCopiedNewToken(false);
      setName("");
      setExpiresDays("");
      const refreshed = await listApiTokens();
      setTokens(refreshed);
    } catch (err) {
      setErrorMsg(err instanceof DTClientError ? err.message : "토큰 발급에 실패했습니다.");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleRevoke(tokenId: string) {
    if (confirmRevokeId !== tokenId) {
      setConfirmRevokeId(tokenId);
      return;
    }
    setErrorMsg(null);
    setRevokingId(tokenId);
    try {
      await revokeApiToken(tokenId);
      if (newlyIssuedToken?.id === tokenId) {
        clearCopyTimer();
        setNewlyIssuedToken(null);
        setCopiedNewToken(false);
      }
      setConfirmRevokeId(null);
      const refreshed = await listApiTokens();
      setTokens(refreshed);
    } catch (err) {
      setErrorMsg(err instanceof DTClientError ? err.message : "토큰 폐기에 실패했습니다.");
    } finally {
      setRevokingId(null);
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
      role="dialog"
      aria-modal="true"
      aria-label="Personal API Token 관리"
      onClick={(e) => {
        if (e.target === e.currentTarget && !busy) {
          onClose();
        }
      }}
    >
      <div className="flex max-h-[85vh] w-full max-w-2xl flex-col rounded-xl border border-slate-200 bg-white shadow-xl">
        <div className="flex items-center justify-between border-b border-slate-200 px-6 py-4">
          <div>
            <h2 className="text-base font-semibold text-slate-900">Personal API Token 관리</h2>
            <p className="text-xs text-slate-500">
              로컬 dt CLI 토큰 발급 및 활성/만료 세션 폐기를 관리합니다.
            </p>
          </div>
          <button
            type="button"
            disabled={busy}
            onClick={onClose}
            className="cursor-pointer rounded-md border border-slate-200 px-2.5 py-1 text-xs font-medium text-slate-600 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50"
          >
            닫기
          </button>
        </div>

        <div className="flex-1 space-y-5 overflow-y-auto px-6 py-5">
          {errorMsg && (
            <div
              role="alert"
              className="rounded-lg border border-rose-200 bg-rose-50 px-4 py-2.5 text-xs text-rose-800"
            >
              {errorMsg}
            </div>
          )}

          {newlyIssuedToken && (
            <div className="rounded-lg border border-emerald-300 bg-emerald-50 p-3.5 text-xs text-emerald-950">
              <p className="font-semibold">
                새 Personal API Token이 발급되었습니다 (이 창을 닫으면 다시 확인할 수 없습니다).
              </p>
              <div className="mt-2 flex items-center gap-2">
                <code className="flex-1 overflow-x-auto rounded border border-emerald-200 bg-white px-2.5 py-1.5 font-mono text-xs text-slate-900">
                  {newlyIssuedToken.token}
                </code>
                <button
                  type="button"
                  onClick={() => {
                    void navigator.clipboard
                      .writeText(newlyIssuedToken.token)
                      .then(() => {
                        clearCopyTimer();
                        setCopiedNewToken(true);
                        copyTimerRef.current = setTimeout(() => {
                          setCopiedNewToken(false);
                          copyTimerRef.current = null;
                        }, 2000);
                      })
                      .catch(() => {
                        setErrorMsg("클립보드 복사에 실패했습니다. 토큰을 직접 선택해 복사하세요.");
                      });
                  }}
                  className="shrink-0 cursor-pointer rounded bg-emerald-800 px-2.5 py-1.5 text-xs font-semibold text-white hover:bg-emerald-700"
                >
                  {copiedNewToken ? "복사됨" : "복사"}
                </button>
              </div>
            </div>
          )}

          <form onSubmit={handleCreate} className="grid gap-3 rounded-lg border border-slate-200 bg-slate-50 p-4 sm:grid-cols-12">
            <div className="sm:col-span-6">
              <label htmlFor="new-token-name" className="block text-xs font-medium text-slate-700">
                새 토큰 이름
              </label>
              <input
                id="new-token-name"
                type="text"
                required
                maxLength={120}
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="예: macbook-dt-cli"
                className="mt-1 w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-slate-900 focus:outline-none"
              />
            </div>
            <div className="sm:col-span-3">
              <label htmlFor="new-token-days" className="block text-xs font-medium text-slate-700">
                만료 일수 (선택)
              </label>
              <input
                id="new-token-days"
                type="number"
                min={1}
                max={365}
                value={expiresDays}
                onChange={(e) => setExpiresDays(e.target.value)}
                placeholder="무기한"
                className="mt-1 w-full rounded-md border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-slate-900 focus:outline-none"
              />
            </div>
            <div className="flex items-end sm:col-span-3">
              <button
                type="submit"
                disabled={submitting || !name.trim()}
                className="w-full cursor-pointer rounded-md bg-slate-900 px-3 py-1.5 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-50"
              >
                {submitting ? "발급 중..." : "토큰 발급"}
              </button>
            </div>
          </form>

          <div>
            <h3 className="text-xs font-semibold text-slate-700">발급된 토큰 목록 ({tokens.length}건)</h3>
            {loading ? (
              <p className="mt-2 text-xs text-slate-500">목록 불러오는 중...</p>
            ) : tokens.length === 0 ? (
              <p className="mt-2 text-xs text-slate-500">발급된 토큰이 없습니다.</p>
            ) : (
              <ul className="mt-2 space-y-2">
                {tokens.map((tok) => {
                  const isRevoked = tok.revoked_at !== null;
                  return (
                    <li
                      key={tok.id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-200 px-3.5 py-2.5 text-xs"
                    >
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-semibold text-slate-900">{tok.name}</span>
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-600">
                            {tok.token_prefix}...
                          </span>
                          {tok.is_current && (
                            <span className="rounded bg-sky-100 px-1.5 py-0.5 text-[10px] font-semibold text-sky-800">
                              현재 세션
                            </span>
                          )}
                          {isRevoked && (
                            <span className="rounded bg-rose-100 px-1.5 py-0.5 text-[10px] font-semibold text-rose-800">
                              폐기됨
                            </span>
                          )}
                        </div>
                        <p className="mt-1 font-mono text-[11px] text-slate-500">
                          생성 {formatShortDate(tok.created_at)} · 최근 사용{" "}
                          {formatShortDate(tok.last_used_at)} · 만료{" "}
                          {tok.expires_at ? formatShortDate(tok.expires_at) : "무기한"}
                        </p>
                      </div>
                      {!isRevoked && !tok.is_current && (
                        <div className="flex items-center gap-1.5">
                          <button
                            type="button"
                            disabled={revokingId !== null}
                            onClick={() => void handleRevoke(tok.id)}
                            className={`cursor-pointer rounded border px-2.5 py-1 text-[11px] font-semibold transition disabled:opacity-50 ${
                              confirmRevokeId === tok.id
                                ? "border-rose-500 bg-rose-600 text-white hover:bg-rose-700"
                                : "border-rose-200 bg-rose-50 text-rose-800 hover:bg-rose-100"
                            }`}
                          >
                            {revokingId === tok.id
                              ? "폐기 중..."
                              : confirmRevokeId === tok.id
                                ? "폐기 확인"
                                : "폐기"}
                          </button>
                          {confirmRevokeId === tok.id && revokingId !== tok.id && (
                            <button
                              type="button"
                              onClick={() => setConfirmRevokeId(null)}
                              className="cursor-pointer rounded border border-slate-300 bg-white px-2 py-1 text-[11px] font-medium text-slate-600 hover:bg-slate-50"
                            >
                              취소
                            </button>
                          )}
                        </div>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
