"""Rich terminal rendering helpers for dt CLI (ANSI/OSC-stripped and markup-escaped)."""

import re
import uuid
from pathlib import PurePosixPath

from rich.console import Console, Group, RenderableType
from rich.markdown import Markdown
from rich.markup import escape as _rich_escape
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from dt_cli.api_client import (
    MasteryOverview,
    QueueItemDetail,
    QueueListResponse,
    SessionMetricsResponse,
    SessionState,
    StudyTurnItem,
    UserUsageMetricsResponse,
)
from dt_shared.schemas import SERVER_MAX_DIFF_LINES, IngestResponse, MaskingReport

# Strip ANSI/VT100/xterm CSI, OSC (including OSC 52 clipboard), DCS/SOS/PM/APC,
# 2-byte ESC sequences, and C0/C1 control characters except \n and \t.
_TERMINAL_ESCAPE_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x9d[^\x07\x9c]*\x9c"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x9b[0-?]*[ -/]*[@-~]"
    r"|\x1b[PX^_][^\x1b]*\x1b\\"
    r"|\x1b[@-Z\\-_]"
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)

_LEXER_BY_SUFFIX: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".sql": "sql",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".sh": "bash",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".json": "json",
    ".toml": "toml",
    ".md": "markdown",
}


def sanitize_terminal_text(text: str) -> str:
    """Remove ANSI/OSC escape sequences and unsafe control chars from untrusted output."""
    if not text:
        return ""
    return _TERMINAL_ESCAPE_RE.sub("", text)


def escape(text: str) -> str:
    """Strip unsafe terminal control sequences and escape Rich markup brackets."""
    return _rich_escape(sanitize_terminal_text(text))


def _infer_diff_lexer(raw_text: str, commit_message: str | None) -> str:
    if re.search(r"^diff --git a/.+ b/.+$", raw_text, re.MULTILINE):
        return "diff"
    if commit_message:
        candidate = commit_message.strip().splitlines()[0].split(":", 1)[0].strip()
        p = PurePosixPath(candidate.replace("\\", "/"))
        if p.name.lower() == "dockerfile":
            return "dockerfile"
        lexer = _LEXER_BY_SUFFIX.get(p.suffix.lower())
        if lexer:
            return lexer
    return "text"

_STATUS_SYMBOLS: dict[str, str] = {
    "pass": "[green]○ pass[/green]",
    "partial": "[yellow]△ partial[/yellow]",
    "fail": "[red]× fail[/red]",
    "unknown": "[dim]? unknown[/dim]",
}

_TURN_TITLES: dict[str, tuple[str, str]] = {
    "brief_explain": ("핵심 원리 요약", "cyan"),
    "question": ("확인 질문", "bright_blue"),
    "grade_feedback": ("채점 피드백", "magenta"),
    "deep_explain_code": ("1차 심화 — 코드 맥락 상세 해설", "yellow"),
    "deep_explain_fundamental": ("2차 심화 — 선행 기본기 원리 분해", "red"),
    "tradeoff_extra": ("실무 트레이드오프 보충", "blue"),
    "followup_qa": ("자유 질문 · 답변 (/ask)", "green"),
}


def format_status_badge(status: str) -> str:
    return _STATUS_SYMBOLS.get(status, escape(status))


