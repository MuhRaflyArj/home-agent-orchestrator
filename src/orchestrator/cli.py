"""Thin Typer CLI composition root for hao."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from dotenv import load_dotenv

from orchestrator.config import load_settings, parse_loopback_listen, validate_settings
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

    if env_file.is_file():
        load_dotenv(env_file, override=False)
    if not os.environ.get("ROUTER_API_KEY"):
        typer.echo(
            "[hao] ERROR: Missing required secret environment variable: ROUTER_API_KEY",
            err=True,
        )
        raise typer.Exit(code=1)

    uvicorn.run(create_app(settings_cfg), host=listen_host, port=listen_port)


def main() -> None:
    """Entrypoint for the hao console script."""
    app()
