"""Persistent SQLite WAL DAG state store for orchestrator jobs."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from orchestrator.queue.models import (
    JobRecord,
    JobStatus,
    TaskSpec,
    WorkerKind,
    validate_safe_id,
)

PrerequisiteState = Literal["ready", "pending", "blocked"]
ClaimOutcome = Literal["claimed", "pending", "blocked", "not_queued"]


@dataclass(frozen=True, slots=True)
class PrerequisiteCheck:
    """Classification of a job's dependency prerequisites."""

    state: PrerequisiteState
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ClaimResult:
    """Atomic result of attempting to claim a job for execution."""

    job: JobRecord
    outcome: ClaimOutcome
    reason: str | None = None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    worker TEXT NOT NULL,
    profile TEXT NOT NULL,
    depends_on_json TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    review_rounds INTEGER NOT NULL DEFAULT 0,
    checkpoint_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _row_to_record(row: sqlite3.Row) -> JobRecord:
    return JobRecord(
        job_id=str(row["job_id"]),
        task_id=str(row["task_id"]),
        title=str(row["title"]),
        status=cast(JobStatus, row["status"]),
        worker=cast(WorkerKind, row["worker"]),
        profile=str(row["profile"]),
        depends_on=tuple(json.loads(str(row["depends_on_json"]))),
        attempts=int(row["attempts"]),
        review_rounds=int(row["review_rounds"]),
        checkpoint=dict(json.loads(str(row["checkpoint_json"]))),
        error=str(row["error"]) if row["error"] is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _prerequisite_block_reason(rec: JobRecord, by_id: dict[str, JobRecord]) -> str | None:
    """Return why rec is blocked by missing/failed/blocked deps or ancestors, else None."""
    queue: deque[str] = deque(rec.depends_on)
    visited: set[str] = {rec.job_id}
    while queue:
        dep_id = queue.popleft()
        if dep_id in visited:
            continue
        visited.add(dep_id)
        dep = by_id.get(dep_id)
        if dep is None:
            return f"Missing dependency: {dep_id}"
        if dep.status in ("failed", "blocked"):
            return f"Dependency failed or blocked: {dep_id} ({dep.status})"
        if dep.status != "completed":
            queue.extend(dep.depends_on)
    return None


def _evaluate_prerequisites(rec: JobRecord, by_id: dict[str, JobRecord]) -> PrerequisiteCheck:
    """Classify rec's prerequisites as ready, pending, or permanently blocked."""
    block_reason = _prerequisite_block_reason(rec, by_id)
    if block_reason is not None:
        return PrerequisiteCheck(state="blocked", reason=block_reason)
    for dep in rec.depends_on:
        status = by_id[dep].status
        if status != "completed":
            return PrerequisiteCheck(
                state="pending",
                reason=f"Dependency not completed: {dep} ({status})",
            )
    return PrerequisiteCheck(state="ready")


def _has_cycle(graph: dict[str, tuple[str, ...]]) -> bool:
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for dep in graph.get(node, ()):
            if dep in graph and dfs(dep):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    return any(dfs(node) for node in graph)


class JobStore:
    """SQLite WAL-backed DAG job queue with per-job directory layout."""

    def __init__(self, db_path: Path, jobs_dir: Path) -> None:
        self.db_path = db_path
        self.jobs_dir = jobs_dir
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def job_dir(self, job_id: str) -> Path:
        """Return the validated artifact directory inside jobs_dir for a job."""
        safe_id = validate_safe_id(job_id, "job id")
        root = self.jobs_dir.resolve()
        target = (root / safe_id).resolve()
        if not target.is_relative_to(root):
            raise ValueError(f"Job directory escapes jobs_dir: {job_id!r}")
        return target

    def enqueue(
        self,
        task: TaskSpec,
        *,
        job_id: str | None = None,
        depends_on: list[str] | None = None,
    ) -> JobRecord:
        """Insert a queued job, reject cyclic/duplicate IDs, and create job directories."""
        jid = validate_safe_id(job_id or f"{task.id}-{uuid.uuid4().hex[:8]}", "job id")
        deps = tuple(task.depends_on if depends_on is None else depends_on)
        if jid in deps:
            raise ValueError(f"Job {jid!r} cannot depend on itself")

        now = _now_iso()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute("SELECT job_id, depends_on_json FROM jobs").fetchall()
                graph: dict[str, tuple[str, ...]] = {
                    str(r["job_id"]): tuple(json.loads(str(r["depends_on_json"]))) for r in rows
                }
                graph[jid] = deps
                if _has_cycle(graph):
                    raise ValueError(f"Dependency cycle detected when enqueuing {jid!r}")

                conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, task_id, title, status, worker, profile,
                        depends_on_json, attempts, review_rounds, checkpoint_json,
                        error, created_at, updated_at
                    ) VALUES (?, ?, ?, 'queued', ?, ?, ?, 0, 0, '{}', NULL, ?, ?)
                    """,
                    (
                        jid,
                        task.id,
                        task.title,
                        task.worker,
                        task.profile,
                        json.dumps(list(deps)),
                        now,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (jid,)).fetchone()
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise ValueError(f"Job already exists: {jid!r}") from exc
            except Exception:
                conn.rollback()
                raise

        run_dir = self.job_dir(jid)
        (run_dir / "logs").mkdir(parents=True, exist_ok=True)
        (run_dir / "outputs").mkdir(parents=True, exist_ok=True)
        return _row_to_record(row)

    def get(self, job_id: str) -> JobRecord:
        """Fetch a single job by ID or raise KeyError."""
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown job: {job_id!r}")
        return _row_to_record(row)

    def list_jobs(self, status: JobStatus | None = None) -> list[JobRecord]:
        """List jobs ordered by creation time, optionally filtered by status."""
        with closing(self._connect()) as conn:
            if status is None:
                rows = conn.execute("SELECT * FROM jobs ORDER BY created_at, rowid").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY created_at, rowid",
                    (status,),
                ).fetchall()
        return [_row_to_record(row) for row in rows]

    def next_runnable(self) -> JobRecord | None:
        """Block jobs with failed/blocked/missing dependencies and return oldest runnable job."""
        with closing(self._connect()) as conn, conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY created_at, rowid").fetchall()
            records = [_row_to_record(row) for row in rows]
            by_id = {rec.job_id: rec for rec in records}

            changed = True
            while changed:
                changed = False
                for rec in records:
                    if rec.status != "queued":
                        continue
                    reason = _prerequisite_block_reason(rec, by_id)
                    if reason is not None:
                        now = _now_iso()
                        conn.execute(
                            "UPDATE jobs SET status = 'blocked', error = ?, updated_at = ? "
                            "WHERE job_id = ?",
                            (reason, now, rec.job_id),
                        )
                        rec.status = "blocked"
                        rec.error = reason
                        rec.updated_at = now
                        changed = True

            for rec in records:
                if rec.status != "queued":
                    continue
                if all(d in by_id and by_id[d].status == "completed" for d in rec.depends_on):
                    return rec
        return None

    def check_prerequisites(self, job_id: str) -> PrerequisiteCheck:
        """Classify job_id's prerequisites as ready, pending, or blocked."""
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY created_at, rowid").fetchall()
        by_id = {str(r["job_id"]): _row_to_record(r) for r in rows}
        rec = by_id.get(job_id)
        if rec is None:
            raise KeyError(f"Unknown job: {job_id!r}")
        return _evaluate_prerequisites(rec, by_id)

    def claim_for_run(self, job_id: str) -> ClaimResult:
        """Atomically check prerequisites and transition a queued job to running or blocked."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute("SELECT * FROM jobs ORDER BY created_at, rowid").fetchall()
                by_id = {str(r["job_id"]): _row_to_record(r) for r in rows}
                rec = by_id.get(job_id)
                if rec is None:
                    raise KeyError(f"Unknown job: {job_id!r}")

                if rec.status != "queued":
                    conn.rollback()
                    return ClaimResult(
                        job=rec,
                        outcome="not_queued",
                        reason=f"Job is {rec.status}",
                    )

                check = _evaluate_prerequisites(rec, by_id)
                if check.state == "pending":
                    conn.rollback()
                    return ClaimResult(job=rec, outcome="pending", reason=check.reason)

                now = _now_iso()
                if check.state == "blocked":
                    conn.execute(
                        "UPDATE jobs SET status = 'blocked', error = ?, updated_at = ? "
                        "WHERE job_id = ?",
                        (check.reason, now, job_id),
                    )
                    updated = conn.execute(
                        "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
                    ).fetchone()
                    conn.commit()
                    return ClaimResult(
                        job=_row_to_record(updated),
                        outcome="blocked",
                        reason=check.reason,
                    )

                conn.execute(
                    "UPDATE jobs "
                    "SET status = 'running', attempts = attempts + 1, error = NULL, updated_at = ? "
                    "WHERE job_id = ?",
                    (now, job_id),
                )
                updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                conn.commit()
                return ClaimResult(job=_row_to_record(updated), outcome="claimed")
            except Exception:
                conn.rollback()
                raise

    def update_status(
        self,
        job_id: str,
        status: JobStatus,
        *,
        error: str | None = None,
        increment_attempts: bool = False,
        increment_review: bool = False,
        checkpoint: dict[str, Any] | None = None,
    ) -> JobRecord:
        """Atomically update job state, counters, error message, and optional checkpoint."""
        now = _now_iso()
        att_inc = 1 if increment_attempts else 0
        rev_inc = 1 if increment_review else 0
        with closing(self._connect()) as conn, conn:
            if checkpoint is None:
                cur = conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, error = ?, attempts = attempts + ?,
                        review_rounds = review_rounds + ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (status, error, att_inc, rev_inc, now, job_id),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?, error = ?, attempts = attempts + ?,
                        review_rounds = review_rounds + ?, checkpoint_json = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (status, error, att_inc, rev_inc, json.dumps(checkpoint), now, job_id),
                )
            if cur.rowcount == 0:
                raise KeyError(f"Unknown job: {job_id!r}")
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return _row_to_record(row)
