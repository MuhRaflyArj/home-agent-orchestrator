"""Tests for task/queue YAML schemas and SQLite WAL DAG store."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from orchestrator.config import SettingsConfig
from orchestrator.queue import (
    JobRecord,
    JobStore,
    PrerequisiteCheck,
    TaskSpec,
    load_queue_spec,
    load_task_spec,
)
from orchestrator.runner import execute_job
from orchestrator.workers import WorkerAdapter, WorkerResult


def _settings() -> SettingsConfig:
    return SettingsConfig.model_validate(
        {
            "router": {"listen": "127.0.0.1:4000"},
            "endpoints": {"primary": {"base_url": "http://127.0.0.1:8080/v1"}},
            "profiles": {
                "supervisor": {"endpoint": "primary", "model": "m"},
                "code-worker": {"endpoint": "primary", "model": "m"},
            },
        }
    )


def _run_gate(
    store: JobStore,
    settings: SettingsConfig,
    task: TaskSpec,
    job_id: str,
    worker: WorkerAdapter,
) -> JobRecord:
    async def _invoke() -> JobRecord:
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"decision": "yes"}))
        async with httpx.AsyncClient(transport=transport) as client:
            return await execute_job(
                store,
                task,
                job_id,
                prompt="x",
                settings=settings,
                router_key="k",
                worker=worker,
                http_client=client,
            )

    return asyncio.run(_invoke())


class TestTaskSchemas:
    def test_load_task(self, tmp_path: Path) -> None:
        """Loads a valid task.yaml using settings.yaml profile names."""
        path = tmp_path / "task.yaml"
        path.write_text(
            "\n".join(
                [
                    "id: demo",
                    "title: Demo task",
                    "worker: api",
                    "profile: code-worker",
                    "checks:",
                    "  - name: unit",
                    "    kind: shell",
                    "    command: pytest",
                ]
            ),
            encoding="utf-8",
        )
        task = load_task_spec(path)
        assert task.id == "demo"
        assert task.supervisor_profile == "supervisor"
        assert task.checks[0].command == "pytest"

    def test_invalid_check(self) -> None:
        """Rejects shell checks without command and media checks without target."""
        with pytest.raises(ValidationError):
            TaskSpec.model_validate(
                {"id": "a", "title": "A", "checks": [{"name": "c", "kind": "shell"}]}
            )
        with pytest.raises(ValidationError):
            TaskSpec.model_validate(
                {"id": "a", "title": "A", "checks": [{"name": "c", "kind": "media"}]}
            )

    def test_bad_yaml(self, tmp_path: Path) -> None:
        """Raises ValueError on malformed YAML syntax."""
        path = tmp_path / "queue.yaml"
        path.write_text("tasks: [unclosed", encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid YAML"):
            load_queue_spec(path)

    def test_load_queue(self, tmp_path: Path) -> None:
        """Loads a valid queue.yaml with task dependencies."""
        path = tmp_path / "queue.yaml"
        path.write_text(
            "tasks:\n"
            "  - task: tasks/a/task.yaml\n"
            "  - task: tasks/b/task.yaml\n"
            "    depends_on: [a]\n",
            encoding="utf-8",
        )
        queue = load_queue_spec(path)
        assert len(queue.tasks) == 2
        assert queue.tasks[1].depends_on == ["a"]


class TestJobStore:
    def test_dag_order(self, tmp_path: Path) -> None:
        """Runs jobs only after all depends_on jobs reach completed."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        t1 = TaskSpec(id="t1", title="First")
        t2 = TaskSpec(id="t2", title="Second")
        j1 = store.enqueue(t1, job_id="j1")
        j2 = store.enqueue(t2, job_id="j2", depends_on=["j1"])

        assert (store.job_dir(j1.job_id) / "logs").is_dir()
        assert (store.job_dir(j2.job_id) / "outputs").is_dir()

        nxt = store.next_runnable()
        assert nxt is not None and nxt.job_id == "j1"

        store.update_status("j1", "running", increment_attempts=True)
        assert store.next_runnable() is None

        store.update_status("j1", "completed", checkpoint={"step": "done"})
        nxt = store.next_runnable()
        assert nxt is not None and nxt.job_id == "j2"
        assert store.get("j1").attempts == 1
        assert store.get("j1").checkpoint == {"step": "done"}

    def test_blocks_on_failure(self, tmp_path: Path) -> None:
        """Marks downstream queued jobs blocked when a dependency fails."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        store.enqueue(TaskSpec(id="a", title="A"), job_id="a")
        store.enqueue(TaskSpec(id="b", title="B"), job_id="b", depends_on=["a"])
        store.enqueue(TaskSpec(id="c", title="C"), job_id="c", depends_on=["b"])

        store.update_status("a", "failed", error="boom")
        assert store.next_runnable() is None
        assert store.get("b").status == "blocked"
        assert store.get("c").status == "blocked"

    def test_self_cycle(self, tmp_path: Path) -> None:
        """Rejects self-referential dependencies at enqueue time."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        with pytest.raises(ValueError, match="depend on itself"):
            store.enqueue(TaskSpec(id="a", title="A"), job_id="a", depends_on=["a"])

    def test_list_and_unknown(self, tmp_path: Path) -> None:
        """Filters listed jobs by status and raises KeyError for missing IDs."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        store.enqueue(TaskSpec(id="a", title="A"), job_id="a")
        store.enqueue(TaskSpec(id="b", title="B"), job_id="b")
        store.update_status("a", "completed")

        assert [j.job_id for j in store.list_jobs("completed")] == ["a"]
        assert [j.job_id for j in store.list_jobs("queued")] == ["b"]
        with pytest.raises(KeyError):
            store.get("missing")

    @pytest.mark.parametrize("bad_id", ["..", ".", "../escape", "/abs", "bad id", "-flag"])
    def test_bad_ids(self, tmp_path: Path, bad_id: str) -> None:
        """Rejects unsafe job IDs that could escape jobs_dir."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        with pytest.raises(ValueError):
            store.job_dir(bad_id)
        with pytest.raises(ValueError):
            store.enqueue(TaskSpec(id="a", title="A"), job_id=bad_id)

    def test_duplicate_id(self, tmp_path: Path) -> None:
        """Raises ValueError instead of sqlite3.IntegrityError for duplicate job IDs."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        store.enqueue(TaskSpec(id="a", title="A"), job_id="dup")
        with pytest.raises(ValueError, match="already exists"):
            store.enqueue(TaskSpec(id="a", title="A"), job_id="dup")

    def test_missing_dep(self, tmp_path: Path) -> None:
        """Blocks queued jobs that depend on a nonexistent job ID."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        store.enqueue(TaskSpec(id="a", title="A"), job_id="a", depends_on=["ghost"])
        assert store.next_runnable() is None
        assert store.get("a").status == "blocked"

    def test_pending_dep_runs_after_completion(self, tmp_path: Path) -> None:
        """Leaves child queued on pending dep and completes once the dep finishes."""
        settings = _settings()
        calls: list[str] = []

        class FakeWorker:
            async def run(self, task: TaskSpec, prompt: str, cwd: Path) -> WorkerResult:
                del prompt, cwd
                calls.append(task.id)
                return WorkerResult(ok=True, output="done")

        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        store.enqueue(TaskSpec(id="pre", title="Pre"), job_id="pre")
        child = TaskSpec(id="child", title="Child")
        store.enqueue(child, job_id="child", depends_on=["pre"])

        child_dir = store.job_dir("child")
        shutil.rmtree(child_dir / "logs")
        shutil.rmtree(child_dir / "outputs")

        pending = _run_gate(store, settings, child, "child", FakeWorker())
        assert pending.status == "queued"
        assert pending.attempts == 0
        assert pending.error is None
        assert calls == []
        assert not (child_dir / "logs").exists()
        assert not (child_dir / "outputs").exists()

        store.update_status("pre", "running", increment_attempts=True)
        still_pending = _run_gate(store, settings, child, "child", FakeWorker())
        assert still_pending.status == "queued"
        assert still_pending.attempts == 0
        assert calls == []

        store.update_status("pre", "completed")
        completed = _run_gate(store, settings, child, "child", FakeWorker())
        assert completed.status == "completed"
        assert completed.attempts == 1
        assert calls == ["child"]
        assert (child_dir / "logs").is_dir()
        assert (child_dir / "outputs").is_dir()

    def test_terminal_deps_block_with_artifacts(self, tmp_path: Path) -> None:
        """Blocks missing, failed, blocked, and transitively failed deps with reports."""
        settings = _settings()
        calls: list[str] = []

        class FakeWorker:
            async def run(self, task: TaskSpec, prompt: str, cwd: Path) -> WorkerResult:
                del prompt, cwd
                calls.append(task.id)
                return WorkerResult(ok=True, output="done")

        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        child = TaskSpec(id="child", title="Child")
        store.enqueue(child, job_id="orphan", depends_on=["ghost"])
        store.enqueue(TaskSpec(id="root", title="Root"), job_id="root")
        store.enqueue(child, job_id="direct-fail", depends_on=["root"])
        store.enqueue(child, job_id="mid", depends_on=["root"])
        store.enqueue(child, job_id="leaf", depends_on=["mid"])
        store.enqueue(TaskSpec(id="blk", title="Blocked"), job_id="blk")
        store.enqueue(child, job_id="after-blk", depends_on=["blk"])

        store.update_status("root", "failed", error="boom")
        store.update_status("blk", "blocked", error="stuck")

        orphan_dir = store.job_dir("orphan")
        shutil.rmtree(orphan_dir / "logs")
        shutil.rmtree(orphan_dir / "outputs")

        cases = [
            ("orphan", "Missing dependency: ghost"),
            ("direct-fail", "root (failed)"),
            ("after-blk", "blk (blocked)"),
            ("leaf", "root (failed)"),
        ]
        for jid, expected in cases:
            result = _run_gate(store, settings, child, jid, FakeWorker())
            assert result.status == "blocked"
            assert result.attempts == 0
            assert expected in str(result.error)
            status_path = store.job_dir(jid) / "status.json"
            report_path = store.job_dir(jid) / "report.md"
            assert status_path.is_file()
            assert report_path.is_file()
            payload = json.loads(status_path.read_text(encoding="utf-8"))
            assert payload["status"] == "blocked"
            assert payload["attempts"] == 0
            assert payload["error"] == result.error
            report = report_path.read_text(encoding="utf-8")
            assert "- Status: blocked" in report
            assert str(result.error) in report

        assert not (orphan_dir / "logs").exists()
        assert not (orphan_dir / "outputs").exists()
        assert calls == []

    def test_check_prerequisites(self, tmp_path: Path) -> None:
        """Classifies pending, missing, failed, blocked, transitive, and ready deps."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        store.enqueue(TaskSpec(id="pre", title="Pre"), job_id="pre")
        store.enqueue(TaskSpec(id="mid", title="Mid"), job_id="mid", depends_on=["pre"])
        store.enqueue(TaskSpec(id="leaf", title="Leaf"), job_id="leaf", depends_on=["mid"])
        store.enqueue(TaskSpec(id="orphan", title="Orphan"), job_id="orphan", depends_on=["ghost"])

        orphan_check = store.check_prerequisites("orphan")
        assert orphan_check.state == "blocked"
        assert "Missing dependency: ghost" in str(orphan_check.reason)

        mid_check = store.check_prerequisites("mid")
        assert mid_check.state == "pending"
        assert "pre (queued)" in str(mid_check.reason)

        store.update_status("pre", "running")
        assert store.check_prerequisites("mid").state == "pending"
        store.update_status("pre", "waiting_review")
        assert store.check_prerequisites("mid").state == "pending"

        store.update_status("pre", "failed", error="boom")
        leaf_check = store.check_prerequisites("leaf")
        assert leaf_check.state == "blocked"
        assert leaf_check.reason == "Dependency failed or blocked: pre (failed)"

        store.update_status("pre", "completed")
        assert store.check_prerequisites("mid") == PrerequisiteCheck(state="ready")

    def test_claim_for_run_prevents_double_claim(self, tmp_path: Path) -> None:
        """Claims a queued job once and reports not_queued on subsequent claims."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        store.enqueue(TaskSpec(id="solo", title="Solo"), job_id="solo")

        first = store.claim_for_run("solo")
        assert first.outcome == "claimed"
        assert first.job.status == "running"
        assert first.job.attempts == 1

        second = store.claim_for_run("solo")
        assert second.outcome == "not_queued"
        assert second.job.status == "running"
        assert second.job.attempts == 1
