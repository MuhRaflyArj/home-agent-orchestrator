"""Tests for the shipped tasks/demo first task and its README CLI flow."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import REPO_ROOT
from orchestrator.cli import app
from orchestrator.config import load_settings
from orchestrator.queue import JobStore, load_task_spec

_GREETING = "Hello, welcome to home-agent-orchestrator!"
_ROUTER_KEY = "demo-test-key"


@contextmanager
def _stub_router() -> Iterator[tuple[int, list[dict[str, object]]]]:
    """Serve a loopback OpenAI-compatible chat endpoint returning a fixed greeting."""
    requests: list[dict[str, object]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/v1/chat/completions":
                self.send_response(404)
                self.end_headers()
                return
            if self.headers.get("Authorization") != f"Bearer {_ROUTER_KEY}":
                self.send_response(401)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            requests.append(body)
            payload = json.dumps(
                {"choices": [{"message": {"role": "assistant", "content": _GREETING}}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


class TestDemoTask:
    def test_task_and_prompt(self) -> None:
        """Demo task parses, uses valid example profiles, and ships a harmless prompt."""
        task = load_task_spec(REPO_ROOT / "tasks" / "demo" / "task.yaml")
        settings = load_settings(REPO_ROOT / "settings.example.yaml")
        assert task.id == "demo"
        assert task.prompt_file == "prompt.md"
        assert task.worker == "api"
        assert task.profile in settings.profiles
        assert task.supervisor_profile in settings.profiles
        assert task.require_human_approval is True
        assert task.decision_profile is None
        assert [check.name for check in task.checks] == ["prompt-present"]
        prompt = (REPO_ROOT / "tasks" / "demo" / "prompt.md").read_text(encoding="utf-8")
        assert "greeting" in prompt.lower()
        assert "Do not modify any files" in prompt

    def test_enqueue_cli(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Enqueues the demo task with an explicit job ID."""
        result = cli_runner.invoke(
            app,
            [
                "enqueue",
                str(REPO_ROOT / "tasks" / "demo" / "task.yaml"),
                "--job-id",
                "demo",
                "--db",
                str(tmp_path / "hao.db"),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Enqueued demo (queued)" in result.output

    def test_cli_run_inspect_and_approve(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Runs the documented CLI sequence against a stub loopback router to completion."""
        monkeypatch.chdir(REPO_ROOT)
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        db = tmp_path / "hao.db"
        jobs_dir = tmp_path / "jobs"
        env_file = tmp_path / ".env"
        env_file.write_text(f"ROUTER_API_KEY={_ROUTER_KEY}\n", encoding="utf-8")

        with _stub_router() as (port, requests):
            settings_file = tmp_path / "settings.yaml"
            settings_file.write_text(
                (REPO_ROOT / "settings.example.yaml")
                .read_text(encoding="utf-8")
                .replace("127.0.0.1:4000", f"127.0.0.1:{port}", 1),
                encoding="utf-8",
            )

            run = cli_runner.invoke(
                app,
                [
                    "run",
                    "tasks/demo/task.yaml",
                    "--settings",
                    str(settings_file),
                    "--env-file",
                    str(env_file),
                    "--db",
                    str(db),
                    "--jobs-dir",
                    str(jobs_dir),
                ],
            )
            assert run.exit_code == 0, run.output
            match = re.search(r"\[hao\] (demo-[0-9a-f]+): waiting_review", run.output)
            assert match is not None, run.output
            job_id = match.group(1)
            assert len(requests) == 1
            assert requests[0]["model"] == "chat-default"

            status_list = cli_runner.invoke(
                app, ["status", "--db", str(db), "--jobs-dir", str(jobs_dir)]
            )
            assert status_list.exit_code == 0, status_list.output
            assert f"{job_id}\twaiting_review" in status_list.output

            report_cmd = cli_runner.invoke(
                app, ["report", job_id, "--db", str(db), "--jobs-dir", str(jobs_dir)]
            )
            assert report_cmd.exit_code == 0, report_cmd.output
            assert "- [PASS] prompt-present" in report_cmd.output
            assert _GREETING in report_cmd.output

            logs_cmd = cli_runner.invoke(
                app, ["logs", job_id, "--db", str(db), "--jobs-dir", str(jobs_dir)]
            )
            assert logs_cmd.exit_code == 0, logs_cmd.output
            assert _GREETING in logs_cmd.output

            store = JobStore(db, jobs_dir)
            report_file = (store.job_dir(job_id) / "report.md").read_text(encoding="utf-8")
            assert "- [PASS] prompt-present" in report_file
            worker_log = (store.job_dir(job_id) / "logs" / "worker.log").read_text(encoding="utf-8")
            assert _GREETING in worker_log

            approve = cli_runner.invoke(
                app, ["approve", job_id, "--db", str(db), "--jobs-dir", str(jobs_dir)]
            )
            assert approve.exit_code == 0, approve.output
            assert f"[hao] {job_id}: completed" in approve.output

            status_after = cli_runner.invoke(
                app, ["status", job_id, "--db", str(db), "--jobs-dir", str(jobs_dir)]
            )
            assert status_after.exit_code == 0, status_after.output
            assert f"{job_id}\tcompleted" in status_after.output
            assert store.get(job_id).status == "completed"
