"""Local dt CLI (`dt commit`, `dt code`, `dt list`, `dt study`, `dt status`) and aliases."""

import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

import typer
from rich.console import Console
from rich.markup import escape

from dt_cli.api_client import DTAPIClient, DTAPIError, MasteryStatus, SessionState
from dt_cli.config import CLIConfig, CLIConfigError, load_cli_config
from dt_cli.git_collector import (
    CollectorError,
    EmptyDiffInfo,
    ExcludedOnlyError,
    NotAGitRepoError,
    prepare_code_ingest,
    prepare_commit_ingest,
)
from dt_cli.renderer import (
    render_ingest_summary,
    render_mastery_status,
    render_queue_table,
    render_session_completion,
    render_turn,
)
from dt_shared.sanitizer import mask_secrets_in_text
from dt_shared.schemas import (
    DEFAULT_MAX_DIFF_LINES,
    MIN_DIFF_LINES_LIMIT,
    SERVER_MAX_DIFF_LINES,
)

ClientFactory = Callable[[CLIConfig], DTAPIClient]
PromptFn = Callable[[str], str]

app = typer.Typer(
    name="dt",
    help="03-deep_teaching 로컬 CLI — diff/코드 수집 및 터미널 적응형 학습",
    no_args_is_help=True,
)


def _default_client_factory(config: CLIConfig) -> DTAPIClient:
    return DTAPIClient(config)


def _default_prompt(message: str) -> str:
    return input(message)


# Overridable hooks for deterministic CLI tests without network calls
_client_factory: ClientFactory = _default_client_factory
_prompt_fn: PromptFn = _default_prompt


def _make_console() -> Console:
    return Console()


def _open_client(api_url: str | None, api_token: str | None) -> DTAPIClient:
    cfg = load_cli_config(api_url_override=api_url, api_token_override=api_token)
    return _client_factory(cfg)


def _resolve_item_id(client: DTAPIClient, raw_item_id: str | None) -> uuid.UUID | None:
    if raw_item_id is None:
        in_progress = client.list_queue(status_filter="in_progress", limit=1)
        if in_progress.items:
            return in_progress.items[0].id
        pending = client.list_queue(status_filter="pending", limit=1)
        if pending.items:
            return pending.items[0].id
        return None

    cleaned = raw_item_id.strip()
    try:
        return uuid.UUID(cleaned)
    except ValueError:
        pass

    # Support short UUID prefix copied from `dt list`
    if len(cleaned) >= 4:
        queue = client.list_queue(status_filter="all", limit=100)
        matches = [item.id for item in queue.items if str(item.id).startswith(cleaned.lower())]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise DTAPIError(
                f"항목 ID 접두사({cleaned})와 일치하는 항목이 {len(matches)}건입니다. "
                "더 긴 ID를 입력하세요."
            )
    raise DTAPIError(f"유효하지 않은 학습 항목 ID입니다: {cleaned}")


