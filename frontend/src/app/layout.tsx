import type { Metadata } from "next";
import type { ReactNode } from "react";
import "./globals.css";

export const metadata: Metadata = {
  title: "03-deep_teaching — AI 코드 학습기",
  description:
    "git diff 기반 2단계 노이즈 필터링, 하이브리드 RAG 근거 인용, LangGraph 2단계 심화 학습 대시보드",
};

interface RootLayoutProps {
  children: ReactNode;
}

export default function RootLayout({ children }: RootLayoutProps) {
  return (
    <html lang="ko">
      <body className="min-h-screen bg-slate-50 text-slate-900 antialiased">
        {children}
      </body>
    </html>
  );
}
