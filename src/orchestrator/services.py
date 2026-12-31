"""Render and install user-level router and Remotion services (systemd --user / launchd)."""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Literal
from xml.sax.saxutils import escape as xml_escape

from orchestrator.config import load_settings, parse_loopback_listen

REPO_ROOT = Path(__file__).resolve().parents[2]
SYSTEMD_TEMPLATE = REPO_ROOT / "configs" / "systemd" / "hao-router.service.template"
LAUNCHD_TEMPLATE = (
    REPO_ROOT / "configs" / "launchd" / "com.home-agent-orchestrator.router.plist.template"
)
REMOTION_SYSTEMD_TEMPLATE = REPO_ROOT / "configs" / "systemd" / "hao-remotion.service.template"
REMOTION_LAUNCHD_TEMPLATE = (
    REPO_ROOT / "configs" / "launchd" / "com.home-agent-orchestrator.remotion.plist.template"
)

ServiceName = Literal["router", "remotion"]


def render_template(
    template_path: Path, substitutions: dict[str, str], *, xml: bool = False
) -> str:
    """Substitute __KEY__ placeholders, optionally XML-escaping values for plist files."""
    text = template_path.read_text(encoding="utf-8")
    for key, value in substitutions.items():
        text = text.replace(f"__{key}__", xml_escape(value) if xml else value)
    return text


def build_substitutions(
    *,
    repo_root: Path,
    uv_bin: str,
    host: str,
    port: int,
    settings_path: Path,
    env_file: Path,
    log_dir: Path,
) -> dict[str, str]:
    """Build template substitution values after validating strict loopback binding."""
    checked_host, checked_port = parse_loopback_listen(f"{host}:{port}")
    return {
        "REPO_ROOT": str(repo_root),
        "UV_BIN": uv_bin,
        "HOST": checked_host,
        "PORT": str(checked_port),
        "SETTINGS_PATH": str(settings_path),
        "ENV_FILE": str(env_file),
        "LOG_DIR": str(log_dir),
    }


def wait_for_port(host: str, port: int, timeout: float = 10.0) -> None:
    """Poll a loopback TCP port until it accepts connections or timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.25)
    raise RuntimeError(f"Service did not start listening on {host}:{port} within {timeout:.0f}s")


def _resolve_bin(name: str, fallback: Path | None = None) -> str:
    found = shutil.which(name)
    if found:
        candidate = Path(found)
        if not candidate.is_absolute():
            candidate = candidate.resolve()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    if fallback is not None and fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    raise RuntimeError(f"Required command not found: {name}")


def _resolve_uv_bin() -> str:
    """Resolve an absolute executable path for uv."""
    return _resolve_bin("uv", Path.home() / ".local" / "bin" / "uv")


def install_service(
    *,
    settings_path: Path,
    env_file: Path,
    service: ServiceName = "router",
    dry_run: bool = False,
) -> str:
    """Render and optionally enable the platform router or Remotion worker service."""
    settings_cfg = load_settings(settings_path)
    system = platform.system()
    log_dir = Path.home() / "Library" / "Logs" / "home-agent-orchestrator"

    if service == "remotion":
        host, port = parse_loopback_listen(settings_cfg.modules.remotion.listen)
        npm_bin = _resolve_bin("npm")
        subs = {
            **build_substitutions(
                repo_root=REPO_ROOT,
                uv_bin="",
                host=host,
                port=port,
                settings_path=settings_path.resolve(),
                env_file=env_file.resolve(),
                log_dir=log_dir,
            ),
            "NPM_BIN": npm_bin,
            "HW_ACCEL": "true" if settings_cfg.modules.remotion.hw_accel else "false",
            "JOB_RETENTION_DAYS": str(settings_cfg.modules.remotion.job_retention_days),
        }
        systemd_template = REMOTION_SYSTEMD_TEMPLATE
        launchd_template = REMOTION_LAUNCHD_TEMPLATE
        unit_name = "hao-remotion.service"
        plist_name = "com.home-agent-orchestrator.remotion.plist"
    else:
        host, port = parse_loopback_listen(settings_cfg.router.listen)
        uv_bin = _resolve_uv_bin()
        subs = build_substitutions(
            repo_root=REPO_ROOT,
            uv_bin=uv_bin,
            host=host,
            port=port,
            settings_path=settings_path.resolve(),
            env_file=env_file.resolve(),
            log_dir=log_dir,
        )
        systemd_template = SYSTEMD_TEMPLATE
        launchd_template = LAUNCHD_TEMPLATE
        unit_name = "hao-router.service"
        plist_name = "com.home-agent-orchestrator.router.plist"

    if system == "Darwin":
        rendered = render_template(launchd_template, subs, xml=True)
        dest = Path.home() / "Library" / "LaunchAgents" / plist_name
        if dry_run:
            return rendered
        log_dir.mkdir(parents=True, exist_ok=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(rendered, encoding="utf-8")
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(dest)], check=False)
        subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(dest)], check=True)
        wait_for_port(host, port)
        return str(dest)

    if system == "Linux":
        rendered = render_template(systemd_template, subs, xml=False)
        dest = Path.home() / ".config" / "systemd" / "user" / unit_name
        if dry_run:
            return rendered
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(rendered, encoding="utf-8")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", unit_name], check=True)
        subprocess.run(["systemctl", "--user", "restart", unit_name], check=True)
        wait_for_port(host, port)
        return str(dest)

    raise RuntimeError(f"Unsupported OS for service install: {system}")


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for installing hao background services."""
    parser = argparse.ArgumentParser(description="Install hao loopback background services.")
    parser.add_argument("--settings", type=Path, default=None)
    parser.add_argument("--env-file", type=Path, default=REPO_ROOT / ".env")
    parser.add_argument("--service", choices=("router", "remotion"), default="router")
    parser.add_argument("--dry-run", action="store_true", help="Print rendered unit and exit.")
    args = parser.parse_args(argv)

    if args.settings is None:
        default_settings = REPO_ROOT / "settings.yaml"
        settings_path = (
            default_settings if default_settings.is_file() else REPO_ROOT / "settings.example.yaml"
        )
    else:
        settings_path = args.settings

    output = install_service(
        settings_path=settings_path,
        env_file=args.env_file,
        service=args.service,
        dry_run=args.dry_run,
    )
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
