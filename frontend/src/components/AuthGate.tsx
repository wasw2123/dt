"use client";

import { useState, type FormEvent } from "react";
import {
  DTClientError,
  loginWithApiToken,
  loginWithPassword,
  startDemoSession,
} from "@/lib/api";
import type { AuthSessionResponse } from "@/lib/types";

interface AuthGateProps {
  onAuthenticated: (session: AuthSessionResponse) => void;
}

export function AuthGate({ onAuthenticated }: AuthGateProps) {
  const [ownerMode, setOwnerMode] = useState<"token" | "password">("token");
  const [apiToken, setApiToken] = useState("");
  const [email, setEmail] = useState("owner@deep-teaching.local");
  const [password, setPassword] = useState("");
  const [loadingDemo, setLoadingDemo] = useState(false);
  const [loadingOwner, setLoadingOwner] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  async function handleStartDemo() {
    setErrorMsg(null);
    setLoadingDemo(true);
    try {
      const res = await startDemoSession();
      onAuthenticated(res);
    } catch (err) {
      setErrorMsg(
        err instanceof DTClientError
          ? err.message
          : "데모 세션을 생성할 수 없습니다. 백엔드 서버 상태를 확인하세요.",
      );
    } finally {
      setLoadingDemo(false);
    }
  }

  async function handleOwnerSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setErrorMsg(null);
    setLoadingOwner(true);
    try {
      const res =
        ownerMode === "token"
          ? await loginWithApiToken(apiToken.trim())
          : await loginWithPassword(email.trim(), password);
      onAuthenticated(res);
    } catch (err) {
      setErrorMsg(err instanceof DTClientError ? err.message : "로그인에 실패했습니다.");
    } finally {
      setLoadingOwner(false);
    }
  }

  return (
    <main className="mx-auto flex min-h-screen max-w-5xl flex-col justify-center px-6 py-12">
      <div className="mb-10">
        <span className="inline-flex items-center rounded-full border border-slate-200 bg-white px-3 py-1 text-xs font-medium text-slate-600">
          03-deep_teaching · AI 코드 학습기
        </span>
        <h1 className="mt-4 text-3xl font-bold tracking-tight text-slate-900 sm:text-4xl">
          작성한 코드의 빈틈만 검증하고
          <br />
          선행 원리까지 2단계 심화 학습
        </h1>
        <p className="mt-3 max-w-2xl text-sm leading-6 text-slate-600">
          Git 커밋과 diff에서 이미 숙지한 개념(○)의 노이즈를 자동 제거하고, 미학습·취약 개념과
          위험 패턴 재발 항목만 하이브리드 RAG 공식 문서 근거(Citation)와 LangGraph 2단계 심화 루프로
          검증합니다.
        </p>
      </div>

      {errorMsg && (
        <div
          role="alert"
          className="mb-6 rounded-lg border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800"
        >
          {errorMsg}
        </div>
      )}

      <div className="grid gap-6 md:grid-cols-2">
        <section className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-6 shadow-xs">
          <div>
            <div className="flex items-center justify-between">
              <h2 className="text-lg font-semibold text-slate-900">비로그인 데모 즉시 체험</h2>
              <span className="rounded bg-emerald-50 px-2 py-0.5 text-xs font-medium text-emerald-700">
                24시간 격리 DB
              </span>
            </div>
            <p className="mt-2 text-sm leading-6 text-slate-600">
              회원가입이나 CLI 설치 없이 즉시 격리된 임시 세션을 생성합니다. 사전 적재된 취약·재발
              샘플 커밋, 완료된 채점 미리보기, 공개 GitHub 커밋 URL / 코드 붙여넣기를 바로 검증할 수
              있습니다.
            </p>
            <ul className="mt-4 space-y-2 text-xs text-slate-600">
              <li className="flex items-start gap-2">
                <span className="font-mono text-emerald-600">[1]</span>
                <span>본인 학습 DB와 완전히 격리된 임시 계정(만료 시 자동 삭제)</span>
              </li>
              <li className="flex items-start gap-2">
                <span className="font-mono text-emerald-600">[2]</span>
                <span>하이브리드 RAG(PostgreSQL FTS/BM25 + pgvector RRF) 기반 Citation 검증</span>
              </li>
              <li className="flex items-start gap-2">
                <span className="font-mono text-emerald-600">[3]</span>
                <span>Redis 슬라이딩 윈도우 Rate Limit 보호 및 한도 초과 시 완료 샘플 미리보기 제공</span>
              </li>
            </ul>
          </div>

          <button
            type="button"
            disabled={loadingDemo}
            onClick={handleStartDemo}
            className="mt-6 w-full cursor-pointer rounded-lg bg-slate-900 px-4 py-2.5 text-sm font-semibold text-white transition hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-60"
          >
            {loadingDemo ? "격리 데모 환경 생성 중..." : "비로그인 데모 시작하기"}
          </button>
        </section>

        <section className="rounded-xl border border-slate-200 bg-white p-6 shadow-xs">
          <div className="flex items-center justify-between">
            <h2 className="text-lg font-semibold text-slate-900">소유자 로그인</h2>
            <div className="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setOwnerMode("token")}
                className={`cursor-pointer rounded-md px-2.5 py-1 font-medium ${
                  ownerMode === "token"
                    ? "bg-white text-slate-900 shadow-2xs"
                    : "text-slate-500 hover:text-slate-800"
                }`}
              >
                API 토큰
              </button>
              <button
                type="button"
                onClick={() => setOwnerMode("password")}
                className={`cursor-pointer rounded-md px-2.5 py-1 font-medium ${
                  ownerMode === "password"
                    ? "bg-white text-slate-900 shadow-2xs"
                    : "text-slate-500 hover:text-slate-800"
                }`}
              >
                이메일·비밀번호
              </button>
            </div>
          </div>

          <p className="mt-2 text-xs leading-5 text-slate-500">
            {ownerMode === "token"
              ? "로컬 dt CLI에 발급된 Personal API Token(dt_live_...)으로 HttpOnly 웹 세션을 발급합니다. 웹 로그아웃 시 CLI 토큰은 폐기되지 않습니다."
              : "Argon2id 해시 검증으로 본인 계정에 로그인합니다."}
          </p>

          <form onSubmit={handleOwnerSubmit} className="mt-4 space-y-3">
            {ownerMode === "token" ? (
              <div>
                <label
                  htmlFor="owner-api-token"
                  className="block text-xs font-medium text-slate-700"
                >
                  Personal API Token
                </label>
                <input
                  id="owner-api-token"
                  type="password"
                  required
                  value={apiToken}
                  onChange={(e) => setApiToken(e.target.value)}
                  placeholder="dt_live_..."
                  className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 font-mono text-sm text-slate-900 focus:border-slate-900 focus:outline-none"
                />
              </div>
            ) : (
              <>
                <div>
                  <label
                    htmlFor="owner-email"
                    className="block text-xs font-medium text-slate-700"
                  >
                    이메일
                  </label>
                  <input
                    id="owner-email"
                    type="email"
                    required
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-slate-900 focus:outline-none"
                  />
                </div>
                <div>
                  <label
                    htmlFor="owner-password"
                    className="block text-xs font-medium text-slate-700"
                  >
                    비밀번호
                  </label>
                  <input
                    id="owner-password"
                    type="password"
                    required
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 focus:border-slate-900 focus:outline-none"
                  />
                </div>
              </>
            )}

            <button
              type="submit"
              disabled={loadingOwner}
              className="mt-2 w-full cursor-pointer rounded-lg border border-slate-900 bg-white px-4 py-2 text-sm font-semibold text-slate-900 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-60"
            >
              {loadingOwner ? "인증 확인 중..." : "로그인"}
            </button>
          </form>
        </section>
      </div>
    </main>
  );
}
