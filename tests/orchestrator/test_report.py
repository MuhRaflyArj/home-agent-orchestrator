"""Tests for JSON status and Markdown job artifact reporting."""

from __future__ import annotations

import json
from pathlib import Path

from orchestrator.queue.models import JobRecord, JobStatus
from orchestrator.report import write_job_artifacts


def _make_job(*, status: JobStatus = "completed", error: str | None = None) -> JobRecord:
    return JobRecord(
        job_id="job-1",
        task_id="task-1",
        title="Sample job",
        status=status,
        worker="api",
        profile="code-worker",
        depends_on=("dep-1",),
        attempts=2,
        review_rounds=1,
        checkpoint={"step": "done"},
        error=error,
        created_at="2026-12-30T00:00:00+00:00",
        updated_at="2026-12-30T00:05:00+00:00",
    )


class TestJobReport:
    def test_writes_full_artifacts(self, tmp_path: Path) -> None:
        """Writes status.json and report.md with checks, summary, error, and diff."""
        job = _make_job(status="failed", error="check failed")
        status_path, report_path = write_job_artifacts(
            tmp_path / "job-1",
            job,
            summary="Applied patch.",
            checks=[("unit", True, "all passed"), ("lint", False, "1 error")],
            diff="diff --git a/a.py b/a.py\n+x = 1\n",
        )

        payload = json.loads(status_path.read_text(encoding="utf-8"))
        assert payload["job_id"] == "job-1"
        assert payload["status"] == "failed"
        assert payload["attempts"] == 2
        assert payload["review_rounds"] == 1
        assert payload["error"] == "check failed"
        assert payload["checks"] == [
            {"name": "unit", "passed": True, "output": "all passed"},
            {"name": "lint", "passed": False, "output": "1 error"},
        ]

        report = report_path.read_text(encoding="utf-8")
        assert "job-1" in report
        assert "failed" in report
        assert "Attempts: 2" in report
        assert "Review rounds: 1" in report
        assert "[PASS] unit: all passed" in report
        assert "[FAIL] lint: 1 error" in report
        assert "Applied patch." in report
        assert "check failed" in report
        assert "```diff" in report
        assert "+x = 1" in report

    def test_writes_minimal_artifacts(self, tmp_path: Path) -> None:
        """Writes valid artifacts when optional summary, checks, error, and diff are omitted."""
        job = _make_job()
        status_path, report_path = write_job_artifacts(tmp_path / "job-min", job)

        payload = json.loads(status_path.read_text(encoding="utf-8"))
        assert payload["checks"] == []
        assert payload["error"] is None

        report = report_path.read_text(encoding="utf-8")
        assert "- None" in report
        assert "## Error" not in report
        assert "## Diff" not in report
