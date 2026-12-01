"""Local dt CLI entrypoint (skeleton for M1.1; full commands implemented in M1.6)."""

import typer

app = typer.Typer(
    name="dt",
    help="03-deep_teaching 로컬 CLI — diff/코드 수집 및 터미널 적응형 학습",
    no_args_is_help=True,
)


@app.callback()
def _root_callback() -> None:
    """03-deep_teaching 로컬 CLI."""


@app.command()
def version() -> None:
    """Print CLI version."""
    typer.echo("dt 0.1.0")


def commit_entrypoint() -> None:
    """Alias entrypoint for `dt-commit`."""
    typer.echo("dt-commit: M1.6에서 구현 예정입니다.")


def code_entrypoint() -> None:
    """Alias entrypoint for `dt-code`."""
    typer.echo("dt-code: M1.6에서 구현 예정입니다.")
