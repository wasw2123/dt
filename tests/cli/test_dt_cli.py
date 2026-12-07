"""Layer 3 CLI tests: zero-leak local pre-masking proof, PRD 5.1 edge cases, and study loop."""

import json
import shutil
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from dt_cli import config as cli_config
from dt_cli import main as cli_main
from dt_cli.api_client import DTAPIClient
from dt_cli.config import CLIConfig, CLIConfigError, load_cli_config
from dt_cli.git_collector import CollectorError, validate_git_ref
from dt_shared.sanitizer import sanitize_diff

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolate_cli_default_config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent CLI unit tests from ever reading the developer's real ~/.config/dt/config.toml."""
    monkeypatch.setattr(cli_config, "DEFAULT_CONFIG_PATH", tmp_path / "isolated-config.toml")


def _git(repo: Path, *args: str) -> str:
    git_bin = shutil.which("git")
    assert git_bin is not None
    proc = subprocess.run(  # noqa: S603 (test helper invoking resolved git binary)
        [git_bin, *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "dev@example.com")
    _git(path, "config", "user.name", "Test Dev")
    return path


def _install_mock_client(
    monkeypatch: pytest.MonkeyPatch,
    handler: httpx.MockTransport,
) -> None:
    def _factory(cfg: CLIConfig) -> DTAPIClient:
        return DTAPIClient(cfg, transport=handler)

    monkeypatch.setattr(cli_main, "_client_factory", _factory)


def test_cli_config_priority_and_url_scheme_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        'api_url = "https://from-file.example"\napi_token = "dt_live_from_file"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("DT_API_URL", raising=False)
    monkeypatch.delenv("DT_API_TOKEN", raising=False)

    loaded = load_cli_config(config_path=cfg_file)
    assert loaded.api_url == "https://from-file.example"
    assert loaded.require_token() == "dt_live_from_file"

    monkeypatch.setenv("DT_API_URL", "http://localhost:8000/")
    monkeypatch.setenv("DT_API_TOKEN", "dt_live_from_env")
    env_loaded = load_cli_config(config_path=cfg_file)
    assert env_loaded.api_url == "http://localhost:8000"
    assert env_loaded.require_token() == "dt_live_from_env"

    with pytest.raises(CLIConfigError):
        load_cli_config(api_url_override="file:///etc/passwd", config_path=cfg_file)

    with pytest.raises(CollectorError):
        validate_git_ref("--output=/tmp/evil")
    with pytest.raises(CollectorError):
        validate_git_ref("HEAD; rm -rf /")


def test_dt_commit_local_pre_masking_proves_zero_secrets_on_http_wire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_temp_git_repo(tmp_path / "repo")
    # Remote URL contains embedded credentials that must NEVER leak
    _git(
        repo,
        "remote",
        "add",
        "origin",
        "https://ghuser:RemotePatSecret99@github.com/wasw2123/demo.git",
    )

    (repo / "app").mkdir()
    (repo / "app" / "db_auth.py").write_text(
        'DATABASE_URL = "postgresql://admin:SuperLeakDB99!@db.internal:5432/prod"\n'
        'OPENAI_KEY = "sk-proj-fakekey9876543210abcdef"\n'
        'GH_PAT = "ghp_FakeToken1234567890abcdef123456"\n'
        'AWS_KEY = "AKIAIOSFODNN7EXAMPLE"\n'
        "\n"
        "def load_orders(user_id: int) -> str:\n"
        '    return f"SELECT * FROM orders WHERE user_id = {user_id}"\n',
        encoding="utf-8",
    )
    (repo / ".env").write_text(
        "MASTER_SECRET=DoNotEverSendEnvValue\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(
        repo,
        "commit",
        "-m",
        "feat: add auth helper with Bearer eyJhbGciOi.fakejwt.sig12345",
    )

    captured_raw_bodies: list[str] = []
    item_id = uuid.uuid4()
    concept_id = uuid.uuid4()

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/ingest/commit"
        assert request.headers["Authorization"] == "Bearer dt_live_testtoken"
        captured_raw_bodies.append(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "ingested_item_id": str(item_id),
                "already_ingested": False,
                "queue_status": "pending",
                "priority_score": 100,
                "skip_reason": None,
                "extracted_concepts": [
                    {
                        "concept_id": str(concept_id),
                        "slug": "db-composite-index-column-order",
                        "name": "복합 인덱스 컬럼 순서",
                        "domain": "db-sql",
                        "mastery_status": "fail",
                        "regression_detected": False,
                    }
                ],
                "masking_report": {
                    "original_file_count": 1,
                    "kept_file_count": 1,
                    "excluded_files": [],
                    "dropped_by_file_limit": [],
                    "original_line_count": 12,
                    "final_line_count": 12,
                    "truncated_lines": False,
                    "masked_secret_count": 0,
                },
            },
        )

    _install_mock_client(monkeypatch, httpx.MockTransport(_handler))
    monkeypatch.chdir(repo)

    result = runner.invoke(
        cli_main.app,
        [
            "commit",
            "--msg",
            "확인 필요 api_key=sk-note1234567890abcdef",
            "--api-url",
            "http://test-backend",
            "--token",
            "dt_live_testtoken",
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(captured_raw_bodies) == 1

    raw_wire = captured_raw_bodies[0]
    forbidden_secrets = [
        "SuperLeakDB99!",
        "sk-proj-fakekey9876543210abcdef",
        "ghp_FakeToken1234567890abcdef123456",
        "AKIAIOSFODNN7EXAMPLE",
        "DoNotEverSendEnvValue",
        "eyJhbGciOi.fakejwt.sig12345",
        "RemotePatSecret99",
        "sk-note1234567890abcdef",
    ]
    for secret in forbidden_secrets:
        assert secret not in raw_wire, f"LEAKED SECRET ON HTTP WIRE: {secret}"

    payload = json.loads(raw_wire)
    assert payload["repo_name"] == "wasw2123/demo"
    assert payload["client_masking_report"]["excluded_files"] == [".env"]
    assert payload["client_masking_report"]["masked_secret_count"] >= 4
    assert any(ctx["symbol_name"] == "load_orders" for ctx in payload["file_contexts"])

    # Verify backend 2nd-layer sanitize_diff is strictly idempotent on the wire diff
    second_diff, second_report = sanitize_diff(payload["diff_text"])
    assert second_diff == payload["diff_text"]
    assert second_report.masked_secret_count == 0


def test_prd_5_1_edge_cases_non_git_empty_diff_excluded_only_and_external_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network_calls = 0

    def _forbid_network(_request: httpx.Request) -> httpx.Response:
        nonlocal network_calls
        network_calls += 1
        return httpx.Response(500)

    _install_mock_client(monkeypatch, httpx.MockTransport(_forbid_network))

    # 1) Outside Git repo: dt commit must print exact PRD message & exit 1 with 0 HTTP calls
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    monkeypatch.chdir(non_git)
    res_non_git = runner.invoke(
        cli_main.app,
        ["commit", "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_non_git.exit_code == 1
    assert "[ERROR] Git 저장소가 아닙니다." in res_non_git.output
    assert network_calls == 0

    # 2) dt code on excluded file (.env / uppercase .PEM) blocked locally BEFORE network
    (non_git / ".env").write_text("SECRET=123\n", encoding="utf-8")
    (non_git / "tls.PEM").write_text("PRIVATE KEY\n", encoding="utf-8")
    res_env = runner.invoke(
        cli_main.app,
        ["code", ".env", "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_env.exit_code == 1
    res_pem = runner.invoke(
        cli_main.app,
        ["code", "tls.PEM", "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_pem.exit_code == 1
    assert network_calls == 0

    # 3) dt code <file>:<start>-<end> OUTSIDE Git repo succeeds and masks inline secrets
    sample_py = non_git / "snippet.py"
    sample_py.write_text(
        "line1 = 1\n"
        'db = "postgresql://u:Line2Secret!@host/db"\n'
        "def target():\n"
        "    return 42\n"
        "line5 = 5\n",
        encoding="utf-8",
    )
    code_bodies: list[str] = []
    item_id = uuid.uuid4()

    def _code_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/ingest/code"
        code_bodies.append(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "ingested_item_id": str(item_id),
                "already_ingested": False,
                "queue_status": "pending",
                "priority_score": 100,
                "skip_reason": None,
                "extracted_concepts": [],
                "masking_report": {"masked_secret_count": 0},
            },
        )

    _install_mock_client(monkeypatch, httpx.MockTransport(_code_handler))
    res_code = runner.invoke(
        cli_main._code_alias_app,
        [
            "snippet.py:2-4",
            "--msg",
            "코드 확인",
            "--api-url",
            "http://test",
            "--token",
            "dt_live_tok",
        ],
    )
    assert res_code.exit_code == 0, res_code.output
    assert len(code_bodies) == 1
    assert "Line2Secret!" not in code_bodies[0]
    assert "line1 = 1" not in code_bodies[0]
    assert "def target():" in code_bodies[0]

    # 4) Inside Git repo: empty staged diff exits 0; excluded-only commit exits 1
    repo = _init_temp_git_repo(tmp_path / "edge_repo")
    (repo / ".env").write_text("KEY=abc\n", encoding="utf-8")
    _git(repo, "add", ".env")
    _git(repo, "commit", "-m", "env only")
    monkeypatch.chdir(repo)

    _install_mock_client(monkeypatch, httpx.MockTransport(_forbid_network))
    res_empty_staged = runner.invoke(
        cli_main.app,
        ["commit", "--staged", "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_empty_staged.exit_code == 0
    assert "[INFO] 변경 사항이 없습니다." in res_empty_staged.output

    res_excl_commit = runner.invoke(
        cli_main._commit_alias_app,
        ["--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_excl_commit.exit_code == 1
    assert ".env" in res_excl_commit.output
    assert network_calls == 0


def test_dt_list_status_and_interactive_study_reveal_masking_and_quit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_iso = datetime.now(UTC).isoformat()
    item_id = uuid.UUID("12345678-1111-2222-3333-444444444444")
    session_id = uuid.UUID("aaaaaaaa-1111-2222-3333-444444444444")
    concept_id = uuid.UUID("bbbbbbbb-1111-2222-3333-444444444444")
    submitted_answers: list[str] = []

    def _turn(
        idx: int,
        ttype: str,
        content: str,
        *,
        level: int = 0,
        rubric: dict[str, object] | None = None,
        citations: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        return {
            "id": str(uuid.uuid4()),
            "concept_id": str(concept_id),
            "turn_index": idx,
            "turn_type": ttype,
            "drilldown_level": level,
            "content": content,
            "rubric_result": rubric,
            "citations": citations or [],
            "token_usage": None,
            "created_at": now_iso,
        }

    def _session_payload(
        *,
        status: str,
        new_turns: list[dict[str, object]],
        current_question: str | None,
        concept_status: str,
    ) -> dict[str, object]:
        return {
            "session_id": str(session_id),
            "ingested_item_id": str(item_id),
            "status": status,
            "resumed": False,
            "current_concept_index": 1 if status == "completed" else 0,
            "total_concepts": 1,
            "target_concepts": [
                {
                    "concept_id": str(concept_id),
                    "slug": "http-cors-vs-csrf-preflight",
                    "domain": "http-security",
                    "name": "CORS와 CSRF 구분",
                    "current_status": concept_status,
                }
            ],
            "current_question": current_question,
            "new_turns": new_turns,
            "turns": new_turns,
            "started_at": now_iso,
            "completed_at": now_iso if status == "completed" else None,
        }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/queue":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": str(item_id),
                            "source_type": "cli_commit",
                            "repo_name": "wasw2123/03-deep_teaching",
                            "commit_sha": "abc1234",
                            "commit_message": "cors check",
                            "user_note": "CORS 설정 확인",
                            "queue_status": "pending",
                            "priority_score": 100,
                            "skip_reason": None,
                            "extracted_concepts": [
                                {
                                    "concept_id": str(concept_id),
                                    "slug": "http-cors-vs-csrf-preflight",
                                    "name": "CORS와 CSRF 구분",
                                    "domain": "http-security",
                                    "mastery_status": "fail",
                                    "regression_detected": False,
                                }
                            ],
                            "masking_report": {},
                            "created_at": now_iso,
                        }
                    ],
                    "pending_count": 1,
                    "skipped_count": 2,
                    "skipped_by_reason": {"docs_or_config_only": 2},
                },
            )
        if request.url.path == "/api/v1/mastery":
            return httpx.Response(
                200,
                json={
                    "total_concepts": 1,
                    "pass_count": 0,
                    "partial_count": 0,
                    "fail_count": 1,
                    "unknown_count": 0,
                    "regression_alert_count": 1,
                    "review_due_count": 1,
                    "domains": [
                        {
                            "domain": "http-security",
                            "total": 1,
                            "pass_count": 0,
                            "partial_count": 0,
                            "fail_count": 1,
                            "unknown_count": 0,
                            "regression_count": 1,
                            "review_due_count": 1,
                        }
                    ],
                    "weak_concepts": [
                        {
                            "concept_id": str(concept_id),
                            "slug": "http-cors-vs-csrf-preflight",
                            "domain": "http-security",
                            "name": "CORS와 CSRF 구분",
                            "summary": "요약",
                            "status": "fail",
                            "pass_streak": 0,
                            "regression_flagged": True,
                            "review_due": True,
                            "last_note": "Preflight 설명 필요",
                            "recent_feedback_count": 2,
                        }
                    ],
                    "alerts": [],
                    "concepts": [],
                },
            )
        if request.url.path == "/api/v1/sessions" and request.method == "POST":
            return httpx.Response(
                200,
                json=_session_payload(
                    status="active",
                    new_turns=[
                        _turn(0, "brief_explain", "CORS는 응답 읽기 차단 정책입니다."),
                        _turn(1, "question", "단순 form POST가 서버에 도달하는지 설명하세요."),
                    ],
                    current_question="단순 form POST가 서버에 도달하는지 설명하세요.",
                    concept_status="fail",
                ),
            )
        if request.url.path == f"/api/v1/sessions/{session_id}/reveal":
            return httpx.Response(
                200,
                json=_session_payload(
                    status="active",
                    new_turns=[
                        _turn(2, "deep_explain_code", "1차 코드 맥락 상세 해설입니다.", level=1),
                        _turn(3, "question", "보완 질문입니다.", level=1),
                    ],
                    current_question="보완 질문입니다.",
                    concept_status="fail",
                ),
            )
        if request.url.path == f"/api/v1/sessions/{session_id}/answer":
            body = json.loads(request.content.decode("utf-8"))
            submitted_answers.append(body["answer"])
            return httpx.Response(
                200,
                json=_session_payload(
                    status="completed",
                    new_turns=[
                        _turn(
                            4,
                            "grade_feedback",
                            "정확히 이해했습니다.",
                            level=1,
                            rubric={
                                "grade": "pass",
                                "matched_points": ["단순 form POST 도달"],
                                "missing_points": [],
                                "misconceptions": [],
                                "citations_unverified": False,
                            },
                            citations=[
                                {
                                    "chunk_id": "11111111-1111-1111-1111-111111111111",
                                    "source_name": "MDN Web Docs",
                                    "section_title": "CORS and CSRF",
                                    "source_url": "https://developer.mozilla.org/en-US/docs/Web/HTTP/CORS",
                                }
                            ],
                        )
                    ],
                    current_question=None,
                    concept_status="pass",
                ),
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    _install_mock_client(monkeypatch, httpx.MockTransport(_handler))

    # 1) dt list
    res_list = runner.invoke(
        cli_main.app,
        ["list", "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_list.exit_code == 0, res_list.output
    assert "12345678" in res_list.output
    assert "docs_or_config_only=2" in res_list.output

    # 2) dt status
    res_status = runner.invoke(
        cli_main.app,
        ["status", "--api-url", "http://test", "--token", "dt_live_tok"],
        env={"COLUMNS": "120"},
    )
    assert res_status.exit_code == 0, res_status.output
    assert "http-security" in res_status.output
    assert "http-cors-vs-csrf-preflight" in res_status.output

    # 3) dt study using short 8-char prefix -> /reveal -> answer with secret (pre-masked!) -> pass
    inputs = iter(
        [
            "/reveal",
            "단순 form POST는 도달합니다 postgresql://admin:AnsSecret55@prod/db",
        ]
    )
    monkeypatch.setattr(cli_main, "_prompt_fn", lambda _msg: next(inputs))

    res_study = runner.invoke(
        cli_main.app,
        ["study", "12345678", "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_study.exit_code == 0, res_study.output
    assert len(submitted_answers) == 1
    assert "AnsSecret55" not in submitted_answers[0]
    assert "[REDACTED]" in submitted_answers[0]
    assert "MDN Web Docs" in res_study.output
    assert "학습 완료" in res_study.output

    # 4) Ctrl+C during study loop exits cleanly with resume hint
    def _raise_interrupt(_msg: str) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_main, "_prompt_fn", _raise_interrupt)
    res_interrupt = runner.invoke(
        cli_main.app,
        ["study", str(item_id), "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_interrupt.exit_code == 0
    assert f"dt study {item_id}" in res_interrupt.output


def test_dt_commit_path_filter_max_lines_and_pathspec_security(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify --path filtering, path-scoped commit_sha separation, --max-lines, and security."""
    repo = _init_temp_git_repo(tmp_path / "multi_file_repo")
    (repo / "src").mkdir()
    (repo / "src" / "alpha.py").write_text(
        "\n".join(f"alpha_{i} = {i}" for i in range(90)) + "\n",
        encoding="utf-8",
    )
    (repo / "src" / "beta.py").write_text(
        "\n".join(f"beta_{i} = {i}" for i in range(90)) + "\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add alpha and beta")
    monkeypatch.chdir(repo)

    captured_payloads: list[dict[str, object]] = []

    def _capture_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        return httpx.Response(
            200,
            json={
                "ingested_item_id": str(uuid.uuid4()),
                "already_ingested": False,
                "queue_status": "pending",
                "priority_score": 60,
                "skip_reason": None,
                "extracted_concepts": [],
                "masking_report": {"masked_secret_count": 0},
            },
        )

    _install_mock_client(monkeypatch, httpx.MockTransport(_capture_handler))

    # 1) Full commit with --max-lines 80 -> fair-share keeps BOTH alpha.py and beta.py
    res_capped = runner.invoke(
        cli_main.app,
        [
            "commit",
            "--max-lines",
            "80",
            "--api-url",
            "http://test",
            "--token",
            "dt_live_tok",
        ],
    )
    assert res_capped.exit_code == 0, res_capped.output
    assert "줄 수 상한(80줄)" in res_capped.output
    assert "--max-lines 2000" in res_capped.output
    assert len(captured_payloads) == 1
    full_sha = str(captured_payloads[0]["commit_sha"])
    full_diff = str(captured_payloads[0]["diff_text"])
    assert "diff --git a/src/alpha.py" in full_diff
    assert "diff --git a/src/beta.py" in full_diff
    assert len(full_diff.splitlines()) <= 80

    # 2) Path-filtered commit (--path src/beta.py) -> includes only beta.py and distinct scoped SHA
    res_beta = runner.invoke(
        cli_main.app,
        [
            "commit",
            "--path",
            "src/beta.py",
            "--api-url",
            "http://test",
            "--token",
            "dt_live_tok",
        ],
    )
    assert res_beta.exit_code == 0, res_beta.output
    assert len(captured_payloads) == 2
    beta_sha = str(captured_payloads[1]["commit_sha"])
    beta_diff = str(captured_payloads[1]["diff_text"])
    assert beta_sha != full_sha
    assert beta_sha.startswith(f"{full_sha[:40]}-p-")
    assert "diff --git a/src/beta.py" in beta_diff
    assert "diff --git a/src/alpha.py" not in beta_diff
    assert "[paths: src/beta.py]" in str(captured_payloads[1]["commit_message"])

    # 3) Repeating same --path produces deterministic identical commit_sha (idempotent!)
    res_beta_again = runner.invoke(
        cli_main.app,
        [
            "commit",
            "-p",
            "./src/beta.py",
            "--api-url",
            "http://test",
            "--token",
            "dt_live_tok",
        ],
    )
    assert res_beta_again.exit_code == 0, res_beta_again.output
    assert str(captured_payloads[2]["commit_sha"]) == beta_sha

    # 4) Security negative tests: option injection, magic pathspec, traversal, absolute, .env
    for bad_path in ("--output=/tmp/x", ":(icase)src", "../secret.py", "/etc/passwd", ".env"):
        res_bad = runner.invoke(
            cli_main.app,
            [
                "commit",
                "--path",
                bad_path,
                "--api-url",
                "http://test",
                "--token",
                "dt_live_tok",
            ],
        )
        assert res_bad.exit_code != 0, f"Expected failure for {bad_path!r}"

    # 5) Out-of-bounds --max-lines rejected by CLI option validator
    res_too_high = runner.invoke(
        cli_main.app,
        [
            "commit",
            "--max-lines",
            "5000",
            "--api-url",
            "http://test",
            "--token",
            "dt_live_tok",
        ],
    )
    assert res_too_high.exit_code != 0
    assert len(captured_payloads) == 3  # None of the invalid invocations hit the network


def test_cli_code_collector_enforces_file_size_limit_and_caps_max_diff_chars(
    tmp_path: Path,
) -> None:
    from dt_cli.git_collector import CollectorError, prepare_code_ingest
    from dt_shared.schemas import MAX_DIFF_CHARS

    # 1) > 5 MiB file is rejected cleanly with CollectorError before reading into RAM
    huge_file = tmp_path / "huge.py"
    huge_file.write_bytes(b"x" * (5 * 1024 * 1024 + 128))
    with pytest.raises(CollectorError, match="5MB"):
        prepare_code_ingest(cwd=tmp_path, target_spec="huge.py")

    # 2) Long lines exceeding MAX_DIFF_CHARS (200k) under max_lines=2000 trim cleanly
    #    without raising raw pydantic.ValidationError
    wide_file = tmp_path / "wide.py"
    wide_file.write_text(
        "\n".join(f'line_{i} = "{"a" * 180}"' for i in range(1500)) + "\n",
        encoding="utf-8",
    )
    prepared = prepare_code_ingest(cwd=tmp_path, target_spec="wide.py", max_lines=2000)
    assert len(prepared.request.diff_or_code_text) <= MAX_DIFF_CHARS
    assert prepared.masking_report.truncated_lines is True


def test_cli_init_metrics_skip_and_multiline_abandon_study(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_iso = datetime.now(UTC).isoformat()
    item_id = uuid.UUID("11111111-2222-3333-4444-555555555555")
    session_id = uuid.UUID("99999999-2222-3333-4444-555555555555")
    concept_id = uuid.UUID("88888888-2222-3333-4444-555555555555")
    actions_seen: list[tuple[str, str, object]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body: object = json.loads(request.content.decode("utf-8")) if request.content else None
        actions_seen.append((request.method, request.url.path, body))

        if request.url.path == "/api/v1/me":
            return httpx.Response(
                200,
                json={"id": "u-1", "email": "owner@deep-teaching.local", "auth_provider": "local"},
            )
        if request.url.path == "/api/v1/metrics/usage":
            return httpx.Response(
                200,
                json={
                    "window_days": 14,
                    "session_count": 3,
                    "completed_session_count": 2,
                    "turn_count": 12,
                    "llm_calls": 9,
                    "prompt_tokens": 5000,
                    "completion_tokens": 1200,
                    "total_tokens": 6200,
                    "total_latency_ms": 8400,
                    "estimated_usd": 0.0215,
                    "by_model": [
                        {
                            "model": "gpt-5.5",
                            "llm_calls": 5,
                            "prompt_tokens": 3000,
                            "completion_tokens": 800,
                            "total_tokens": 3800,
                            "total_latency_ms": 6000,
                            "estimated_usd": 0.0155,
                        }
                    ],
                },
            )
        if request.url.path == f"/api/v1/metrics/sessions/{session_id}":
            return httpx.Response(
                200,
                json={
                    "session_id": str(session_id),
                    "ingested_item_id": str(item_id),
                    "status": "completed",
                    "turn_count": 4,
                    "llm_calls": 3,
                    "prompt_tokens": 2000,
                    "completion_tokens": 500,
                    "total_tokens": 2500,
                    "total_latency_ms": 3200,
                    "estimated_usd": 0.0101,
                    "by_stage": [
                        {
                            "turn_type": "grade_feedback",
                            "turn_count": 1,
                            "llm_calls": 1,
                            "prompt_tokens": 1200,
                            "completion_tokens": 300,
                            "total_tokens": 1500,
                            "total_latency_ms": 2100,
                            "avg_latency_ms": 2100,
                            "estimated_usd": 0.006,
                        }
                    ],
                    "by_model": [],
                },
            )
        if request.url.path == f"/api/v1/queue/{item_id}/skip":
            return httpx.Response(
                200,
                json={
                    "id": str(item_id),
                    "source_type": "cli_commit",
                    "queue_status": "skipped",
                    "priority_score": 85,
                    "skip_reason": "manual_skip",
                    "extracted_concepts": [],
                    "masking_report": {},
                    "created_at": now_iso,
                },
            )
        if request.url.path == f"/api/v1/queue/{item_id}/restore":
            return httpx.Response(
                200,
                json={
                    "id": str(item_id),
                    "source_type": "cli_commit",
                    "queue_status": "pending",
                    "priority_score": 85,
                    "skip_reason": None,
                    "extracted_concepts": [],
                    "masking_report": {},
                    "created_at": now_iso,
                },
            )
        if request.url.path == "/api/v1/sessions":
            return httpx.Response(
                200,
                json={
                    "session_id": str(session_id),
                    "ingested_item_id": str(item_id),
                    "status": "active",
                    "resumed": False,
                    "current_concept_index": 0,
                    "total_concepts": 1,
                    "target_concepts": [
                        {
                            "concept_id": str(concept_id),
                            "slug": "db-composite-index-column-order",
                            "domain": "db-sql",
                            "name": "복합 인덱스 컬럼 순서",
                            "current_status": "unknown",
                        }
                    ],
                    "current_question": "선행 컬럼 원칙을 설명하세요.",
                    "new_turns": [
                        {
                            "id": str(uuid.uuid4()),
                            "concept_id": str(concept_id),
                            "turn_index": 0,
                            "turn_type": "question",
                            "drilldown_level": 0,
                            "content": "선행 컬럼 원칙을 설명하세요.",
                            "rubric_result": None,
                            "citations": [],
                            "token_usage": None,
                            "created_at": now_iso,
                        }
                    ],
                    "turns": [],
                    "started_at": now_iso,
                    "completed_at": None,
                },
            )
        if request.url.path == f"/api/v1/sessions/{session_id}/answer":
            return httpx.Response(
                200,
                json={
                    "session_id": str(session_id),
                    "ingested_item_id": str(item_id),
                    "status": "active",
                    "resumed": False,
                    "current_concept_index": 0,
                    "total_concepts": 1,
                    "target_concepts": [
                        {
                            "concept_id": str(concept_id),
                            "slug": "db-composite-index-column-order",
                            "domain": "db-sql",
                            "name": "복합 인덱스 컬럼 순서",
                            "current_status": "partial",
                        }
                    ],
                    "current_question": "보완 질문입니다.",
                    "new_turns": [],
                    "turns": [],
                    "started_at": now_iso,
                    "completed_at": None,
                },
            )
        if request.url.path == f"/api/v1/sessions/{session_id}/abandon":
            return httpx.Response(
                200,
                json={
                    "session_id": str(session_id),
                    "ingested_item_id": str(item_id),
                    "status": "abandoned",
                    "resumed": False,
                    "current_concept_index": 0,
                    "total_concepts": 1,
                    "target_concepts": [],
                    "current_question": None,
                    "new_turns": [],
                    "turns": [],
                    "started_at": now_iso,
                    "completed_at": now_iso,
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    monkeypatch.setattr(
        cli_main,
        "_client_factory",
        lambda cfg: DTAPIClient(cfg, transport=httpx.MockTransport(_handler)),
    )

    runner = CliRunner()
    cfg_file = tmp_path / "config.toml"

    # 1) dt init writes 0600 TOML and verifies /api/v1/me
    res_init = runner.invoke(
        cli_main.app,
        [
            "init",
            "--api-url",
            "http://test",
            "--token",
            "dt_live_init_test_token_1234567890",
            "--config-path",
            str(cfg_file),
        ],
    )
    assert res_init.exit_code == 0, res_init.output
    assert cfg_file.is_file()
    assert (cfg_file.stat().st_mode & 0o777) == 0o600
    assert "owner@deep-teaching.local" in res_init.output

    # 2) dt metrics (usage + per-session)
    res_usage = runner.invoke(
        cli_main.app,
        ["metrics", "--days", "14", "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_usage.exit_code == 0, res_usage.output
    assert "6,200" in res_usage.output
    assert "gpt-5.5" in res_usage.output

    res_sess_m = runner.invoke(
        cli_main.app,
        [
            "metrics",
            "--session",
            str(session_id),
            "--api-url",
            "http://test",
            "--token",
            "dt_live_tok",
        ],
    )
    assert res_sess_m.exit_code == 0, res_sess_m.output
    assert "grade_feedback" in res_sess_m.output

    # 3) dt skip & dt skip --restore
    res_skip = runner.invoke(
        cli_main.app,
        ["skip", str(item_id), "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_skip.exit_code == 0, res_skip.output
    res_restore = runner.invoke(
        cli_main.app,
        [
            "skip",
            str(item_id),
            "--restore",
            "--api-url",
            "http://test",
            "--token",
            "dt_live_tok",
        ],
    )
    assert res_restore.exit_code == 0, res_restore.output

    # 4) dt study multiline (/multi ... /end) + /abandon
    inputs = iter(
        [
            "/multi",
            "첫째 줄: 등호 조건 선행",
            "둘째 줄: 정렬 조건 후행",
            "/end",
            "/abandon",
        ]
    )
    monkeypatch.setattr(cli_main, "_prompt_fn", lambda _msg: next(inputs))
    res_study = runner.invoke(
        cli_main.app,
        ["study", str(item_id), "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_study.exit_code == 0, res_study.output
    answer_calls = [b for m, p, b in actions_seen if m == "POST" and p.endswith("/answer")]
    assert len(answer_calls) == 1
    assert answer_calls[0] == {"answer": "첫째 줄: 등호 조건 선행\n둘째 줄: 정렬 조건 후행"}
    assert any(m == "POST" and p.endswith("/abandon") for m, p, _ in actions_seen)


def test_cli_study_ask_local_secret_masking_and_idempotent_tradeoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item_id = uuid.uuid4()
    session_id = uuid.uuid4()
    concept_id = uuid.uuid4()
    now_iso = "2026-12-07T04:10:00Z"
    wire_calls: list[tuple[str, str, dict[str, object] | None]] = []
    tradeoff_count = 0

    base_session: dict[str, object] = {
        "session_id": str(session_id),
        "ingested_item_id": str(item_id),
        "status": "active",
        "resumed": False,
        "current_concept_index": 0,
        "total_concepts": 1,
        "target_concepts": [
            {
                "concept_id": str(concept_id),
                "slug": "db-composite-index-column-order",
                "domain": "db-sql",
                "name": "복합 인덱스 컬럼 순서",
                "current_status": "partial",
                "code_evidence": "ix_orders_user_created",
            }
        ],
        "current_question": "선행 컬럼 기준을 설명하세요.",
        "started_at": now_iso,
        "completed_at": None,
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal tradeoff_count
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        wire_calls.append((request.method, request.url.path, body))

        if request.url.path == "/api/v1/sessions":
            q_turn = {
                "id": str(uuid.uuid4()),
                "concept_id": str(concept_id),
                "turn_index": 0,
                "turn_type": "question",
                "drilldown_level": 0,
                "content": "선행 컬럼 기준을 설명하세요.",
                "rubric_result": None,
                "citations": [],
                "token_usage": None,
                "created_at": now_iso,
            }
            return httpx.Response(
                200, json={**base_session, "new_turns": [q_turn], "turns": [q_turn]}
            )

        if request.url.path == f"/api/v1/sessions/{session_id}/ask":
            assert isinstance(body, dict)
            q_text = str(body.get("question") or "")
            ask_turn = {
                "id": str(uuid.uuid4()),
                "concept_id": str(concept_id),
                "turn_index": 1,
                "turn_type": "followup_qa",
                "drilldown_level": 0,
                "content": "부분 인덱스는 WHERE 조건을 만족하는 행만 색인합니다.",
                "rubric_result": {"question": q_text},
                "citations": [],
                "token_usage": None,
                "created_at": now_iso,
            }
            return httpx.Response(
                200,
                json={**base_session, "new_turns": [ask_turn], "turns": [ask_turn]},
            )

        if request.url.path == f"/api/v1/sessions/{session_id}/tradeoff":
            tradeoff_count += 1
            if tradeoff_count == 1:
                to_turn = {
                    "id": str(uuid.uuid4()),
                    "concept_id": str(concept_id),
                    "turn_index": 2,
                    "turn_type": "tradeoff_extra",
                    "drilldown_level": 0,
                    "content": (
                        "인덱스 과다 생성은 INSERT/UPDATE 쓰기 증폭과 "
                        "VACUUM 부하를 키웁니다."
                    ),
                    "rubric_result": None,
                    "citations": [],
                    "token_usage": None,
                    "created_at": now_iso,
                }
                return httpx.Response(
                    200,
                    json={**base_session, "new_turns": [to_turn], "turns": [to_turn]},
                )
            return httpx.Response(
                200,
                json={**base_session, "resumed": True, "new_turns": [], "turns": []},
            )

        raise AssertionError(f"Unexpected CLI request: {request.method} {request.url.path}")

    monkeypatch.setattr(
        cli_main,
        "_client_factory",
        lambda cfg: DTAPIClient(cfg, transport=httpx.MockTransport(_handler)),
    )
    raw_secret = "sk-antigravity-secret-99999999999999999999"
    inputs = iter(
        [
            f"/ask {raw_secret} 포함 부분 인덱스 차이가 뭔가요?",
            "/tradeoff",
            "/tradeoff",
            "/quit",
        ]
    )
    monkeypatch.setattr(cli_main, "_prompt_fn", lambda _msg: next(inputs))

    runner = CliRunner()
    res = runner.invoke(
        cli_main.app,
        ["study", str(item_id), "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res.exit_code == 0, res.output
    ask_calls = [b for m, p, b in wire_calls if m == "POST" and p.endswith("/ask")]
    assert len(ask_calls) == 1
    assert ask_calls[0] is not None
    sent_q = str(ask_calls[0]["question"])
    assert raw_secret not in sent_q
    assert "[REDACTED" in sent_q
    # Must NOT have triggered /answer grading
    assert not any(p.endswith("/answer") for _, p, _ in wire_calls)
    assert tradeoff_count == 2
    assert "쓰기 증폭" in res.output
    assert "이미 해당 개념의 트레이드오프" in res.output


def test_cli_security_hardening_atomic_config_ask_boundary_and_multi_ctrl_c(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) Pre-existing default-umask config is atomically tightened to 0600 without altering parent
    parent_dir = tmp_path / "existing_dir"
    parent_dir.mkdir()
    orig_parent_mode = parent_dir.stat().st_mode & 0o777
    cfg_file = parent_dir / "config.toml"
    cfg_file.write_text('api_url = "http://old"\n', encoding="utf-8")

    def _me_handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") == "Bearer dt_live_bad":
            return httpx.Response(401, json={"detail": "bad token"})
        return httpx.Response(
            200,
            json={
                "id": str(uuid.uuid4()),
                "email": "owner@deep-teaching.local",
                "auth_provider": "local",
                "external_sub": None,
                "is_demo": False,
                "expires_at": None,
            },
        )

    monkeypatch.setattr(
        cli_main,
        "_client_factory",
        lambda cfg: DTAPIClient(cfg, transport=httpx.MockTransport(_me_handler)),
    )
    runner = CliRunner()

    # 401 failure during dt init MUST NOT overwrite config file
    res_fail = runner.invoke(
        cli_main.app,
        [
            "init",
            "--api-url",
            "http://test",
            "--token",
            "dt_live_bad",
            "--config-path",
            str(cfg_file),
        ],
    )
    assert res_fail.exit_code != 0
    assert "http://old" in cfg_file.read_text(encoding="utf-8")

    # Valid dt init atomically tightens file to 0600 while preserving existing parent dir mode
    res_ok = runner.invoke(
        cli_main.app,
        [
            "init",
            "--api-url",
            "http://test",
            "--token",
            "dt_live_good_token_1234567890",
            "--config-path",
            str(cfg_file),
        ],
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert (cfg_file.stat().st_mode & 0o777) == 0o600
    assert (parent_dir.stat().st_mode & 0o777) == orig_parent_mode

    # 2) "/asking ..." is NOT hijacked as /ask, and Ctrl+C inside /multi exits cleanly
    item_id = uuid.uuid4()
    session_id = uuid.uuid4()
    concept_id = uuid.uuid4()
    now_iso = "2026-12-07T04:45:00Z"
    seen_paths: list[str] = []

    base_session: dict[str, object] = {
        "session_id": str(session_id),
        "ingested_item_id": str(item_id),
        "status": "active",
        "resumed": False,
        "current_concept_index": 0,
        "total_concepts": 1,
        "target_concepts": [
            {
                "concept_id": str(concept_id),
                "slug": "db-composite-index-column-order",
                "domain": "db-sql",
                "name": "복합 인덱스 컬럼 순서",
                "current_status": "partial",
            }
        ],
        "current_question": "질문입니다.",
        "started_at": now_iso,
        "completed_at": None,
        "new_turns": [],
        "turns": [],
    }

    def _study_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(200, json=base_session)

    monkeypatch.setattr(
        cli_main,
        "_client_factory",
        lambda cfg: DTAPIClient(cfg, transport=httpx.MockTransport(_study_handler)),
    )

    step_calls = 0

    def _prompt_with_ctrl_c(_msg: str) -> str:
        nonlocal step_calls
        step_calls += 1
        if step_calls == 1:
            return "/asking is a normal word, not a slash command"
        if step_calls == 2:
            return "/multi"
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_main, "_prompt_fn", _prompt_with_ctrl_c)
    res_study = runner.invoke(
        cli_main.app,
        ["study", str(item_id), "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_study.exit_code == 0, res_study.output
    assert any(p.endswith("/answer") for p in seen_paths)
    assert not any(p.endswith("/ask") for p in seen_paths)
    assert "체크포인트에 저장되었습니다" in res_study.output


def test_cli_study_diff_command_markdown_render_and_config_path_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify `/diff` preview in `dt study`, Rich Markdown rendering, and `--config-path`."""
    runner = CliRunner()
    custom_cfg = tmp_path / "custom_dt.toml"
    custom_cfg.write_text(
        'api_url = "http://custom-config.local"\napi_token = "dt_live_custom_cfg_token_12345"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("DT_API_URL", raising=False)
    monkeypatch.delenv("DT_API_TOKEN", raising=False)
    monkeypatch.delenv("DT_CONFIG_PATH", raising=False)

    item_id = uuid.uuid4()
    session_id = uuid.uuid4()
    concept_id = uuid.uuid4()
    now_iso = "2026-12-07T09:20:00Z"
    captured_auth: list[tuple[str, str]] = []
    seen_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_auth.append((str(request.url.host), request.headers.get("Authorization", "")))
        seen_paths.append(request.url.path)
        if request.url.path == "/api/v1/queue":
            return httpx.Response(
                200,
                json={"items": [], "pending_count": 0, "skipped_count": 0, "skipped_by_reason": {}},
            )
        if request.url.path == f"/api/v1/queue/{item_id}":
            return httpx.Response(
                200,
                json={
                    "id": str(item_id),
                    "source_type": "web_input",
                    "repo_name": "web-paste",
                    "commit_sha": None,
                    "commit_message": "app/db_pool.py",
                    "user_note": "커넥션 풀 점검",
                    "queue_status": "in_progress",
                    "priority_score": 100,
                    "skip_reason": None,
                    "extracted_concepts": [],
                    "masking_report": {
                        "original_file_count": 1,
                        "kept_file_count": 1,
                        "masked_secret_count": 0,
                    },
                    "sanitized_diff": "def fetch_user(conn, uid):\n    return conn.execute(uid)\n",
                    "created_at": now_iso,
                },
            )
        return httpx.Response(
            200,
            json={
                "session_id": str(session_id),
                "ingested_item_id": str(item_id),
                "status": "active",
                "resumed": False,
                "current_concept_index": 0,
                "total_concepts": 1,
                "target_concepts": [
                    {
                        "concept_id": str(concept_id),
                        "slug": "db-connection-pool",
                        "domain": "db-sql",
                        "name": "커넥션 풀 경계",
                        "current_status": "unknown",
                    }
                ],
                "current_question": "커넥션 풀 크기 설계 기준은?",
                "started_at": now_iso,
                "completed_at": None,
                "new_turns": [
                    {
                        "id": str(uuid.uuid4()),
                        "concept_id": str(concept_id),
                        "turn_index": 0,
                        "turn_type": "question",
                        "drilldown_level": 0,
                        "content": "**`pool_size`**와 `max_overflow` 차이를 설명하세요.",
                        "rubric_result": None,
                        "citations": [],
                        "created_at": now_iso,
                    }
                ],
                "turns": [],
            },
        )

    monkeypatch.setattr(
        cli_main,
        "_client_factory",
        lambda cfg: DTAPIClient(cfg, transport=httpx.MockTransport(_handler)),
    )

    # 1) `--config-path` works directly on `dt list` without env vars or --token
    res_list = runner.invoke(cli_main.app, ["list", "--config-path", str(custom_cfg)])
    assert res_list.exit_code == 0, res_list.output
    assert captured_auth[0] == ("custom-config.local", "Bearer dt_live_custom_cfg_token_12345")

    # 2) `/diff` inside `dt study` fetches and renders masked diff + memo cleanly
    inputs = iter(["/diff", "/quit"])
    monkeypatch.setattr(cli_main, "_prompt_fn", lambda _msg: next(inputs))
    res_study = runner.invoke(
        cli_main.app,
        ["study", str(item_id), "--config-path", str(custom_cfg)],
    )
    assert res_study.exit_code == 0, res_study.output
    assert f"/api/v1/queue/{item_id}" in seen_paths
    assert "커넥션 풀 점검" in res_study.output
    assert "def fetch_user" in res_study.output
    assert "pool_size" in res_study.output
    # Markdown bold markers must be rendered rather than printed literally
    assert "**`pool_size`**" not in res_study.output


def test_cli_security_ansi_osc_stripping_diff_error_recovery_and_strict_config_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Audit regressions for H3 (ANSI/OSC 52 strip), H6 (/diff error recovery), M2, and L5."""
    from rich.console import Console

    from dt_cli.api_client import QueueItemDetail
    from dt_cli.renderer import render_diff_preview, sanitize_terminal_text

    runner = CliRunner()

    # H3: OSC 52 clipboard sequence & CSI hijack sequences must be stripped completely
    evil = "safe \x1b]52;c;YWJj\x1b\\ mid \x1b[2J\x1b[31mred\x1b[0m end\x07"
    cleaned = sanitize_terminal_text(evil)
    assert "\x1b" not in cleaned
    assert "\x07" not in cleaned
    assert "52;c;" not in cleaned
    assert cleaned == "safe  mid red end"

    # L5 + H3: render_diff_preview preserves line-1 indentation, strips OSC 52, caps >80 lines
    long_lines = ["    def indented_first():", "        return '\x1b]52;c;evil\x1b\\'"]
    long_lines.extend([f"    x_{i} = {i}" for i in range(90)])
    detail_obj = QueueItemDetail.model_validate(
        {
            "id": str(uuid.uuid4()),
            "source_type": "web_input",
            "repo_name": "web-paste",
            "commit_message": "app/query.sql\nINJECTED_LINE",
            "user_note": "메모 \x1b]52;c;note\x1b\\",
            "queue_status": "pending",
            "priority_score": 100,
            "masking_report": {"original_file_count": 1, "kept_file_count": 1},
            "sanitized_diff": "\n".join(long_lines),
            "created_at": "2026-12-07T10:00:00Z",
        }
    )
    rec_console = Console(record=True, width=120, force_terminal=False)
    render_diff_preview(rec_console, detail_obj)
    exported = rec_console.export_text()
    assert "\x1b]52;" not in exported
    assert "    def indented_first():" in exported
    assert "상위 80줄 표시됨" in exported

    # M2: explicit missing or directory --config-path fails loudly instead of silent fallback
    missing_cfg = tmp_path / "does_not_exist.toml"
    res_missing = runner.invoke(cli_main.app, ["list", "--config-path", str(missing_cfg)])
    assert res_missing.exit_code == 1
    assert "찾을 수 없습니다" in res_missing.output

    res_dir = runner.invoke(cli_main.app, ["list", "--config-path", str(tmp_path)])
    assert res_dir.exit_code == 1
    assert "디렉터리입니다" in res_dir.output

    # M2: `dt init` honors DT_CONFIG_PATH when --config-path is omitted
    env_cfg = tmp_path / "env_init.toml"
    monkeypatch.setenv("DT_CONFIG_PATH", str(env_cfg))
    monkeypatch.setattr(
        cli_main,
        "_client_factory",
        lambda cfg: DTAPIClient(
            cfg,
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    json={
                        "id": str(uuid.uuid4()),
                        "email": "init-env@example.com",
                        "auth_provider": "local",
                        "is_demo": False,
                    },
                )
            ),
        ),
    )
    res_env_init = runner.invoke(
        cli_main.app,
        ["init", "--api-url", "http://env.local", "--token", "dt_live_env_init_token_12345"],
    )
    assert res_env_init.exit_code == 0, res_env_init.output
    assert env_cfg.is_file()

    # H6: /diff 500 error inside `dt study` prints error and keeps session alive until /quit
    item_id = uuid.uuid4()
    session_id = uuid.uuid4()
    concept_id = uuid.uuid4()

    def _diff_error_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/api/v1/queue/{item_id}":
            return httpx.Response(500, json={"detail": "transient diff error"})
        return httpx.Response(
            200,
            json={
                "session_id": str(session_id),
                "ingested_item_id": str(item_id),
                "status": "active",
                "resumed": False,
                "current_concept_index": 0,
                "total_concepts": 1,
                "target_concepts": [
                    {
                        "concept_id": str(concept_id),
                        "slug": "db-connection-pool",
                        "domain": "db-sql",
                        "name": "커넥션 풀",
                        "current_status": "unknown",
                    }
                ],
                "current_question": "질문?",
                "started_at": "2026-12-07T10:00:00Z",
                "completed_at": None,
                "new_turns": [],
                "turns": [],
            },
        )

    monkeypatch.setattr(
        cli_main,
        "_client_factory",
        lambda cfg: DTAPIClient(cfg, transport=httpx.MockTransport(_diff_error_handler)),
    )
    inputs = iter(["/diff", "/quit"])
    monkeypatch.setattr(cli_main, "_prompt_fn", lambda _msg: next(inputs))
    res_recover = runner.invoke(
        cli_main.app,
        ["study", str(item_id), "--api-url", "http://test", "--token", "dt_live_tok"],
    )
    assert res_recover.exit_code == 0, res_recover.output
    assert "불러오지 못했습니다" in res_recover.output
    assert "체크포인트에 저장되었습니다" in res_recover.output
