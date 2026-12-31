"""Unified healthcheck runner covering config, host, router, apps, Remotion, and ComfyUI."""

from __future__ import annotations

import argparse
import json
import os
import shutil
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import httpx
from dotenv import dotenv_values

from orchestrator import apps, checks_providers, comfyui
from orchestrator.config import is_placeholder_secret, load_settings, parse_loopback_listen

REPO_ROOT = Path(__file__).resolve().parents[2]
Status = Literal["PASS", "SKIP", "FAIL"]


@dataclass(frozen=True)
class CheckResult:
    """Single healthcheck outcome."""

    name: str
    status: Status
    detail: str


def _validate_loopback_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port is None:
        raise ValueError(f"URL must be strictly http://127.0.0.1:<port>, got {url!r}")
    parse_loopback_listen(f"{parsed.hostname}:{parsed.port}")
    return f"http://{parsed.hostname}:{parsed.port}"


def _read_router_api_key(env_file: Path) -> str:
    env_map: dict[str, str] = {}
    if env_file.is_file():
        for key, value in dotenv_values(env_file).items():
            if value is not None:
                env_map[key] = value
    env_map.update(os.environ)
    return env_map.get("ROUTER_API_KEY", "").strip()


def _record(results: list[CheckResult], name: str, fn: Callable[[], str]) -> None:
    try:
        detail = fn()
        results.append(CheckResult(name=name, status="PASS", detail=detail))
    except Exception as exc:
        results.append(CheckResult(name=name, status="FAIL", detail=str(exc)))


