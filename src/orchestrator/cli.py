"""Thin Typer CLI composition root for ``hao``."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from orchestrator.config import (
    MissingSecretError,
    load_settings,
    parse_loopback_listen,
    validate_settings,
)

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
        report = validate_settings(
            settings_path=settings,
            env_file=env_file,
            allow_missing_secrets=allow_missing_secrets,
        )
    except (FileNotFoundError, MissingSecretError, ValueError) as exc:
        typer.echo(f"[hao] ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(
        f"[hao] OK: {len(report.settings.endpoints)} endpoints, "
        f"{len(report.settings.profiles)} profiles, "
        f"router={report.settings.router.listen}"
    )
    if report.missing_secrets:
        typer.echo(f"[hao] WARN: missing secrets: {', '.join(report.missing_secrets)}")
    else:
        typer.echo(f"[hao] Secrets present: {len(report.present_secrets)}")


@app.command("router")
def run_router(
    host: Annotated[
        str,
        typer.Option("--host", help="Loopback bind host (must be 127.0.0.1)."),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", help="Loopback bind port."),
    ] = 4000,
    settings: SettingsOption = Path("settings.yaml"),
    env_file: EnvFileOption = Path(".env"),
) -> None:
    """Run the loopback Model Router on 127.0.0.1."""
    try:
        listen_host, listen_port = parse_loopback_listen(f"{host}:{port}")
        load_settings(settings)
    except (FileNotFoundError, ValueError) as exc:
        typer.echo(f"[hao] ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(
        f"[hao] Router command validated for {listen_host}:{listen_port} "
        f"(env_file={env_file}), not yet wired.",
        err=True,
    )
    raise typer.Exit(code=2)


def main() -> None:
    """Entrypoint for the ``hao`` console script."""
    app()
