"""Tests for the hao Typer CLI commands."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import REPO_ROOT
from orchestrator import cli
from orchestrator.cli import app


class TestConfigCheckCli:
    def test_missing_secrets(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Warns on missing secrets without printing secret values."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=secret-value\n", encoding="utf-8")

        result = cli_runner.invoke(
            app,
            [
                "config",
                "check",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(env_file),
                "--allow-missing-secrets",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "secret-value" not in result.output
        assert "missing secrets" in result.output
        assert "PRIMARY_API_KEY" in result.output

    def test_invalid_yaml(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Exits with code 1 and clean error on malformed settings.yaml."""
        bad_file = tmp_path / "settings.yaml"
        bad_file.write_text("router: [unclosed\n", encoding="utf-8")

        result = cli_runner.invoke(app, ["config", "check", "--settings", str(bad_file)])
        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert "[hao] ERROR: Invalid YAML" in result.output


class TestRouterCli:
    def test_non_loopback(self, cli_runner: CliRunner) -> None:
        """Refuses to start when host is not 127.0.0.1."""
        result = cli_runner.invoke(
            app,
            ["router", "--host", "0.0.0.0", "--settings", str(REPO_ROOT / "settings.example.yaml")],
        )
        assert result.exit_code == 1
        assert "127.0.0.1" in result.output

    def test_missing_key(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Refuses to start when ROUTER_API_KEY is unset."""
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        result = cli_runner.invoke(
            app,
            [
                "router",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(env_file),
            ],
        )
        assert result.exit_code == 1
        assert "ROUTER_API_KEY" in result.output

    def test_settings_port(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Uses router.listen from settings.yaml and allows CLI --port to override it."""
        settings_file = tmp_path / "settings.yaml"
        settings_file.write_text(
            (REPO_ROOT / "settings.example.yaml")
            .read_text(encoding="utf-8")
            .replace("127.0.0.1:4000", "127.0.0.1:4123", 1),
            encoding="utf-8",
        )
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        monkeypatch.setenv("ROUTER_API_KEY", "test-key")

        calls: list[tuple[str, int]] = []

        def fake_run(_app: object, *, host: str, port: int) -> None:
            calls.append((host, port))

        monkeypatch.setattr(cli.uvicorn, "run", fake_run)

        result = cli_runner.invoke(
            app,
            ["router", "--settings", str(settings_file), "--env-file", str(env_file)],
        )
        assert result.exit_code == 0, result.output
        assert calls == [("127.0.0.1", 4123)]

        override = cli_runner.invoke(
            app,
            [
                "router",
                "--settings",
                str(settings_file),
                "--env-file",
                str(env_file),
                "--port",
                "4567",
            ],
        )
        assert override.exit_code == 0, override.output
        assert calls == [("127.0.0.1", 4123), ("127.0.0.1", 4567)]

    def test_invalid_yaml(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Exits with code 1 and clean error on malformed settings.yaml."""
        bad_file = tmp_path / "settings.yaml"
        bad_file.write_text("router: [unclosed\n", encoding="utf-8")

        result = cli_runner.invoke(app, ["router", "--settings", str(bad_file)])
        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit)
        assert "[hao] ERROR: Invalid YAML" in result.output


class TestQueueCli:
    def test_lifecycle(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Enqueues a task, inspects status, approves from waiting_review, and reads report."""
        from orchestrator.queue import JobStore, TaskSpec

        db = tmp_path / "hao.db"
        jobs_dir = tmp_path / "jobs"
        task_file = tmp_path / "task.yaml"
        task_file.write_text("id: demo\ntitle: Demo\n", encoding="utf-8")

        enq = cli_runner.invoke(
            app,
            [
                "enqueue",
                str(task_file),
                "--job-id",
                "j1",
                "--db",
                str(db),
                "--jobs-dir",
                str(jobs_dir),
            ],
        )
        assert enq.exit_code == 0, enq.output
        assert "j1" in enq.output

        st = cli_runner.invoke(app, ["status", "j1", "--db", str(db), "--jobs-dir", str(jobs_dir)])
        assert st.exit_code == 0 and "queued" in st.output

        store = JobStore(db, jobs_dir)
        store.enqueue(TaskSpec(id="rev", title="Rev"), job_id="j2")
        store.update_status("j2", "waiting_review")
        (store.job_dir("j2") / "report.md").write_text("# Report j2\n", encoding="utf-8")
        (store.job_dir("j2") / "logs" / "worker.log").write_text("log ok\n", encoding="utf-8")

        apr = cli_runner.invoke(
            app, ["approve", "j2", "--db", str(db), "--jobs-dir", str(jobs_dir)]
        )
        assert apr.exit_code == 0 and "completed" in apr.output

        rep = cli_runner.invoke(app, ["report", "j2", "--db", str(db), "--jobs-dir", str(jobs_dir)])
        assert rep.exit_code == 0 and "# Report j2" in rep.output

        logs = cli_runner.invoke(app, ["logs", "j2", "--db", str(db), "--jobs-dir", str(jobs_dir)])
        assert logs.exit_code == 0 and "log ok" in logs.output


class TestRunByJobIdCli:
    def test_enqueue_restart_run_by_id(
        self, cli_runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Enqueue, reopen the store, and run by ID producing one completed record."""
        monkeypatch.setenv("ROUTER_API_KEY", "test-key")
        from orchestrator.queue import JobStore

        db = tmp_path / "hao.db"
        jobs_dir = tmp_path / "jobs"
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        (task_dir / "task.yaml").write_text("id: demo\ntitle: Demo\n", encoding="utf-8")
        (task_dir / "prompt.md").write_text("saved prompt\n", encoding="utf-8")

        enq = cli_runner.invoke(
            app,
            [
                "enqueue",
                str(task_dir / "task.yaml"),
                "--job-id",
                "j1",
                "--db",
                str(db),
                "--jobs-dir",
                str(jobs_dir),
            ],
        )
        assert enq.exit_code == 0, enq.output

        # Simulate a restart: a fresh JobStore must already hold the prompt.
        assert JobStore(db, jobs_dir).runnable_input("j1")[1] == "saved prompt\n"

        seen: list[tuple[str, str]] = []

        async def fake_execute(store, task, job_id, **kwargs):
            seen.append((job_id, kwargs["prompt"]))
            return store.update_status(job_id, "completed")

        monkeypatch.setattr(cli, "execute_job", fake_execute)

        result = cli_runner.invoke(
            app,
            [
                "run",
                "j1",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--db",
                str(db),
                "--jobs-dir",
                str(jobs_dir),
            ],
        )
        assert result.exit_code == 0, result.output
        assert seen == [("j1", "saved prompt\n")]
        jobs = JobStore(db, jobs_dir).list_jobs()
        assert len(jobs) == 1 and jobs[0].status == "completed"

    def test_unknown_job_id(
        self, cli_runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Exits with code 1 for a job ID that was never enqueued."""
        monkeypatch.setenv("ROUTER_API_KEY", "test-key")
        result = cli_runner.invoke(
            app,
            [
                "run",
                "missing",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--db",
                str(tmp_path / "hao.db"),
                "--jobs-dir",
                str(tmp_path / "jobs"),
            ],
        )
        assert result.exit_code == 1
        assert "missing" in result.output

    def test_completed_job_noop(
        self, cli_runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Short-circuits completed jobs without re-running the worker or duplicating records."""
        monkeypatch.setenv("ROUTER_API_KEY", "test-key")
        from orchestrator.queue import JobStore, TaskSpec

        db = tmp_path / "hao.db"
        jobs_dir = tmp_path / "jobs"
        store = JobStore(db, jobs_dir)
        store.enqueue(TaskSpec(id="demo", title="Demo"), job_id="done1", prompt="p")
        store.update_status("done1", "completed", increment_attempts=True)

        called = False

        async def fake_execute(*args, **kwargs):
            nonlocal called
            called = True
            raise AssertionError("worker should not be called")

        monkeypatch.setattr(cli, "execute_job", fake_execute)

        result = cli_runner.invoke(
            app,
            [
                "run",
                "done1",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--db",
                str(db),
                "--jobs-dir",
                str(jobs_dir),
            ],
        )
        assert result.exit_code == 0, result.output
        assert "completed" in result.output
        assert not called
        jobs = store.list_jobs()
        assert len(jobs) == 1 and jobs[0].attempts == 1

    @pytest.mark.parametrize("status", ["running", "waiting_review"])
    def test_active_job_guarded(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
    ) -> None:
        """Refuses to re-run running or waiting_review jobs without bumping attempts."""
        monkeypatch.setenv("ROUTER_API_KEY", "test-key")
        from orchestrator.queue import JobStore, TaskSpec

        db = tmp_path / "hao.db"
        jobs_dir = tmp_path / "jobs"
        store = JobStore(db, jobs_dir)
        store.enqueue(TaskSpec(id="demo", title="Demo"), job_id="active1", prompt="p")
        store.update_status("active1", status, increment_attempts=True)  # type: ignore[arg-type]

        called = False

        async def fake_execute(*args, **kwargs):
            nonlocal called
            called = True
            raise AssertionError("worker should not be called")

        monkeypatch.setattr(cli, "execute_job", fake_execute)

        result = cli_runner.invoke(
            app,
            [
                "run",
                "active1",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--db",
                str(db),
                "--jobs-dir",
                str(jobs_dir),
            ],
        )
        assert result.exit_code == 1
        assert status in result.output
        assert not called
        assert store.get("active1").attempts == 1

    def test_missing_task_path_no_db(
        self, cli_runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fails with file-not-found for a missing task YAML path without creating the DB."""
        monkeypatch.setenv("ROUTER_API_KEY", "test-key")
        db = tmp_path / "hao.db"
        jobs_dir = tmp_path / "jobs"
        result = cli_runner.invoke(
            app,
            [
                "run",
                "tasks/typo/task.yaml",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--db",
                str(db),
                "--jobs-dir",
                str(jobs_dir),
            ],
        )
        assert result.exit_code == 1
        assert "YAML file not found" in result.output
        assert not db.exists()
        assert not jobs_dir.exists()

    def test_enqueue_invalid_prompt_no_db(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Validates prompt_file traversal before creating the SQLite DB or jobs directory."""
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        task_file = task_dir / "task.yaml"
        task_file.write_text(
            "id: demo\ntitle: Demo\nprompt_file: ../escape.md\n",
            encoding="utf-8",
        )
        db = tmp_path / "hao.db"
        jobs_dir = tmp_path / "jobs"
        result = cli_runner.invoke(
            app,
            [
                "enqueue",
                str(task_file),
                "--db",
                str(db),
                "--jobs-dir",
                str(jobs_dir),
            ],
        )
        assert result.exit_code == 1
        assert "escapes task directory" in result.output
        assert not db.exists()
        assert not jobs_dir.exists()


class TestSyncConfigsCli:
    def test_dry_run(
        self,
        cli_runner: CliRunner,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Prints rendered configs in dry-run mode without requiring or leaking secrets."""
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=cli-secret\n", encoding="utf-8")

        result = cli_runner.invoke(
            app,
            [
                "sync-configs",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(env_file),
                "--dry-run",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "[dry-run] hermes:" in result.output
        assert "<ROUTER_API_KEY>" in result.output
        assert "cli-secret" not in result.output

    def test_write_and_unknown(self, cli_runner: CliRunner, tmp_path: Path) -> None:
        """Writes client configs to custom paths and rejects unknown --client values."""
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=cli-secret\n", encoding="utf-8")
        hermes_dir = tmp_path / "hermes"
        opencode_path = tmp_path / "opencode.json"
        obsidian_path = tmp_path / "obsidian.json"

        ok = cli_runner.invoke(
            app,
            [
                "sync-configs",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(env_file),
                "--hermes-dir",
                str(hermes_dir),
                "--opencode-path",
                str(opencode_path),
                "--obsidian-path",
                str(obsidian_path),
            ],
        )
        assert ok.exit_code == 0, ok.output
        assert "[written] hermes:" in ok.output
        assert "cli-secret" not in ok.output
        assert (hermes_dir / "config.yaml").is_file()
        assert (hermes_dir / ".env").is_file()
        assert opencode_path.is_file()
        assert obsidian_path.is_file()

        bad = cli_runner.invoke(
            app,
            [
                "sync-configs",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--client",
                "unknown",
                "--dry-run",
            ],
        )
        assert bad.exit_code == 1
        assert "Unknown client" in bad.output