def _check_remotion_live(
    remotion_url: str,
    env_file: Path,
    *,
    client: httpx.Client | None = None,
) -> str:
    base_url = _validate_loopback_url(remotion_url)
    api_key = _read_router_api_key(env_file)
    if is_placeholder_secret(api_key):
        raise RuntimeError(
            "Missing or placeholder required secret environment variable: ROUTER_API_KEY"
        )
    owns_client = client is None
    http = client if client is not None else httpx.Client(timeout=10.0)
    try:
        hz = http.get(f"{base_url}/healthz")
        if hz.status_code != 200:
            raise RuntimeError(f"GET {base_url}/healthz returned {hz.status_code}, expected 200")
        unauth = http.get(f"{base_url}/renders")
        if unauth.status_code != 401:
            raise RuntimeError(
                f"Unauthenticated GET {base_url}/renders returned "
                f"{unauth.status_code}, expected 401"
            )
        authed = http.get(
            f"{base_url}/renders",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        if authed.status_code != 200:
            raise RuntimeError(
                f"Authenticated GET {base_url}/renders returned {authed.status_code}, expected 200"
            )
    finally:
        if owns_client:
            http.close()
    return f"GET /healthz->200, /renders unauth->401, auth->200 ({base_url})"


def run_healthcheck(
    settings_path: Path,
    env_file: Path,
    *,
    live: bool = False,
    live_local: bool = False,
    live_apps: bool = False,
    live_comfyui: bool = False,
    router_url: str = "http://127.0.0.1:4000",
    remotion_url: str = "http://127.0.0.1:3001",
    http_client: httpx.Client | None = None,
) -> list[CheckResult]:
    """Run unified checks across config, host, router, apps, Remotion, and ComfyUI."""
    results: list[CheckResult] = []
    try:
        settings_cfg = load_settings(settings_path)
        parse_loopback_listen(settings_cfg.router.listen)
        parse_loopback_listen(settings_cfg.modules.remotion.listen)
        results.append(
            CheckResult(
                name="config",
                status="PASS",
                detail=(
                    f"{len(settings_cfg.endpoints)} endpoints, "
                    f"{len(settings_cfg.profiles)} profiles, "
                    f"router={settings_cfg.router.listen}"
                ),
            )
        )
    except Exception as exc:
        results.append(CheckResult(name="config", status="FAIL", detail=str(exc)))
        return results

    def check_host() -> str:
        if shutil.which("uv") is None:
            raise RuntimeError("Required command not found: uv")
        tools = [name for name in ("docker", "node", "npm") if shutil.which(name) is not None]
        optional = ", ".join(tools) if tools else "none"
        return f"uv available; optional runtimes: {optional}"

    _record(results, "host", check_host)

    if live:

        def check_router_live() -> str:
            lines = checks_providers.check_router(
                router_url,
                env_file,
                settings_path,
                live_local=live_local,
                client=http_client,
            )
            return "; ".join(lines)

        _record(results, "router", check_router_live)
    else:
        results.append(
            CheckResult(
                name="router",
                status="PASS",
                detail=f"loopback listen configured ({settings_cfg.router.listen})",
            )
        )

    if shutil.which("docker") is None:
        results.append(CheckResult(name="apps", status="SKIP", detail="docker CLI not installed"))
    else:

        def check_apps() -> str:
            profiles = apps.resolve_profiles(settings_cfg, apps_dir=apps.APPS_DIR)
            if not profiles:
                apps._validate_compose(apps.COMPOSE_FILE, env_file, [])
                return "root compose valid (no enabled app profiles)"
            apps._validate_compose(apps.COMPOSE_FILE, env_file, profiles, label="apps")
            summary = f"{len(profiles)} enabled profiles valid ({', '.join(profiles)})"
            if live_apps:
                probes = apps._probe_health(profiles, client=http_client)
                return f"{summary}; {'; '.join(probes)}"
            return summary

        _record(results, "apps", check_apps)

    if not settings_cfg.modules.remotion.enabled:
        results.append(CheckResult(name="remotion", status="SKIP", detail="disabled in settings"))
    else:

        def check_remotion() -> str:
            pkg = REPO_ROOT / "modules" / "remotion" / "package.json"
            if not pkg.is_file():
                raise RuntimeError(f"Missing Remotion workspace file: {pkg}")
            listen = settings_cfg.modules.remotion.listen
            if live:
                return _check_remotion_live(remotion_url, env_file, client=http_client)
            return f"workspace present, loopback listen configured ({listen})"

        _record(results, "remotion", check_remotion)

    if not settings_cfg.modules.comfyui.enabled:
        results.append(CheckResult(name="comfyui", status="SKIP", detail="disabled in settings"))
    else:

        def check_comfyui() -> str:
            lines = comfyui.check_static()
            if live_comfyui:
                lines.extend(
                    comfyui.check_live(router_url, env_file, settings_path, client=http_client)
                )
            return "; ".join(lines)

        _record(results, "comfyui", check_comfyui)

    return results


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for unified static and live healthchecks."""
    parser = argparse.ArgumentParser(description="Run unified home-agent-orchestrator checks.")
    parser.add_argument("--settings", type=Path, default=None)
    parser.add_argument("--env-file", type=Path, default=REPO_ROOT / ".env")
    parser.add_argument("--router-url", default="http://127.0.0.1:4000")
    parser.add_argument("--remotion-url", default="http://127.0.0.1:3001")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--live-local", action="store_true")
    parser.add_argument("--live-apps", action="store_true")
    parser.add_argument("--live-comfyui", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    if args.settings is None:
        local = REPO_ROOT / "settings.yaml"
        settings_path = local if local.is_file() else REPO_ROOT / "settings.example.yaml"
    else:
        settings_path = args.settings

    results = run_healthcheck(
        settings_path,
        args.env_file,
        live=args.live,
        live_local=args.live_local,
        live_apps=args.live_apps,
        live_comfyui=args.live_comfyui,
        router_url=args.router_url,
        remotion_url=args.remotion_url,
    )
    ok = all(item.status != "FAIL" for item in results)
    if args.as_json:
        print(json.dumps({"ok": ok, "checks": [asdict(item) for item in results]}, indent=2))
    else:
        for item in results:
            print(f"[healthcheck] {item.status} {item.name}: {item.detail}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