def render_ingest_summary(
    console: Console,
    resp: IngestResponse,
    client_report: MaskingReport,
) -> None:
    duplicate_tag = (
        " [yellow](이미 수집된 커밋 — 기존 항목 재사용)[/yellow]"
        if resp.already_ingested
        else ""
    )
    lines = [
        f"[bold]항목 ID:[/bold] {resp.ingested_item_id}{duplicate_tag}",
        (
            f"[bold]대기열 상태:[/bold] {escape(resp.queue_status)} "
            f"(우선순위 점수: {resp.priority_score})"
        ),
    ]
    if resp.skip_reason:
        lines.append(f"[bold]스킵 사유:[/bold] {escape(resp.skip_reason)}")

    local_masked = client_report.masked_secret_count
    server_masked = resp.masking_report.masked_secret_count
    lines.append(
        f"[bold]마스킹 요약:[/bold] 유지 파일 {client_report.kept_file_count}개, "
        f"줄 수 {client_report.final_line_count}줄, "
        f"로컬 시크릿 치환 {local_masked}건, 서버 2차 치환 {server_masked}건"
    )
    if client_report.excluded_files:
        excluded_str = ", ".join(escape(p) for p in client_report.excluded_files)
        lines.append(f"[bold]제외된 파일:[/bold] {excluded_str}")
    if client_report.dropped_by_file_limit:
        dropped_str = ", ".join(escape(p) for p in client_report.dropped_by_file_limit)
        lines.append(f"[bold]파일 상한(10개) 초과 제외:[/bold] {dropped_str}")
    if client_report.dropped_by_line_limit:
        dropped_line_str = ", ".join(escape(p) for p in client_report.dropped_by_line_limit)
        lines.append(f"[yellow]줄 수 상한 초과로 미포함된 파일:[/yellow] {dropped_line_str}")
    if client_report.truncated_lines:
        trunc_detail = ""
        if client_report.truncated_files:
            trunc_list = ", ".join(escape(p) for p in client_report.truncated_files)
            trunc_detail = f" (부분 절단: {trunc_list})"
        lines.append(
            f"[yellow]줄 수 상한({client_report.max_lines_limit}줄) 초과로 "
            f"파일별 균등 배분 절단됨{trunc_detail}[/yellow]"
        )
        lines.append(
            f"[dim]힌트: --max-lines {SERVER_MAX_DIFF_LINES} 또는 "
            "--path <파일경로>로 수집 범위를 조정할 수 있습니다.[/dim]"
        )

    console.print(Panel("\n".join(lines), title="수집 등록 완료", border_style="green"))

    if resp.extracted_concepts:
        table = Table(title="추출된 학습 개념 (상위 최대 3개)")
        table.add_column("도메인", style="cyan")
        table.add_column("개념", style="bold")
        table.add_column("슬러그", style="dim")
        table.add_column("현재 이해도")
        for c in resp.extracted_concepts:
            reg = " [red][재발 감지][/red]" if c.regression_detected else ""
            table.add_row(
                escape(c.domain),
                escape(c.name) + reg,
                escape(c.slug),
                format_status_badge(c.mastery_status),
            )
        console.print(table)
    else:
        console.print("[dim]추출된 학습 개념이 없습니다.[/dim]")


def render_queue_table(console: Console, queue: QueueListResponse) -> None:
    if not queue.items:
        console.print("[dim]조회 조건에 해당하는 학습 대기열 항목이 없습니다.[/dim]")
    else:
        table = Table(title="학습 대기열 (우선순위 순)")
        table.add_column("항목 ID", style="cyan", no_wrap=True)
        table.add_column("점수", justify="right", style="bold")
        table.add_column("상태")
        table.add_column("출처")
        table.add_column("핵심 개념")
        table.add_column("메모 / 커밋")
        for item in queue.items:
            short_id = str(item.id)[:8]
            concept_text = (
                ", ".join(escape(c.slug) for c in item.extracted_concepts) or "-"
            )
            label = item.user_note or item.commit_message or item.repo_name or "-"
            if len(label) > 48:
                label = label[:45] + "..."
            table.add_row(
                short_id,
                str(item.priority_score),
                escape(item.queue_status),
                escape(item.source_type),
                concept_text,
                escape(label),
            )
        console.print(table)

    summary = (
        f"대기 중(pending): {queue.pending_count}건 | "
        f"자동 스킵(skipped): {queue.skipped_count}건"
    )
    if queue.skipped_by_reason:
        reasons = ", ".join(
            f"{escape(k)}={v}" for k, v in sorted(queue.skipped_by_reason.items())
        )
        summary += f" ({reasons})"
    console.print(f"[dim]{summary}[/dim]")


def _render_string_list(items: object) -> list[str]:
    if not isinstance(items, list):
        return []
    return [str(x).strip() for x in items if str(x).strip()]


def render_diff_preview(console: Console, item: QueueItemDetail, *, max_lines: int = 80) -> None:
    """Render masked diff or code snippet inside a Rich panel for `/diff` during `dt study`."""
    raw = sanitize_terminal_text(item.sanitized_diff or "").strip("\r\n")
    if not raw.strip():
        console.print("[dim]표시할 변경 코드(diff)가 없습니다.[/dim]")
        return

    all_lines = raw.splitlines()
    clipped = all_lines[:max_lines]
    lexer = _infer_diff_lexer(raw, item.commit_message)
    header_bits = [sanitize_terminal_text(item.repo_name or item.source_type)]
    if item.commit_sha:
        header_bits.append(sanitize_terminal_text(item.commit_sha[:8]))
    if item.commit_message:
        single_line_msg = re.sub(r"\s+", " ", sanitize_terminal_text(item.commit_message)).strip()
        if single_line_msg:
            header_bits.append(single_line_msg[:60])

    renderables: list[RenderableType] = []
    if item.user_note:
        renderables.append(
            Text.from_markup(f"[bold yellow]학습 메모:[/bold yellow] {escape(item.user_note)}\n")
        )
    renderables.append(
        Syntax("\n".join(clipped), lexer, line_numbers=True, word_wrap=False)
    )
    if len(all_lines) > max_lines:
        renderables.append(
            Text.from_markup(
                f"\n[dim]... 총 {len(all_lines)}줄 중 상위 {max_lines}줄 표시됨[/dim]"
            )
        )
    console.print(
        Panel(
            Group(*renderables),
            title=f"변경 코드 · Diff ({escape(' · '.join(header_bits))})",
            border_style="bright_black",
        )
    )


