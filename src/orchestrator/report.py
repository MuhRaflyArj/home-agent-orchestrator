"""JSON status and Markdown report writers for executed jobs."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from orchestrator.queue import JobRecord, JobStatus, JobStore

_MAX_DIFF_CHARS = 4000


def write_job_artifacts(
    job_dir: Path,
    job: JobRecord,
    *,
    summary: str = "",
    checks: Sequence[tuple[str, bool, str]] | None = None,
    diff: str = "",
) -> tuple[Path, Path]:
    """Write status.json and report.md for a job into job_dir."""
    job_dir.mkdir(parents=True, exist_ok=True)
    check_items = [
        {"name": name, "passed": passed, "output": output}
        for name, passed, output in (checks or ())
    ]

    status_payload = {
        "job_id": job.job_id,
        "task_id": job.task_id,
        "title": job.title,
        "status": job.status,
        "worker": job.worker,
        "profile": job.profile,
        "depends_on": list(job.depends_on),
        "attempts": job.attempts,
        "review_rounds": job.review_rounds,
        "checkpoint": job.checkpoint,
        "error": job.error,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "summary": summary,
        "checks": check_items,
    }
    status_path = job_dir / "status.json"
    status_path.write_text(json.dumps(status_payload, indent=2) + "\n", encoding="utf-8")

    lines = [
        f"# Job {job.job_id}: {job.title}",
        "",
        f"- Job ID: {job.job_id}",
        f"- Task ID: {job.task_id}",
        f"- Status: {job.status}",
        f"- Attempts: {job.attempts}",
        f"- Review rounds: {job.review_rounds}",
        "",
        "## Checks",
    ]
    if check_items:
        for item in check_items:
            verdict = "PASS" if item["passed"] else "FAIL"
            detail = str(item["output"]).strip()
            suffix = f": {detail}" if detail else ""
            lines.append(f"- [{verdict}] {item['name']}{suffix}")
    else:
        lines.append("- None")

    if summary:
        lines.extend(["", "## Summary", "", summary.strip()])

    if job.error:
        lines.extend(["", "## Error", "", job.error.strip()])

    if diff:
        snippet = diff.rstrip("\n")
        if len(snippet) > _MAX_DIFF_CHARS:
            snippet = f"{snippet[:_MAX_DIFF_CHARS]}\n... (truncated)"
        lines.extend(["", "## Diff", "", "```diff", snippet, "```"])

    report_path = job_dir / "report.md"
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return status_path, report_path


def _previous_summary_and_checks(job_dir: Path) -> tuple[str, list[tuple[str, bool, str]]]:
    """Return summary and checks from an existing status.json, or empty defaults."""
    try:
        payload = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", []
    if not isinstance(payload, dict):
        return "", []
    summary = payload.get("summary")
    checks: list[tuple[str, bool, str]] = []
    raw_checks = payload.get("checks")
    if isinstance(raw_checks, list):
        for item in raw_checks:
            if isinstance(item, dict) and "name" in item:
                checks.append(
                    (str(item["name"]), bool(item.get("passed")), str(item.get("output", "")))
                )
    return (summary if isinstance(summary, str) else ""), checks


def decide_job(
    store: JobStore,
    job_id: str,
    *,
    reject: bool = False,
    reason: str = "",
) -> JobRecord:
    """Approve or reject a waiting_review job and refresh its status.json and report.md."""
    current = store.get(job_id)
    if current.status != "waiting_review":
        raise ValueError(f"Job {job_id!r} is in state {current.status!r}, not waiting_review")
    target: JobStatus = "failed" if reject else "completed"
    updated = store.update_status(job_id, target, error=reason or None if reject else None)
    job_dir = store.job_dir(job_id)
    summary, checks = _previous_summary_and_checks(job_dir)
    write_job_artifacts(job_dir, updated, summary=summary, checks=checks)
    return updated
