"""Tests for task/queue YAML schemas and SQLite WAL DAG store."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from orchestrator.queue import JobStore, TaskSpec, load_queue_spec, load_task_spec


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

    def test_persists_runnable_input(self, tmp_path: Path) -> None:
        """Persists full task, prompt, and checks so a fresh store can resume a job."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        task = TaskSpec(
            id="demo",
            title="Demo",
            worker="api",
            profile="code-worker",
            checks=[{"name": "unit", "kind": "shell", "command": "pytest"}],
        )
        store.enqueue(task, job_id="j1", prompt="do the thing")
        reopened = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        restored, prompt = reopened.runnable_input("j1")
        assert prompt == "do the thing"
        assert restored == task
        assert restored.checks[0].command == "pytest"

    def test_migrates_legacy_db(self, tmp_path: Path) -> None:
        """Adds input_json to pre-existing DBs and synthesizes runnable input."""
        import sqlite3

        db = tmp_path / "hao.db"
        conn = sqlite3.connect(db)
        conn.executescript(
            "CREATE TABLE jobs (job_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, "
            "title TEXT NOT NULL, status TEXT NOT NULL, worker TEXT NOT NULL, "
            "profile TEXT NOT NULL, depends_on_json TEXT NOT NULL, attempts INTEGER NOT NULL "
            "DEFAULT 0, review_rounds INTEGER NOT NULL DEFAULT 0, "
            "checkpoint_json TEXT NOT NULL DEFAULT '{}', error TEXT, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
        )
        conn.execute(
            "INSERT INTO jobs VALUES ('old', 'legacy', 'Legacy', 'queued', 'api', "
            "'code-worker', '[]', 0, 0, '{}', NULL, '2026-01-01', '2026-01-01')"
        )
        conn.commit()
        conn.close()
        store = JobStore(db, tmp_path / "jobs")
        task, prompt = store.runnable_input("old")
        assert task.id == "legacy"
        assert task.worker == "api"
        assert prompt == "Legacy"
        # New enqueues still work on the migrated DB.
        store.enqueue(TaskSpec(id="new", title="New"), job_id="n1", prompt="hi")
        assert store.runnable_input("n1")[1] == "hi"

    def test_depends_on_override_round_trip(self, tmp_path: Path) -> None:
        """Preserves enqueue-time depends_on override across runnable_input()."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        task = TaskSpec(id="demo", title="Demo", depends_on=["orig"])
        store.enqueue(task, job_id="j1", depends_on=["override-a", "override-b"], prompt="go")
        reopened = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        restored, prompt = reopened.runnable_input("j1")
        assert restored.depends_on == ["override-a", "override-b"]
        assert prompt == "go"
        assert reopened.get("j1").depends_on == ("override-a", "override-b")