def render_turn(
    console: Console,
    turn: StudyTurnItem,
    concept_names: dict[uuid.UUID, str],
) -> None:
    if turn.turn_type == "user_answer":
        return

    title_base, color = _TURN_TITLES.get(turn.turn_type, (turn.turn_type, "white"))
    concept_label = concept_names.get(turn.concept_id, str(turn.concept_id)[:8])
    title = f"{escape(title_base)} — {escape(concept_label)}"
    safe_content = sanitize_terminal_text(turn.content)

    renderables: list[RenderableType] = []
    if turn.turn_type == "grade_feedback" and turn.rubric_result:
        grade_val = str(turn.rubric_result.get("grade") or "")
        renderables.append(
            Text.from_markup(f"[bold]판정:[/bold] {format_status_badge(grade_val)}\n")
        )
        renderables.append(Markdown(safe_content))

        rubric_lines: list[str] = []
        matched = _render_string_list(turn.rubric_result.get("matched_points"))
        missing = _render_string_list(turn.rubric_result.get("missing_points"))
        miscon = _render_string_list(turn.rubric_result.get("misconceptions"))
        if matched:
            joined = "; ".join(escape(x) for x in matched)
            rubric_lines.append(f"[green]정확히 설명한 요소:[/green] {joined}")
        if missing:
            joined = "; ".join(escape(x) for x in missing)
            rubric_lines.append(f"[yellow]누락된 요소:[/yellow] {joined}")
        if miscon:
            joined = "; ".join(escape(x) for x in miscon)
            rubric_lines.append(f"[red]오개념:[/red] {joined}")
        if turn.rubric_result.get("citations_unverified"):
            rubric_lines.append(
                "[yellow][출처 미검증] 검색된 공식 문서 출처와 일치하는 인용이 없습니다.[/yellow]"
            )
        if rubric_lines:
            renderables.append(Text.from_markup("\n" + "\n".join(rubric_lines)))
    elif turn.turn_type == "followup_qa":
        asked_q = (
            str(turn.rubric_result.get("question") or "").strip()
            if isinstance(turn.rubric_result, dict)
            else ""
        )
        if asked_q:
            renderables.append(
                Text.from_markup(f"[bold green]질문:[/bold green] {escape(asked_q)}\n")
            )
        renderables.append(Markdown(safe_content))
    else:
        renderables.append(Markdown(safe_content))

    if turn.citations:
        cite_lines = ["\n[bold]공식 문서 근거 (Citation):[/bold]"]
        for c in turn.citations:
            cite_lines.append(
                f"  - {escape(c.source_name)} / {escape(c.section_title)} ({escape(c.source_url)})"
            )
        renderables.append(Text.from_markup("\n".join(cite_lines)))

    console.print(Panel(Group(*renderables), title=title, border_style=color))


def render_session_completion(console: Console, state: SessionState) -> None:
    lines = [f"[bold]세션 ID:[/bold] {state.session_id} — 학습 완료"]
    for c in state.target_concepts:
        lines.append(
            f"  - [{escape(c.domain)}] {escape(c.name)} ({escape(c.slug)}): "
            f"{format_status_badge(c.current_status)}"
        )
    console.print(Panel("\n".join(lines), title="세션 종료", border_style="green"))


