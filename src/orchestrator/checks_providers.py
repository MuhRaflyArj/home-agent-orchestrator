"""Loopback-only smoke checks for the Model Router and optional primary endpoint."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

from orchestrator.config import is_placeholder_secret, load_settings, parse_loopback_listen

REPO_ROOT = Path(__file__).resolve().parents[2]


def _validate_loopback_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port is None:
        raise ValueError(f"Router URL must be strictly http://127.0.0.1:<port>, got {url!r}")
    parse_loopback_listen(f"{parsed.hostname}:{parsed.port}")
    return url.rstrip("/")


def check_router(
    router_url: str,
    env_file: Path,
    settings_path: Path,
    *,
    live_local: bool = False,
    client: httpx.Client | None = None,
) -> list[str]:
    """Run read-only loopback checks without ever calling paid cloud APIs."""
    base_url = _validate_loopback_url(router_url)
    settings_cfg = load_settings(settings_path)
    if env_file.is_file():
        load_dotenv(env_file, override=False)
    router_key = os.environ.get("ROUTER_API_KEY", "").strip()
    if is_placeholder_secret(router_key):
        raise RuntimeError(
            "Missing or placeholder required secret environment variable: ROUTER_API_KEY"
        )

    owns_client = client is None
    http = client if client is not None else httpx.Client(timeout=10.0)
    results: list[str] = []
    try:
        hz = http.get(f"{base_url}/healthz")
        if hz.status_code != 200:
            raise RuntimeError(f"GET /healthz returned {hz.status_code}, expected 200")
        results.append("PASS: GET /healthz -> 200")

        unauth = http.get(f"{base_url}/v1/models")
        if unauth.status_code != 401:
            raise RuntimeError(
                f"Unauthenticated GET /v1/models returned {unauth.status_code}, expected 401"
            )
        results.append("PASS: GET /v1/models (no auth) -> 401")

        authed = http.get(
            f"{base_url}/v1/models",
            headers={"Authorization": f"Bearer {router_key}"},
        )
        if authed.status_code != 200:
            raise RuntimeError(
                f"Authenticated GET /v1/models returned {authed.status_code}, expected 200"
            )
        data = authed.json().get("data", [])
        if not data:
            raise RuntimeError("Authenticated GET /v1/models returned an empty list")
        results.append(f"PASS: GET /v1/models (auth) -> 200 ({len(data)} profiles)")

        if live_local and "primary" in settings_cfg.endpoints:
            primary_cfg = settings_cfg.endpoints["primary"]
            primary_url = _validate_loopback_url(primary_cfg.base_url.removesuffix("/v1"))
            primary_key = (
                os.environ.get(primary_cfg.api_key_env, "").strip()
                if primary_cfg.api_key_env
                else ""
            )
            headers = (
                {"Authorization": f"Bearer {primary_key}"}
                if not is_placeholder_secret(primary_key)
                else {}
            )
            primary_resp = http.get(f"{primary_url}/v1/models", headers=headers)
            if primary_resp.status_code != 200:
                raise RuntimeError(
                    f"primary GET /v1/models returned {primary_resp.status_code}, expected 200"
                )
            results.append("PASS: primary GET /v1/models -> 200")
    finally:
        if owns_client:
            http.close()
    return results


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for smoke-checking the loopback Model Router."""
    parser = argparse.ArgumentParser(description="Smoke-check the loopback Model Router.")
    parser.add_argument("--router-url", default="http://127.0.0.1:4000")
    parser.add_argument("--env-file", type=Path, default=REPO_ROOT / ".env")
    parser.add_argument("--settings", type=Path, default=None)
    parser.add_argument(
        "--live-local",
        action="store_true",
        help="Also probe the primary endpoint /v1/models directly (never calls paid cloud APIs).",
    )
    args = parser.parse_args(argv)

    if args.settings is None:
        default_settings = REPO_ROOT / "settings.yaml"
        settings_path = (
            default_settings if default_settings.is_file() else REPO_ROOT / "settings.example.yaml"
        )
    else:
        settings_path = args.settings

    try:
        lines = check_router(
            args.router_url,
            args.env_file,
            settings_path,
            live_local=args.live_local,
        )
    except Exception as exc:
        print(f"[providers-check] ERROR: {exc}")
        return 1

    for line in lines:
        print(f"[providers-check] {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
