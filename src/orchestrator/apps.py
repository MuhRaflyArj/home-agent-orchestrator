"""Manage and validate modular Docker Compose app profiles under apps/."""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml
from dotenv import dotenv_values

from orchestrator.config import SettingsConfig, load_settings

REPO_ROOT = Path(__file__).resolve().parents[2]
APPS_DIR = REPO_ROOT / "apps"
COMPOSE_FILE = APPS_DIR / "docker-compose.yml"
_PLACEHOLDER_TOKEN = "<token_here>"
_PLACEHOLDER_URL = "<url_here>"
_SECRET_ASSIGN_RE = re.compile(r"(?i)\b([A-Za-z_][A-Za-z0-9_]*)=[^\s]+")

APP_PROFILES: dict[str, str] = {
    "open_webui": "open-webui",
    "searxng": "searxng",
    "firecrawl": "firecrawl",
    "dify": "dify",
    "khoj": "khoj",
    "paperclip": "paperclip",
    "penpot": "penpot",
    "qdrant": "qdrant",
    "ntfy": "ntfy",
}

APP_HEALTH_URLS: dict[str, str] = {
    "open-webui": "http://127.0.0.1:3000/health",
    "searxng": "http://127.0.0.1:8888/healthz",
    "firecrawl": "http://127.0.0.1:3002/v0/health/readiness",
    "dify": "http://127.0.0.1:8081/",
    "khoj": "http://127.0.0.1:42110/api/health",
    "paperclip": "http://127.0.0.1:3100/api/health",
    "penpot": "http://127.0.0.1:9001/",
    "qdrant": "http://127.0.0.1:6333/healthz",
    "ntfy": "http://127.0.0.1:8090/v1/health",
}


def _is_unspecified_host(hostname: str) -> bool:
    host = hostname.lower().strip("[]")
    if host == "0":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_unspecified:
        return True
    return isinstance(ip, ipaddress.IPv6Address) and (
        ip.ipv4_mapped is not None and ip.ipv4_mapped.is_unspecified
    )