def render_mastery_status(console: Console, overview: MasteryOverview) -> None:
    header = (
        f"전체 {overview.total_concepts}개 개념 | "
        f"[green]○ pass {overview.pass_count}[/green] | "
        f"[yellow]△ partial {overview.partial_count}[/yellow] | "
        f"[red]× fail {overview.fail_count}[/red] | "
        f"[dim]? unknown {overview.unknown_count}[/dim] | "
        f"재발 경고 {overview.regression_alert_count}건 | "
        f"복습 도래 {overview.review_due_count}건"
    )
    console.print(Panel(header, title="이해도 현황 요약", border_style="cyan"))

    dom_table = Table(title="도메인별 이해도 분포")
    dom_table.add_column("도메인", style="cyan", no_wrap=True)
    dom_table.add_column("전체", justify="right")
    dom_table.add_column("○", justify="right", style="green")
    dom_table.add_column("△", justify="right", style="yellow")
    dom_table.add_column("×", justify="right", style="red")
    dom_table.add_column("?", justify="right", style="dim")
    dom_table.add_column("재발", justify="right")
    dom_table.add_column("복습", justify="right")
    for d in overview.domains:
        dom_table.add_row(
            escape(d.domain),
            str(d.total),
            str(d.pass_count),
            str(d.partial_count),
            str(d.fail_count),
            str(d.unknown_count),
            str(d.regression_count),
            str(d.review_due_count),
        )
    console.print(dom_table)

    if overview.alerts:
        alert_table = Table(title="재발 경고 및 복습 도래 개념")
        alert_table.add_column("도메인", style="cyan")
        alert_table.add_column("개념")
        alert_table.add_column("상태")
        alert_table.add_column("사유")
        for c in overview.alerts[:10]:
            flags: list[str] = []
            if c.regression_flagged:
                flags.append("위험 패턴 재발")
            if c.review_due:
                flags.append("복습 주기 도래")
            alert_table.add_row(
                escape(c.domain),
                f"{escape(c.name)} ({escape(c.slug)})",
                format_status_badge(c.status),
                ", ".join(flags),
            )
        console.print(alert_table)

    if overview.weak_concepts:
        weak_table = Table(title="취약 개념 (fail / partial)")
        weak_table.add_column("도메인", style="cyan")
        weak_table.add_column("슬러그", style="bold", overflow="fold")
        weak_table.add_column("상태", no_wrap=True)
        weak_table.add_column("채점", justify="right")
        weak_table.add_column("최근 메모")
        for c in overview.weak_concepts[:15]:
            note = c.last_note or "-"
            if len(note) > 60:
                note = note[:57] + "..."
            weak_table.add_row(
                escape(c.domain),
                escape(c.slug),
                format_status_badge(c.status),
                str(c.recent_feedback_count),
                escape(note),
            )
        console.print(weak_table)


def render_usage_metrics(console: Console, metrics: UserUsageMetricsResponse) -> None:
    summary = (
        f"기간: 최근 {metrics.window_days}일 | "
        f"세션: 완료 {metrics.completed_session_count} / 전체 {metrics.session_count} | "
        f"LLM 호출: {metrics.llm_calls}회\n"
        f"토큰: 총 {metrics.total_tokens:,} "
        f"(입력 {metrics.prompt_tokens:,} / 출력 {metrics.completion_tokens:,}) | "
        f"누적 지연: {metrics.total_latency_ms / 1000:.1f}초 | "
        f"추정 비용: ${metrics.estimated_usd:.4f}"
    )
    console.print(Panel(summary, title="LLM 사용량 · 관측성 요약", border_style="cyan"))

    if metrics.by_model:
        table = Table(title="모델별 사용량 집계")
        table.add_column("모델", style="cyan")
        table.add_column("호출", justify="right")
        table.add_column("입력 토큰", justify="right")
        table.add_column("출력 토큰", justify="right")
        table.add_column("누적 지연(s)", justify="right")
        table.add_column("추정 USD", justify="right", style="bold")
        for m in metrics.by_model:
            table.add_row(
                escape(m.model),
                str(m.llm_calls),
                f"{m.prompt_tokens:,}",
                f"{m.completion_tokens:,}",
                f"{m.total_latency_ms / 1000:.1f}",
                f"${m.estimated_usd:.4f}",
            )
        console.print(table)


def render_session_metrics(console: Console, metrics: SessionMetricsResponse) -> None:
    summary = (
        f"세션 ID: {metrics.session_id} ({escape(metrics.status)}) | "
        f"턴 수: {metrics.turn_count} | LLM 호출: {metrics.llm_calls}회\n"
        f"토큰: 총 {metrics.total_tokens:,} "
        f"(입력 {metrics.prompt_tokens:,} / 출력 {metrics.completion_tokens:,}) | "
        f"누적 지연: {metrics.total_latency_ms / 1000:.1f}초 | "
        f"추정 비용: ${metrics.estimated_usd:.4f}"
    )
    console.print(Panel(summary, title="세션 관측성 집계", border_style="cyan"))

    if metrics.by_stage:
        table = Table(title="단계별 지연 · 토큰 집계")
        table.add_column("단계", style="cyan")
        table.add_column("턴", justify="right")
        table.add_column("호출", justify="right")
        table.add_column("총 토큰", justify="right")
        table.add_column("평균 지연(s)", justify="right")
        table.add_column("추정 USD", justify="right", style="bold")
        for st in metrics.by_stage:
            table.add_row(
                escape(st.turn_type),
                str(st.turn_count),
                str(st.llm_calls),
                f"{st.total_tokens:,}",
                f"{st.avg_latency_ms / 1000:.1f}",
                f"${st.estimated_usd:.4f}",
            )
        console.print(table)
