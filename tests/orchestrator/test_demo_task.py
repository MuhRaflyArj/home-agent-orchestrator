"""Tests for the shipped tasks/demo first task and its prompt."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from conftest import REPO_ROOT, make_test_settings
from orchestrator.cli import app
from orchestrator.queue import JobStore, load_task_spec
from orchestrator.runner import execute_job
from orchestrator.workers import WorkerResult


class FakeGreetingWorker:
    """Return a fixed one-line greeting without touching the workspace."""

    async def run(self, task: object, prompt: str, cwd: Path) -> WorkerResult:
        """Return a canned greeting for the demo task."""
        assert "greeting" in prompt.lower()
        return WorkerResult(ok=True, output="Hello, welcome to home-agent-orchestrator!")


class TestDemoTask:
    def test_task_and_prompt(self) -> None:
        """Demo task parses, requires approval, and ships a harmless prompt."""
        task = load_task_spec(REPO_ROOT / "tasks" / "demo" / "task.yaml")
        assert task.id == "demo"
        assert task.prompt_file == "prompt.md"
        assert task.worker == "api"
        assert task.require_human_approval is True
        assert task.decision_profile is None
        assert [check.name for check in task.checks] == ["prompt-present"]
        prompt = (REPO_ROOT / "tasks" / "demo" / "prompt.md").read_text(encoding="utf-8")
        assert "greeting" in prompt.lower()
        assert "Do not modify any files" in prompt

    def test_enqueue_cli(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Enqueues the demo task by ID as documented in the README."""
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

    async def test_run_then_approve(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Runs the demo with a fake worker to waiting_review, then approves it."""
        task = load_task_spec(REPO_ROOT / "tasks" / "demo" / "task.yaml")
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        job = store.enqueue(task, job_id="demo")
        prompt = (REPO_ROOT / "tasks" / "demo" / "prompt.md").read_text(encoding="utf-8")
        result = await execute_job(
            store,
            task,
            job.job_id,
            prompt=prompt,
            settings=make_test_settings(),
            router_key="test-key",
            worker=FakeGreetingWorker(),
            cwd=REPO_ROOT,
        )
        assert result.status == "waiting_review"
        report = (store.job_dir("demo") / "report.md").read_text(encoding="utf-8")
        assert "Hello, welcome to home-agent-orchestrator!" in report

        approve = cli_runner.invoke(
            app,
            [
                "approve",
                "demo",
                "--db",
                str(tmp_path / "hao.db"),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ],
        )
        assert approve.exit_code == 0, approve.output
        assert store.get("demo").status == "completed"