def validate_router_docker_url(raw_url: str) -> str:
    """Validate ROUTER_DOCKER_URL origin and strip any trailing slash."""
    cleaned = raw_url.strip()
    if not cleaned or cleaned == _PLACEHOLDER_URL:
        raise ValueError("ROUTER_DOCKER_URL is missing or still placeholder '<url_here>'")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("ROUTER_DOCKER_URL must not contain whitespace or control characters")
    if "?" in cleaned or "#" in cleaned:
        raise ValueError("ROUTER_DOCKER_URL must not contain query parameters or fragments")

    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("ROUTER_DOCKER_URL must be a valid http(s) origin URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("ROUTER_DOCKER_URL must not contain embedded credentials")
    if parsed.path not in {"", "/"}:
        raise ValueError("ROUTER_DOCKER_URL must be an origin URL with no path (omit /v1)")
    if _is_unspecified_host(parsed.hostname):
        raise ValueError("ROUTER_DOCKER_URL must not use an unspecified wildcard host")
    return cleaned.rstrip("/")


def available_profiles(apps_dir: Path = APPS_DIR) -> list[str]:
    """Return known app profile names that have a compose.yml file on disk."""
    return [
        profile
        for profile in APP_PROFILES.values()
        if (apps_dir / profile / "compose.yml").is_file()
    ]


def resolve_profiles(
    settings: SettingsConfig,
    *,
    apps_dir: Path = APPS_DIR,
    requested: list[str] | None = None,
    include_all: bool = False,
) -> list[str]:
    """Resolve Compose profiles from CLI flags, --all, or enabled settings.apps entries."""
    present = set(available_profiles(apps_dir))
    known = set(APP_PROFILES.values())
    if requested:
        resolved: list[str] = []
        for name in requested:
            if name not in known:
                raise ValueError(
                    f"Unknown app profile {name!r} (known: {', '.join(APP_PROFILES.values())})"
                )
            if name not in present:
                raise ValueError(f"App profile {name!r} has no compose.yml under {apps_dir}")
            if name not in resolved:
                resolved.append(name)
        return resolved

    if include_all:
        return [profile for profile in APP_PROFILES.values() if profile in present]

    return [
        profile
        for key, profile in APP_PROFILES.items()
        if settings.apps.get(key, False) and profile in present
    ]


def build_compose_command(
    compose_file: Path,
    env_file: Path | None,
    profiles: list[str],
    action: list[str],
) -> list[str]:
    """Build a docker compose invocation for the given profiles and action."""
    cmd = ["docker", "compose", "-f", str(compose_file)]
    if env_file is not None and env_file.is_file():
        cmd.extend(["--env-file", str(env_file)])
    for profile in profiles:
        cmd.extend(["--profile", profile])
    cmd.extend(action)
    return cmd


def check_compose_loopback_bindings(compose_yaml: str) -> list[str]:
    """Return violations for non-loopback published ports or host networking."""
    try:
        data: Any = yaml.safe_load(compose_yaml)
    except yaml.YAMLError as exc:
        return [f"Invalid rendered Compose YAML: {exc}"]

    if data is None:
        return []
    if not isinstance(data, dict):
        return ["Expected Compose YAML mapping at root"]

    violations: list[str] = []
    networks = data.get("networks") or {}
    if isinstance(networks, dict):
        for net_name, net_cfg in networks.items():
            if not isinstance(net_cfg, dict):
                continue
            resolved_name = str(net_cfg.get("name") or "").strip().lower()
            driver = str(net_cfg.get("driver") or "").strip().lower()
            if resolved_name == "host" or driver == "host":
                violations.append(f"network {net_name}: host network is disallowed by default")

    services = data.get("services") or {}
    if not isinstance(services, dict):
        return ["Expected 'services' mapping in rendered Compose YAML"]

    for svc_name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        if str(svc.get("network_mode") or "").strip().lower() == "host":
            violations.append(f"{svc_name}: network_mode 'host' is disallowed by default")
        for port in svc.get("ports") or []:
            if isinstance(port, dict):
                if str(port.get("host_ip") or "") != "127.0.0.1":
                    violations.append(f"{svc_name}: port {port!r} must bind host_ip to 127.0.0.1")
            elif isinstance(port, str):
                if not port.startswith("127.0.0.1:"):
                    violations.append(f"{svc_name}: port {port!r} must bind strictly to 127.0.0.1")
            else:
                violations.append(f"{svc_name}: unsupported port specification {port!r}")
    return violations


def _default_settings_path(explicit: Path | None, *, allow_example: bool) -> Path:
    if explicit is not None:
        return explicit
    local = REPO_ROOT / "settings.yaml"
    if local.is_file() or not allow_example:
        return local
    return REPO_ROOT / "settings.example.yaml"


def _load_env_mapping(env_file: Path | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env_file is not None and env_file.is_file():
        for key, value in dotenv_values(env_file).items():
            if value is not None:
                merged[key] = value
    merged.update(os.environ)
    return merged


def _run_compose_config(
    compose_file: Path,
    env_file: Path | None,
    profiles: list[str],
    *,
    env: dict[str, str] | None = None,
) -> str:
    cmd = build_compose_command(compose_file, env_file, profiles, ["config"])
    res = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)
    if res.returncode != 0:
        sanitized = _SECRET_ASSIGN_RE.sub(r"\1=<redacted>", res.stderr.strip())
        if sanitized:
            raise RuntimeError(f"docker compose config failed (exit {res.returncode}): {sanitized}")
        raise RuntimeError(f"docker compose config failed (exit {res.returncode})")
    return res.stdout


def _probe_health(profiles: list[str], client: httpx.Client | None = None) -> list[str]:
    owns_client = client is None
    http = client if client is not None else httpx.Client(timeout=5.0)
    results: list[str] = []
    try:
        for profile in profiles:
            url = APP_HEALTH_URLS.get(profile)
            if not url:
                continue
            if not url.startswith("http://127.0.0.1:"):
                raise RuntimeError(f"Refusing non-loopback health check URL: {url!r}")
            resp = http.get(url)
            if not 200 <= resp.status_code < 400:
                raise RuntimeError(f"{profile} health check {url} returned HTTP {resp.status_code}")
            results.append(f"PASS: {profile} {url} -> {resp.status_code}")
    finally:
        if owns_client:
            http.close()
    return results


def _cmd_install(args: argparse.Namespace) -> int:
    settings_path = _default_settings_path(args.settings, allow_example=args.dry_run)
    settings_cfg = load_settings(settings_path)
    profiles = resolve_profiles(
        settings_cfg,
        apps_dir=APPS_DIR,
        requested=args.profile,
    )
    if not profiles:
        print("[apps] No enabled app profiles available.")
        return 0

    env_file: Path | None = args.env_file
    action = ["down"] if args.down else ["up", "-d"]
    cmd = build_compose_command(COMPOSE_FILE, env_file, profiles, action)

    if args.dry_run:
        print(f"[apps] Dry run profiles: {', '.join(profiles)}")
        print(f"[apps] Command: {' '.join(cmd)}")
        if shutil.which("docker"):
            rendered = _run_compose_config(COMPOSE_FILE, env_file, profiles)
            violations = check_compose_loopback_bindings(rendered)
            if violations:
                raise RuntimeError("Loopback policy violation: " + "; ".join(violations))
            print("[apps] PASS: docker compose config & loopback binding check")
        return 0

    run_env: dict[str, str] | None = None
    if not args.down:
        env_map = _load_env_mapping(env_file)
        api_key = env_map.get("ROUTER_API_KEY", "").strip()
        if not api_key or api_key == _PLACEHOLDER_TOKEN:
            raise RuntimeError("Missing required secret environment variable: ROUTER_API_KEY")
        cleaned_url = validate_router_docker_url(env_map.get("ROUTER_DOCKER_URL", ""))
        run_env = {**os.environ, "ROUTER_DOCKER_URL": cleaned_url}

    if not shutil.which("docker"):
        raise RuntimeError("Required command not found: docker")

    if not args.down:
        rendered = _run_compose_config(COMPOSE_FILE, env_file, profiles, env=run_env)
        violations = check_compose_loopback_bindings(rendered)
        if violations:
            raise RuntimeError("Loopback policy violation: " + "; ".join(violations))

    res = subprocess.run(cmd, env=run_env, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"docker compose exited with status {res.returncode}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    settings_path = _default_settings_path(args.settings, allow_example=True)
    settings_cfg = load_settings(settings_path)
    profiles = resolve_profiles(
        settings_cfg,
        apps_dir=APPS_DIR,
        requested=args.profile,
        include_all=args.all,
    )
    if not shutil.which("docker"):
        raise RuntimeError("Required command not found: docker")

    env_file: Path | None = args.env_file
    if not profiles:
        rendered = _run_compose_config(COMPOSE_FILE, env_file, [])
        violations = check_compose_loopback_bindings(rendered)
        if violations:
            raise RuntimeError("Loopback policy violation: " + "; ".join(violations))
        print("[apps-check] PASS: root apps/docker-compose.yml (no app profiles present)")
        return 0

    for profile in profiles:
        rendered = _run_compose_config(COMPOSE_FILE, env_file, [profile])
        violations = check_compose_loopback_bindings(rendered)
        if violations:
            raise RuntimeError(f"{profile}: " + "; ".join(violations))
        print(f"[apps-check] PASS: profile {profile} (config & loopback bindings)")

    if len(profiles) > 1:
        combined = _run_compose_config(COMPOSE_FILE, env_file, profiles)
        violations = check_compose_loopback_bindings(combined)
        if violations:
            raise RuntimeError("combined: " + "; ".join(violations))
        print(f"[apps-check] PASS: combined profiles ({', '.join(profiles)})")

    if args.live:
        for line in _probe_health(profiles):
            print(f"[apps-check] {line}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for installing and checking profiled Docker Compose apps."""
    parser = argparse.ArgumentParser(description="Manage profiled Docker Compose app stacks.")
    sub = parser.add_subparsers(dest="command", required=True)

    install_p = sub.add_parser("install", help="Start or stop enabled Docker app profiles.")
    install_p.add_argument("--settings", type=Path, default=None)
    install_p.add_argument("--env-file", type=Path, default=REPO_ROOT / ".env")
    install_p.add_argument("--profile", action="append", default=None)
    install_p.add_argument("--dry-run", action="store_true")
    install_p.add_argument("--down", action="store_true")

    check_p = sub.add_parser("check", help="Validate Docker Compose configs and loopback bindings.")
    check_p.add_argument("--settings", type=Path, default=None)
    check_p.add_argument("--env-file", type=Path, default=REPO_ROOT / ".env")
    check_p.add_argument("--profile", action="append", default=None)
    check_p.add_argument("--all", action="store_true")
    check_p.add_argument("--live", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "install":
            return _cmd_install(args)
        return _cmd_check(args)
    except (FileNotFoundError, RuntimeError, ValueError, httpx.HTTPError) as exc:
        print(f"[apps] ERROR: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
