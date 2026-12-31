"""Single-job execution pipeline wiring store, worker, checks, and review."""

from __future__ import annotations

import os
from pathlib import Path

import httpx

from orchestrator.checks import CheckOutcome, run_checks
from orchestrator.config import SettingsConfig
from orchestrator.queue import JobRecord, JobStatus, JobStore, TaskSpec
from orchestrator.report import write_job_artifacts
from orchestrator.review import notify_ntfy, run_automated_review
from orchestrator.workers import WorkerAdapter, build_worker


def _format_checks(outcomes: list[CheckOutcome]) -> str:
    if not outcomes:
        return "No checks configured."
    return "\n".join(
        f"- {'PASS' if item.passed else 'FAIL'} {item.name}: {item.summary}" for item in outcomes
    )


async def execute_job(
    store: JobStore,
    task: TaskSpec,
    job_id: str,
    *,
    prompt: str,
    settings: SettingsConfig,
    router_key: str,
    worker: WorkerAdapter | None = None,
    cwd: Path | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> JobRecord:
    """Run one queued job through worker, checks, report writing, and review gates."""
    router_url = f"http://{settings.router.listen}"
    run_dir = store.job_dir(job_id)
    claim = store.claim_for_run(job_id)
    if claim.outcome == "blocked":
        write_job_artifacts(run_dir, claim.job, summary=claim.reason or "")
        return claim.job
    if claim.outcome != "claimed":
        return claim.job

    job = claim.job
    logs_dir = run_dir / "logs"
    outputs_dir = run_dir / "outputs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    outputs_dir.mkdir(parents=True, exist_ok=True)
    run_cwd = cwd or Path.cwd()
    check_outcomes: list[CheckOutcome] = []
    worker_output = ""
    try:
        adapter = worker or build_worker(task.worker, router_url, router_key)
        result = await adapter.run(task, prompt, run_cwd)
        worker_output = result.output
        (logs_dir / "worker.log").write_text(worker_output, encoding="utf-8")

        if not result.ok:
            job = store.update_status(job_id, "failed", error=worker_output or "Worker failed")
            write_job_artifacts(run_dir, job, summary=worker_output)
            return job

        if task.checks:
            check_outcomes = await run_checks(task.checks, run_cwd, outputs_dir)
            if not all(item.passed for item in check_outcomes):
                summary = _format_checks(check_outcomes)
                job = store.update_status(job_id, "failed", error="Checks failed")
                write_job_artifacts(
                    run_dir,
                    job,
                    summary=summary,
                    checks=[(c.name, c.passed, c.summary) for c in check_outcomes],
                )
                return job

        if task.require_human_approval:
            job = store.update_status(
                job_id,
                "waiting_review",
                checkpoint={"stage": "human_approval"},
            )
            ntfy_url = os.environ.get("NTFY_URL")
            if settings.apps.get("ntfy") and ntfy_url:
                await notify_ntfy(
                    ntfy_url,
                    f"hao approval needed: {job_id}",
                    f"Job {job_id} ({task.title}) is waiting for approval.",
                    token=os.environ.get("NTFY_TOKEN"),
                    http_client=http_client,
                )
            write_job_artifacts(
                run_dir,
                job,
                summary=worker_output,
                checks=[(c.name, c.passed, c.summary) for c in check_outcomes],
            )
            return job

        decision = await run_automated_review(
            task,
            router_url,
            router_key,
            worker_output=worker_output,
            checks_summary=_format_checks(check_outcomes),
            http_client=http_client,
        )
        final_status: JobStatus = "completed" if decision.approved else "waiting_review"
        job = store.update_status(
            job_id,
            final_status,
            increment_review=True,
            error=None if decision.approved else decision.reason,
            checkpoint={"review_source": decision.source, "review_reason": decision.reason},
        )
        write_job_artifacts(
            run_dir,
            job,
            summary=worker_output,
            checks=[(c.name, c.passed, c.summary) for c in check_outcomes],
        )
        return job
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        job = store.update_status(job_id, "failed", error=err)
        write_job_artifacts(
            run_dir,
            job,
            summary=worker_output or err,
            checks=[(c.name, c.passed, c.summary) for c in check_outcomes],
        )
        return job