def run_study_loop(
    client: DTAPIClient,
    console: Console,
    ingested_item_id: uuid.UUID,
    *,
    prompt_fn: PromptFn | None = None,
) -> SessionState:
    """Execute interactive terminal study session supporting /reveal and clean Ctrl+C resume."""
    ask = prompt_fn or _prompt_fn
    state = client.start_or_resume_session(ingested_item_id)
    concept_names = {c.concept_id: f"{c.name} ({c.slug})" for c in state.target_concepts}

    if state.resumed:
        console.print(
            f"[cyan][INFO] 진행 중이던 세션({state.session_id})을 직전 질문부터 재개합니다.[/cyan]"
        )
        # Replay the most recent non-answer turn(s) leading up to current question
        recent_turns = [t for t in state.turns if t.turn_type != "user_answer"][-2:]
        for turn in recent_turns:
            render_turn(console, turn, concept_names)
    else:
        for turn in state.new_turns:
            render_turn(console, turn, concept_names)

    while state.status == "active":
        try:
            raw_input = ask("\n답변 입력 (/reveal: 해설 보기, /quit: 일시 중단) > ")
        except (KeyboardInterrupt, EOFError):
            console.print(
                f"\n[yellow][INFO] 세션이 체크포인트에 저장되었습니다. 아래 명령으로 재개하세요:\n"
                f"  dt study {ingested_item_id}[/yellow]"
            )
            return state

        cleaned = raw_input.strip()
        if not cleaned:
            console.print(
                "[dim]답변을 입력하거나 /reveal(해설 보기), /quit(중단)을 입력하세요.[/dim]"
            )
            continue

        lowered = cleaned.lower()
        if lowered in ("/quit", "/exit", "quit", "exit"):
            console.print(
                f"[yellow][INFO] 세션이 체크포인트에 저장되었습니다. 아래 명령으로 재개하세요:\n"
                f"  dt study {ingested_item_id}[/yellow]"
            )
            return state

        if lowered in ("/reveal", "reveal", "모름"):
            state = client.request_reveal(state.session_id)
        else:
            # 1st-layer local secret masking on user answer before leaving local machine
            sanitized_answer, masked_cnt = mask_secrets_in_text(cleaned)
            if masked_cnt > 0:
                console.print(
                    f"[yellow][INFO] 답변 내 민감정보 패턴 {masked_cnt}건을 "
                    "로컬에서 마스킹했습니다.[/yellow]"
                )
            state = client.submit_answer(state.session_id, sanitized_answer)

        for turn in state.new_turns:
            render_turn(console, turn, concept_names)

    if state.status == "completed":
        render_session_completion(console, state)
    return state


@app.callback()
def _root_callback() -> None:
    """03-deep_teaching 로컬 CLI."""


@app.command()
def version() -> None:
    """Print CLI version."""
    typer.echo("dt 0.1.0")


