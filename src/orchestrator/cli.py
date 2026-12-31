"""Thin Typer CLI composition root for hao."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from dotenv import load_dotenv

from orchestrator.clients import sync_client_configs
from orchestrator.config import load_settings, parse_loopback_listen, validate_settings
from orchestrator.mcp_server import McpServer, create_mcp_app
from orchestrator.queue import JobStatus, JobStore, load_task_spec
from orchestrator.runner import execute_job
from router.app import create_app

app = typer.Typer(
    name="hao",
    help="home-agent-orchestrator CLI.",
    no_args_is_help=True,
)
config_app = typer.Typer(
    name="config",
    help="Validate declarative configuration files.",
    no_args_is_help=True,
)
app.add_typer(config_app, name="config")

SettingsOption = Annotated[
    Path,
    typer.Option("--settings", help="Path to settings.yaml."),
]
EnvFileOption = Annotated[
    Path,
    typer.Option("--env-file", help="Path to .env file."),
]
DbOption = Annotated[
    Path,
    typer.Option("--db", help="Path to SQLite job queue database."),
]
JobsDirOption = Annotated[
    Path,
    typer.Option("--jobs-dir", help="Directory for per-job logs, reports, and outputs."),
]


def _load_env(env_file: Path) -> None:
    if env_file.is_file():
        load_dotenv(env_file, override=False)


def _open_store(db: Path, jobs_dir: Path) -> JobStore:
    return JobStore(db, jobs_dir)


def _mcp_service_urls(settings: Path | None) -> tuple[str, str]:
    """Return (router_url, remotion_url) from settings, or defaults when omitted and absent."""
    if settings is None:
        settings = Path("settings.yaml")
        if not settings.is_file():
            return "http://127.0.0.1:4000", "http://127.0.0.1:3001"
    cfg = load_settings(settings)
    router_host, router_port = parse_loopback_listen(cfg.router.listen)
    remotion_host, remotion_port = parse_loopback_listen(cfg.modules.remotion.listen)
    return (
        f"http://{router_host}:{router_port}",
        f"http://{remotion_host}:{remotion_port}",
    )


@config_app.command("check")
def config_check(
    settings: SettingsOption = Path("settings.yaml"),
    env_file: EnvFileOption = Path(".env"),
    allow_missing_secrets: Annotated[
        bool,
        typer.Option(
            "--allow-missing-secrets",
            help="Report missing secret env vars as warnings instead of failing.",
        ),
    ] = False,
) -> None:
    """Validate settings.yaml and secret environment variables."""
    try:
        settings_cfg, missing = validate_settings(
            settings_path=settings,
            env_file=env_file,
            allow_missing_secrets=allow_missing_secrets,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        typer.echo(f"[hao] ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(
        f"[hao] OK: {len(settings_cfg.endpoints)} endpoints, "
        f"{len(settings_cfg.profiles)} profiles, "
        f"router={settings_cfg.router.listen}"
    )
    if missing:
        typer.echo(f"[hao] WARN: missing secrets: {', '.join(missing)}")


@app.command("router")
def run_router(
    host: Annotated[
        str | None,
        typer.Option("--host", help="Loopback bind host (must be 127.0.0.1)."),
    ] = None,
    port: Annotated[
        int | None,
        typer.Option("--port", help="Loopback bind port."),
    ] = None,
    settings: SettingsOption = Path("settings.yaml"),
    env_file: EnvFileOption = Path(".env"),
) -> None:
    """Run the loopback Model Router on 127.0.0.1."""
    try:
        settings_cfg = load_settings(settings)
        default_host, default_port = parse_loopback_listen(settings_cfg.router.listen)
        listen_host, listen_port = parse_loopback_listen(
            f"{host or default_host}:{port if port is not None else default_port}"
        )
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"[hao] ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    _load_env(env_file)
    if not os.environ.get("ROUTER_API_KEY"):
        typer.echo(
            "[hao] ERROR: Missing required secret environment variable: ROUTER_API_KEY",
            err=True,
        )
        raise typer.Exit(code=1)

    uvicorn.run(create_app(settings_cfg), host=listen_host, port=listen_port)


@app.command("enqueue")
def enqueue_task(
    task_file: Annotated[Path, typer.Argument(help="Path to task.yaml.")],
    job_id: Annotated[
        str | None, typer.Option("--job-id", help="Optional explicit job ID.")
    ] = None,
    db: DbOption = Path("jobs/hao.db"),
    jobs_dir: JobsDirOption = Path("jobs"),
) -> None:
    """Enqueue a task.yaml into the SQLite WAL DAG queue."""
    try:
        task = load_task_spec(task_file)
        store = _open_store(db, jobs_dir)
        job = store.enqueue(task, job_id=job_id)
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"[hao] ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"[hao] Enqueued {job.job_id} ({job.status})")


@app.command("run")
def run_task(
    task_file: Annotated[Path, typer.Argument(help="Path to task.yaml.")],
    settings: SettingsOption = Path("settings.yaml"),
    env_file: EnvFileOption = Path(".env"),
    db: DbOption = Path("jobs/hao.db"),
    jobs_dir: JobsDirOption = Path("jobs"),
) -> None:
    """Enqueue and immediately execute a single task.yaml."""
    try:
        settings_cfg = load_settings(settings)
        task = load_task_spec(task_file)
        task_root = task_file.parent.resolve()
        prompt_path = (task_root / task.prompt_file).resolve()
        if not prompt_path.is_relative_to(task_root):
            raise ValueError(f"prompt_file escapes task directory: {task.prompt_file!r}")
        prompt = prompt_path.read_text(encoding="utf-8") if prompt_path.is_file() else task.title
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"[hao] ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    _load_env(env_file)
    router_key = os.environ.get("ROUTER_API_KEY", "").strip()
    if not router_key:
        typer.echo(
            "[hao] ERROR: Missing required secret environment variable: ROUTER_API_KEY",
            err=True,
        )
        raise typer.Exit(code=1)

    store = _open_store(db, jobs_dir)
    job = store.enqueue(task)
    result = asyncio.run(
        execute_job(
            store,
            task,
            job.job_id,
            prompt=prompt,
            settings=settings_cfg,
            router_key=router_key,
        )
    )
    typer.echo(f"[hao] {result.job_id}: {result.status}")
    if result.status == "failed":
        raise typer.Exit(code=1)


@app.command("status")
def status_cmd(
    job_id: Annotated[str | None, typer.Argument(help="Optional job ID.")] = None,
    db: DbOption = Path("jobs/hao.db"),
    jobs_dir: JobsDirOption = Path("jobs"),
) -> None:
    """Show status for one job or list all queued/executed jobs."""
    store = _open_store(db, jobs_dir)
    try:
        jobs = [store.get(job_id)] if job_id else store.list_jobs()
    except KeyError as exc:
        typer.echo(f"[hao] ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if not jobs:
        typer.echo("[hao] No jobs found.")
        return
    for job in jobs:
        typer.echo(f"{job.job_id}\t{job.status}\t{job.worker}\t{job.profile}\t{job.title}")


@app.command("report")
def report_cmd(
    job_id: Annotated[str, typer.Argument(help="Job ID.")],
    db: DbOption = Path("jobs/hao.db"),
    jobs_dir: JobsDirOption = Path("jobs"),
) -> None:
    """Print the Markdown report for a job."""
    store = _open_store(db, jobs_dir)
    path = store.job_dir(job_id) / "report.md"
    if not path.is_file():
        typer.echo(f"[hao] ERROR: Report not found for job {job_id!r}", err=True)
        raise typer.Exit(code=1)
    typer.echo(path.read_text(encoding="utf-8"))


@app.command("logs")
def logs_cmd(
    job_id: Annotated[str, typer.Argument(help="Job ID.")],
    db: DbOption = Path("jobs/hao.db"),
    jobs_dir: JobsDirOption = Path("jobs"),
) -> None:
    """Print worker logs for a job."""
    store = _open_store(db, jobs_dir)
    path = store.job_dir(job_id) / "logs" / "worker.log"
    if not path.is_file():
        typer.echo(f"[hao] ERROR: Logs not found for job {job_id!r}", err=True)
        raise typer.Exit(code=1)
    typer.echo(path.read_text(encoding="utf-8"))


@app.command("approve")
def approve_cmd(
    job_id: Annotated[str, typer.Argument(help="Job ID waiting for review.")],
    reject: Annotated[bool, typer.Option("--reject", help="Mark the job as failed.")] = False,
    reason: Annotated[str, typer.Option("--reason", help="Optional note.")] = "",
    db: DbOption = Path("jobs/hao.db"),
    jobs_dir: JobsDirOption = Path("jobs"),
) -> None:
    """Approve or reject a job in waiting_review state."""
    store = _open_store(db, jobs_dir)
    try:
        current = store.get(job_id)
    except KeyError as exc:
        typer.echo(f"[hao] ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if current.status != "waiting_review":
        typer.echo(
            f"[hao] ERROR: Job {job_id!r} is in state {current.status!r}, not waiting_review",
            err=True,
        )
        raise typer.Exit(code=1)

    target: JobStatus = "failed" if reject else "completed"
    updated = store.update_status(job_id, target, error=reason or None if reject else None)
    typer.echo(f"[hao] {updated.job_id}: {updated.status}")


@app.command("mcp")
def mcp_cmd(
    transport: Annotated[
        str,
        typer.Option("--transport", help="Transport mode: stdio or http."),
    ] = "stdio",
    host: Annotated[
        str,
        typer.Option("--host", help="Loopback bind host for HTTP mode (must be 127.0.0.1)."),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", help="Loopback bind port for HTTP mode."),
    ] = 4001,
    db: DbOption = Path("jobs/hao.db"),
    jobs_dir: JobsDirOption = Path("jobs"),
    settings: Annotated[
        Path | None,
        typer.Option(
            "--settings",
            help="Path to settings.yaml (uses settings.yaml if present, else loopback defaults).",
        ),
    ] = None,
    env_file: EnvFileOption = Path(".env"),
) -> None:
    """Run the unified orchestration MCP server over stdio or loopback HTTP."""
    if transport not in {"stdio", "http"}:
        typer.echo(
            f"[hao] ERROR: Unsupported transport {transport!r} (use stdio or http)", err=True
        )
        raise typer.Exit(code=1)

    listen_host = ""
    listen_port = 0
    if transport == "http":
        try:
            listen_host, listen_port = parse_loopback_listen(f"{host}:{port}")
        except ValueError as exc:
            typer.echo(f"[hao] ERROR: {exc}", err=True)
            raise typer.Exit(code=1) from exc

    _load_env(env_file)
    try:
        router_url, remotion_url = _mcp_service_urls(settings)
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"[hao] ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if transport == "stdio":
        store = _open_store(db, jobs_dir)
        McpServer(store, remotion_url=remotion_url, router_url=router_url).run_stdio()
        return

    if not os.environ.get("ROUTER_API_KEY", "").strip():
        typer.echo(
            "[hao] ERROR: Missing required secret environment variable: ROUTER_API_KEY",
            err=True,
        )
        raise typer.Exit(code=1)

    store = _open_store(db, jobs_dir)
    uvicorn.run(
        create_mcp_app(store, remotion_url=remotion_url, router_url=router_url),
        host=listen_host,
        port=listen_port,
    )


@app.command("sync-configs")
def sync_configs_cmd(
    settings: SettingsOption = Path("settings.yaml"),
    env_file: EnvFileOption = Path(".env"),
    client: Annotated[
        list[str] | None,
        typer.Option(
            "--client",
            help="Limit sync to specific client(s): hermes, opencode, obsidian.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print rendered configs without writing files."),
    ] = False,
    hermes_dir: Annotated[
        Path | None,
        typer.Option("--hermes-dir", help="Override ~/.hermes output directory."),
    ] = None,
    opencode_path: Annotated[
        Path | None,
        typer.Option("--opencode-path", help="Override OpenCode opencode.json output path."),
    ] = None,
    obsidian_path: Annotated[
        Path | None,
        typer.Option("--obsidian-path", help="Override Obsidian reference JSON output path."),
    ] = None,
) -> None:
    """Generate idempotent configs for Hermes Agent, OpenCode, and Obsidian."""
    try:
        settings_cfg = load_settings(settings)
        _load_env(env_file)
        results = sync_client_configs(
            settings_cfg,
            router_api_key=None if dry_run else os.environ.get("ROUTER_API_KEY"),
            hermes_dir=hermes_dir,
            opencode_path=opencode_path,
            obsidian_path=obsidian_path,
            only=set(client) if client else None,
            dry_run=dry_run,
        )
    except (FileNotFoundError, RuntimeError, ValueError, OSError) as exc:
        typer.echo(f"[hao] ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if not results:
        typer.echo("[hao] No enabled clients to sync.")
        return

    for item in results:
        typer.echo(f"[hao] [{item.status}] {item.client}: {item.path}")
        if dry_run:
            typer.echo(item.preview.rstrip("\n"))


def main() -> None:
    """Entrypoint for the hao console script."""
    app()
