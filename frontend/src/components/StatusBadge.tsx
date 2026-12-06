import type { MasteryStatus } from "@/lib/types";

interface StatusBadgeProps {
  status: MasteryStatus | string;
  compact?: boolean;
}

const BADGE_STYLES: Record<string, { label: string; shortLabel: string; className: string }> = {
  pass: {
    label: "○ pass",
    shortLabel: "○",
    className: "border-emerald-200 bg-emerald-50 text-emerald-800",
  },
  partial: {
    label: "△ partial",
    shortLabel: "△",
    className: "border-amber-200 bg-amber-50 text-amber-800",
  },
  fail: {
    label: "× fail",
    shortLabel: "×",
    className: "border-rose-200 bg-rose-50 text-rose-800",
  },
  unknown: {
    label: "? 미학습",
    shortLabel: "?",
    className: "border-slate-200 bg-slate-100 text-slate-600",
  },
};

export function StatusBadge({ status, compact = false }: StatusBadgeProps) {
  const cfg = BADGE_STYLES[status] ?? {
    label: status,
    shortLabel: status,
    className: "border-slate-200 bg-slate-100 text-slate-700",
  };
  return (
    <span
      className={`inline-flex items-center rounded border px-1.5 py-0.5 font-mono text-xs font-medium ${cfg.className}`}
    >
      {compact ? cfg.shortLabel : cfg.label}
    </span>
  );
}

const SKIP_REASON_LABELS: Record<string, string> = {
  too_few_changed_lines: "5줄 미만 변경",
  docs_or_config_only: "문서·설정 전용",
  all_concepts_mastered: "최근 pass 개념만 포함",
  no_learning_concept: "추출 개념 없음",
  empty_or_excluded_only: "제외 파일·빈 변경",
  manual_skip: "수동 스킵",
};

export function formatSkipReason(reason: string): string {
  return SKIP_REASON_LABELS[reason] ?? reason;
}

export function formatShortDate(iso: string | null): string {
  if (!iso) {
    return "-";
  }
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) {
    return "-";
  }
  return dt.toLocaleString("ko-KR", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}