def _execute_commit(
    *,
    commit_ref: str | None,
    staged: bool,
    paths: list[str] | None,
    max_lines: int,
    msg: str | None,
    now: bool,
    api_url: str | None,
    token: str | None,
) -> None:
    console = _make_console()
    try:
        prepared = prepare_commit_ingest(
            cwd=Path.cwd(),
            commit_ref=commit_ref,
            staged=staged,
            user_note=msg,
            paths=paths,
            max_lines=max_lines,
        )
    except EmptyDiffInfo as exc:
        console.print(str(exc))
        raise typer.Exit(code=0) from None
    except NotAGitRepoError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None
    except ExcludedOnlyError as exc:
        files_str = ", ".join(escape(f) for f in exc.excluded_files)
        console.print(f"[yellow][INFO] {escape(str(exc))} 제외 파일: {files_str}[/yellow]")
        raise typer.Exit(code=1) from None
    except CollectorError as exc:
        console.print(f"[red][ERROR] {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None

    try:
        with _open_client(api_url, token) as client:
            resp = client.ingest_commit(prepared.request)
            render_ingest_summary(console, resp, prepared.masking_report)
            if now:
                if resp.queue_status == "skipped" or not resp.extracted_concepts:
                    console.print(
                        "[yellow][INFO] 학습 대상 개념이 없어 세션을 시작할 수 없습니다.[/yellow]"
                    )
                    raise typer.Exit(code=0)
                run_study_loop(client, console, resp.ingested_item_id)
    except (CLIConfigError, DTAPIError) as exc:
        console.print(f"[red][ERROR] {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None


def _execute_code(
    *,
    target_spec: str | None,
    max_lines: int,
    msg: str | None,
    now: bool,
    api_url: str | None,
    token: str | None,
) -> None:
    console = _make_console()
    try:
        prepared = prepare_code_ingest(
            cwd=Path.cwd(),
            target_spec=target_spec,
            user_note=msg,
            max_lines=max_lines,
        )
    except EmptyDiffInfo as exc:
        console.print(str(exc))
        raise typer.Exit(code=0) from None
    except NotAGitRepoError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None
    except ExcludedOnlyError as exc:
        files_str = ", ".join(escape(f) for f in exc.excluded_files)
        console.print(f"[yellow][INFO] {escape(str(exc))} 제외 파일: {files_str}[/yellow]")
        raise typer.Exit(code=1) from None
    except CollectorError as exc:
        console.print(f"[red][ERROR] {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None

    try:
        with _open_client(api_url, token) as client:
            resp = client.ingest_code(prepared.request)
            render_ingest_summary(console, resp, prepared.masking_report)
            if now:
                if resp.queue_status == "skipped" or not resp.extracted_concepts:
                    console.print(
                        "[yellow][INFO] 학습 대상 개념이 없어 세션을 시작할 수 없습니다.[/yellow]"
                    )
                    raise typer.Exit(code=0)
                run_study_loop(client, console, resp.ingested_item_id)
    except (CLIConfigError, DTAPIError) as exc:
        console.print(f"[red][ERROR] {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None


@app.command("commit")
def commit_cmd(
    commit_ref: Annotated[
        str | None,
        typer.Argument(help="분석할 커밋 SHA 또는 참조 (기본값: HEAD)"),
    ] = None,
    staged: Annotated[
        bool,
        typer.Option("--staged", help="스테이징된 변경분(git diff --cached) 수집"),
    ] = False,
    path: Annotated[
        list[str] | None,
        typer.Option(
            "--path",
            "-p",
            help="수집할 상대 파일/디렉터리 경로 필터 (복수 지정 가능)",
        ),
    ] = None,
    max_lines: Annotated[
        int,
        typer.Option(
            "--max-lines",
            min=MIN_DIFF_LINES_LIMIT,
            max=SERVER_MAX_DIFF_LINES,
            help=(
                f"수집 diff 최대 줄 수 상한 "
                f"(기본값: {DEFAULT_MAX_DIFF_LINES}, 최대: {SERVER_MAX_DIFF_LINES})"
            ),
        ),
    ] = DEFAULT_MAX_DIFF_LINES,
    msg: Annotated[
        str | None,
        typer.Option("--msg", "-m", help="학습 초점 메모 (우선순위 100 부여)"),
    ] = None,
    now: Annotated[
        bool,
        typer.Option("--now", help="등록 직후 터미널 학습 세션 즉시 시작"),
    ] = False,
    api_url: Annotated[str | None, typer.Option("--api-url", help="백엔드 API URL")] = None,
    token: Annotated[str | None, typer.Option("--token", help="API 토큰")] = None,
) -> None:
    """Git 커밋 또는 스테이징 diff를 로컬 마스킹 후 학습 대기열에 등록합니다."""
    _execute_commit(
        commit_ref=commit_ref,
        staged=staged,
        paths=path,
        max_lines=max_lines,
        msg=msg,
        now=now,
        api_url=api_url,
        token=token,
    )


@app.command("code")
def code_cmd(
    target_spec: Annotated[
        str | None,
        typer.Argument(help="파일 경로 또는 파일경로:시작-끝줄 (생략 시 워킹 트리 diff)"),
    ] = None,
    max_lines: Annotated[
        int,
        typer.Option(
            "--max-lines",
            min=MIN_DIFF_LINES_LIMIT,
            max=SERVER_MAX_DIFF_LINES,
            help=(
                f"수집 코드/diff 최대 줄 수 상한 "
                f"(기본값: {DEFAULT_MAX_DIFF_LINES}, 최대: {SERVER_MAX_DIFF_LINES})"
            ),
        ),
    ] = DEFAULT_MAX_DIFF_LINES,
    msg: Annotated[
        str | None,
        typer.Option("--msg", "-m", help="학습 초점 메모 (우선순위 100 부여)"),
    ] = None,
    now: Annotated[
        bool,
        typer.Option("--now", help="등록 직후 터미널 학습 세션 즉시 시작"),
    ] = False,
    api_url: Annotated[str | None, typer.Option("--api-url", help="백엔드 API URL")] = None,
    token: Annotated[str | None, typer.Option("--token", help="API 토큰")] = None,
) -> None:
    """지정 파일/줄 범위 코드 또는 워킹 트리 diff를 로컬 마스킹 후 등록합니다."""
    _execute_code(
        target_spec=target_spec,
        max_lines=max_lines,
        msg=msg,
        now=now,
        api_url=api_url,
        token=token,
    )


@app.command("list")
def list_cmd(
    status_filter: Annotated[
        Literal["pending", "in_progress", "completed", "skipped", "all"],
        typer.Option("--status", "-s", help="조회할 대기열 상태"),
    ] = "pending",
    limit: Annotated[
        int,
        typer.Option("--limit", "-n", min=1, max=100, help="최대 조회 건수"),
    ] = 20,
    api_url: Annotated[str | None, typer.Option("--api-url", help="백엔드 API URL")] = None,
    token: Annotated[str | None, typer.Option("--token", help="API 토큰")] = None,
) -> None:
    """우선순위 순 학습 대기열과 자동 스킵 집계를 출력합니다."""
    console = _make_console()
    try:
        with _open_client(api_url, token) as client:
            queue = client.list_queue(status_filter=status_filter, limit=limit)
            render_queue_table(console, queue)
    except (CLIConfigError, DTAPIError) as exc:
        console.print(f"[red][ERROR] {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None


@app.command("study")
def study_cmd(
    item_id: Annotated[
        str | None,
        typer.Argument(help="학습할 항목 UUID(또는 앞 8자리). 생략 시 최우선 항목 자동 선택"),
    ] = None,
    api_url: Annotated[str | None, typer.Option("--api-url", help="백엔드 API URL")] = None,
    token: Annotated[str | None, typer.Option("--token", help="API 토큰")] = None,
) -> None:
    """터미널에서 적응형 2단계 심화 학습 세션을 진행하거나 재개합니다."""
    console = _make_console()
    try:
        with _open_client(api_url, token) as client:
            resolved_id = _resolve_item_id(client, item_id)
            if resolved_id is None:
                console.print("[dim][INFO] 대기 중인 학습 항목이 없습니다.[/dim]")
                raise typer.Exit(code=0)
            run_study_loop(client, console, resolved_id)
    except (CLIConfigError, DTAPIError) as exc:
        console.print(f"[red][ERROR] {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None


@app.command("status")
def status_cmd(
    domain: Annotated[str | None, typer.Option("--domain", "-d", help="도메인 필터")] = None,
    status_filter: Annotated[
        MasteryStatus | None,
        typer.Option("--status", "-s", help="이해도 상태 필터 (pass/partial/fail/unknown)"),
    ] = None,
    api_url: Annotated[str | None, typer.Option("--api-url", help="백엔드 API URL")] = None,
    token: Annotated[str | None, typer.Option("--token", help="API 토큰")] = None,
) -> None:
    """도메인·개념별 이해도 현황(○/△/×/?)과 재발·복습 알림을 출력합니다."""
    console = _make_console()
    try:
        with _open_client(api_url, token) as client:
            overview = client.get_mastery(domain=domain, status_filter=status_filter)
            render_mastery_status(console, overview)
    except (CLIConfigError, DTAPIError) as exc:
        console.print(f"[red][ERROR] {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None


_commit_alias_app = typer.Typer(name="dt-commit", add_completion=False)
_commit_alias_app.command()(commit_cmd)

_code_alias_app = typer.Typer(name="dt-code", add_completion=False)
_code_alias_app.command()(code_cmd)


def commit_entrypoint() -> None:
    """Alias entrypoint for `dt-commit`."""
    _commit_alias_app()


def code_entrypoint() -> None:
    """Alias entrypoint for `dt-code`."""
    _code_alias_app()
