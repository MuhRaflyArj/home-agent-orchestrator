"""Generate idempotent client configs for Hermes Agent, OpenCode, and Obsidian."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from orchestrator.config import ProfileConfig, SettingsConfig, parse_loopback_listen

REPO_ROOT = Path(__file__).resolve().parents[2]
SUPPORTED_CLIENTS: tuple[str, ...] = ("hermes", "opencode", "obsidian")
_NON_CHAT_PROFILES = frozenset({"embeddings", "rerank", "tts", "stt", "image", "decision-gate"})
_MANAGED_MCP_KEYS = ("home-agent-orchestrator", "firecrawl", "penpot")
_DEFAULT_FIRECRAWL_URL = "http://127.0.0.1:3002"
_DEFAULT_PENPOT_MCP_URL = "http://127.0.0.1:4401/mcp"
_DEFAULT_OBSIDIAN_REST_URL = "http://127.0.0.1:27123"
_PLACEHOLDER_TOKEN = "<token_here>"
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=")

SyncStatus = Literal["written", "unchanged", "dry-run"]


@dataclass(frozen=True, slots=True)
class SyncFileResult:
    """Outcome for one rendered client configuration file."""

    client: str
    path: Path
    status: SyncStatus
    preview: str


def _router_urls(settings: SettingsConfig) -> tuple[str, str]:
    host, port = parse_loopback_listen(settings.router.listen)
    base = f"http://{host}:{port}"
    return base, f"{base}/v1"


def _chat_profiles(settings: SettingsConfig) -> dict[str, ProfileConfig]:
    model_profiles = {
        name: profile for name, profile in settings.profiles.items() if profile.model is not None
    }
    chat_profiles = {
        name: profile for name, profile in model_profiles.items() if name not in _NON_CHAT_PROFILES
    }
    selected = chat_profiles or model_profiles
    if not selected:
        raise ValueError("No model-backed profiles found in settings.yaml")
    return selected


def _pick_profile(profiles: dict[str, ProfileConfig], preferred: tuple[str, ...]) -> str:
    for name in preferred:
        if name in profiles:
            return name
    return next(iter(profiles))


def _hao_mcp_args(repo_root: Path) -> list[str]:
    return ["--directory", str(repo_root), "run", "--locked", "hao", "mcp", "--transport", "stdio"]


def _load_existing_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Expected YAML mapping at root of {path}")
    return data


def _load_existing_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object at root of {path}")
    return data


def _merge_env_lines(existing_text: str, updates: dict[str, str]) -> str:
    for key, value in updates.items():
        if "\n" in value or "\r" in value:
            raise ValueError(f"Environment value for {key!r} must not contain newlines")

    lines = existing_text.splitlines()
    seen: set[str] = set()
    merged: list[str] = []
    for line in lines:
        match = _ENV_LINE_RE.match(line)
        if match and match.group(1) in updates:
            key = match.group(1)
            if key not in seen:
                merged.append(f"{key}={updates[key]}")
                seen.add(key)
            continue
        merged.append(line)

    for key, value in updates.items():
        if key not in seen:
            merged.append(f"{key}={value}")

    return "\n".join(merged) + "\n"


def _write_if_changed(
    path: Path,
    content: str,
    *,
    mode: int | None = None,
    dry_run: bool = False,
) -> SyncStatus:
    if dry_run:
        return "dry-run"
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        if mode is not None:
            os.chmod(path, mode)
        return "unchanged"

    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is not None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(path, mode)
    else:
        path.write_text(content, encoding="utf-8")
    return "written"


def build_hermes_config(
    settings: SettingsConfig,
    *,
    repo_root: Path = REPO_ROOT,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a merged Hermes Agent config.yaml dictionary pointing at the loopback router."""
    data = dict(existing) if existing is not None else {}
    chat_profiles = _chat_profiles(settings)
    default_model = _pick_profile(chat_profiles, ("chat-default", "code-worker"))
    _, openai_url = _router_urls(settings)

    data["model"] = {
        "default": default_model,
        "provider": "custom",
        "base_url": openai_url,
        "key_env": "OPENAI_API_KEY",
    }

    raw_mcp = data.get("mcp_servers")
    if raw_mcp is not None and not isinstance(raw_mcp, dict):
        raise ValueError("Hermes config key 'mcp_servers' must be a mapping")
    mcp_servers: dict[str, Any] = dict(raw_mcp) if raw_mcp is not None else {}
    for key in _MANAGED_MCP_KEYS:
        mcp_servers.pop(key, None)

    mcp_servers["home-agent-orchestrator"] = {
        "command": "uv",
        "args": _hao_mcp_args(repo_root),
    }
    if settings.apps.get("firecrawl"):
        mcp_servers["firecrawl"] = {
            "command": "npx",
            "args": ["-y", "firecrawl-mcp"],
            "env": {"FIRECRAWL_API_URL": _DEFAULT_FIRECRAWL_URL},
        }
    if settings.apps.get("penpot"):
        mcp_servers["penpot"] = {"url": _DEFAULT_PENPOT_MCP_URL}

    data["mcp_servers"] = mcp_servers
    return data


def build_hermes_env(
    settings: SettingsConfig,
    *,
    router_api_key: str,
    existing_text: str = "",
) -> str:
    """Build a merged Hermes Agent .env string referencing the loopback router."""
    router_url, openai_url = _router_urls(settings)
    return _merge_env_lines(
        existing_text,
        {
            "ROUTER_URL": router_url,
            "OPENAI_BASE_URL": openai_url,
            "OPENAI_API_KEY": router_api_key,
        },
    )


def build_opencode_config(
    settings: SettingsConfig,
    *,
    repo_root: Path = REPO_ROOT,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a merged OpenCode opencode.json dictionary pointing at the loopback router."""
    data = dict(existing) if existing is not None else {}
    chat_profiles = _chat_profiles(settings)
    _, openai_url = _router_urls(settings)
    primary_model = _pick_profile(chat_profiles, ("code-worker", "chat-default"))

    data["$schema"] = "https://opencode.ai/config.json"
    data["model"] = f"hao/{primary_model}"
    if "chat-default" in chat_profiles and primary_model != "chat-default":
        data["small_model"] = "hao/chat-default"
    elif isinstance(data.get("small_model"), str) and data["small_model"].startswith("hao/"):
        data.pop("small_model", None)

    raw_provider = data.get("provider")
    if raw_provider is not None and not isinstance(raw_provider, dict):
        raise ValueError("OpenCode config key 'provider' must be an object")
    providers: dict[str, Any] = dict(raw_provider) if raw_provider is not None else {}
    providers["hao"] = {
        "npm": "@ai-sdk/openai-compatible",
        "name": "Home Agent Orchestrator",
        "options": {
            "baseURL": openai_url,
            "apiKey": "{env:ROUTER_API_KEY}",
        },
        "models": {
            name: {"name": f"{name} ({profile.endpoint}/{profile.model})"}
            for name, profile in chat_profiles.items()
        },
    }
    data["provider"] = providers

    raw_mcp = data.get("mcp")
    if raw_mcp is not None and not isinstance(raw_mcp, dict):
        raise ValueError("OpenCode config key 'mcp' must be an object")
    mcp: dict[str, Any] = dict(raw_mcp) if raw_mcp is not None else {}
    for key in _MANAGED_MCP_KEYS:
        mcp.pop(key, None)

    mcp["home-agent-orchestrator"] = {
        "type": "local",
        "command": ["uv", *_hao_mcp_args(repo_root)],
    }
    if settings.apps.get("firecrawl"):
        mcp["firecrawl"] = {
            "type": "local",
            "command": ["npx", "-y", "firecrawl-mcp"],
            "environment": {"FIRECRAWL_API_URL": _DEFAULT_FIRECRAWL_URL},
        }
    if settings.apps.get("penpot"):
        mcp["penpot"] = {
            "type": "remote",
            "url": _DEFAULT_PENPOT_MCP_URL,
        }
    data["mcp"] = mcp
    return data


def build_obsidian_config(settings: SettingsConfig) -> dict[str, Any]:
    """Build a secret-free Obsidian plugin and CORS reference dictionary."""
    _, openai_url = _router_urls(settings)
    chat_model = _pick_profile(_chat_profiles(settings), ("chat-default", "code-worker"))
    embeddings_model = "embeddings" if "embeddings" in settings.profiles else None
    rerank_model = "rerank" if "rerank" in settings.profiles else None

    copilot: dict[str, Any] = {
        "provider": "3rd party (openai-format)",
        "base_url": openai_url,
        "chat_model": chat_model,
        "enable_cors": True,
    }
    if embeddings_model is not None:
        copilot["embedding_model"] = embeddings_model

    smart_connections: dict[str, Any] = {
        "base_url": openai_url,
        "chat_model": chat_model,
    }
    if embeddings_model is not None:
        smart_connections["embedding_model"] = embeddings_model
    if rerank_model is not None:
        smart_connections["rerank_url"] = f"{openai_url}/rerank"
        smart_connections["rerank_model"] = rerank_model

    return {
        "router": {
            "base_url": openai_url,
            "api_key_env": "ROUTER_API_KEY",
        },
        "copilot": copilot,
        "smart_connections": smart_connections,
        "local_rest_api": {
            "base_url": _DEFAULT_OBSIDIAN_REST_URL,
            "api_key_env": "OBSIDIAN_API_KEY",
        },
        "cors_allowed_origins": ["app://obsidian.md", "capacitor://localhost"],
        "firecrawl": {
            "enabled": bool(settings.apps.get("firecrawl", False)),
            "scrape_url": f"{_DEFAULT_FIRECRAWL_URL}/v1/scrape",
        },
    }


def _hermes_dry_run_preview(data: dict[str, Any]) -> str:
    """Render only HAO-managed Hermes sections, omitting existing user settings."""
    preview: dict[str, Any] = {}
    if "model" in data:
        preview["model"] = data["model"]
    mcp_servers = data.get("mcp_servers")
    if isinstance(mcp_servers, dict):
        managed = {key: mcp_servers[key] for key in _MANAGED_MCP_KEYS if key in mcp_servers}
        if managed:
            preview["mcp_servers"] = managed
    return yaml.safe_dump(preview, sort_keys=False, default_flow_style=False)


def _opencode_dry_run_preview(data: dict[str, Any]) -> str:
    """Render only HAO-managed OpenCode sections, omitting existing user settings."""
    preview: dict[str, Any] = {}
    for key in ("$schema", "model"):
        if key in data:
            preview[key] = data[key]
    if data.get("small_model") == "hao/chat-default":
        preview["small_model"] = data["small_model"]
    providers = data.get("provider")
    if isinstance(providers, dict) and "hao" in providers:
        preview["provider"] = {"hao": providers["hao"]}
    mcp = data.get("mcp")
    if isinstance(mcp, dict):
        managed = {key: mcp[key] for key in _MANAGED_MCP_KEYS if key in mcp}
        if managed:
            preview["mcp"] = managed
    return json.dumps(preview, indent=2) + "\n"


def sync_client_configs(
    settings: SettingsConfig,
    *,
    router_api_key: str | None = None,
    repo_root: Path = REPO_ROOT,
    hermes_dir: Path | None = None,
    opencode_path: Path | None = None,
    obsidian_path: Path | None = None,
    only: set[str] | None = None,
    dry_run: bool = False,
) -> list[SyncFileResult]:
    """Render and idempotently write configs for enabled host clients.

    Dry-run previews show only HAO-managed changes, with secrets omitted,
    so existing user settings and credentials are never printed.
    """
    if only is not None:
        unknown = sorted(only - set(SUPPORTED_CLIENTS))
        if unknown:
            raise ValueError(
                f"Unknown client(s): {', '.join(unknown)} "
                f"(supported: {', '.join(SUPPORTED_CLIENTS)})"
            )

    resolved_hermes_dir = hermes_dir or (Path.home() / ".hermes")
    resolved_opencode_path = opencode_path or (
        Path.home() / ".config" / "opencode" / "opencode.json"
    )
    resolved_obsidian_path = obsidian_path or (
        Path.home() / ".config" / "home-agent-orchestrator" / "obsidian.json"
    )

    results: list[SyncFileResult] = []
    for client in SUPPORTED_CLIENTS:
        if only is not None and client not in only:
            continue
        if not settings.clients.get(client, False):
            continue

        if client == "hermes":
            config_path = resolved_hermes_dir / "config.yaml"
            hermes_config = build_hermes_config(
                settings,
                repo_root=repo_root,
                existing=_load_existing_yaml(config_path),
            )
            rendered_yaml = yaml.safe_dump(
                hermes_config,
                sort_keys=False,
                default_flow_style=False,
            )
            results.append(
                SyncFileResult(
                    client="hermes",
                    path=config_path,
                    status=_write_if_changed(config_path, rendered_yaml, dry_run=dry_run),
                    preview=(_hermes_dry_run_preview(hermes_config) if dry_run else rendered_yaml),
                )
            )

            env_path = resolved_hermes_dir / ".env"
            redacted_env = build_hermes_env(settings, router_api_key="<ROUTER_API_KEY>")
            if dry_run:
                env_status: SyncStatus = "dry-run"
            else:
                key = (router_api_key or "").strip()
                if not key or key == _PLACEHOLDER_TOKEN:
                    raise RuntimeError(
                        "Missing required secret environment variable: ROUTER_API_KEY"
                    )
                existing_env = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
                rendered_env = build_hermes_env(
                    settings,
                    router_api_key=key,
                    existing_text=existing_env,
                )
                env_status = _write_if_changed(env_path, rendered_env, mode=0o600)
            results.append(
                SyncFileResult(
                    client="hermes",
                    path=env_path,
                    status=env_status,
                    preview=redacted_env,
                )
            )

        elif client == "opencode":
            opencode_config = build_opencode_config(
                settings,
                repo_root=repo_root,
                existing=_load_existing_json(resolved_opencode_path),
            )
            rendered_json = json.dumps(opencode_config, indent=2) + "\n"
            results.append(
                SyncFileResult(
                    client="opencode",
                    path=resolved_opencode_path,
                    status=_write_if_changed(
                        resolved_opencode_path,
                        rendered_json,
                        dry_run=dry_run,
                    ),
                    preview=(
                        _opencode_dry_run_preview(opencode_config) if dry_run else rendered_json
                    ),
                )
            )

        elif client == "obsidian":
            rendered_obsidian = json.dumps(build_obsidian_config(settings), indent=2) + "\n"
            results.append(
                SyncFileResult(
                    client="obsidian",
                    path=resolved_obsidian_path,
                    status=_write_if_changed(
                        resolved_obsidian_path,
                        rendered_obsidian,
                        dry_run=dry_run,
                    ),
                    preview=rendered_obsidian,
                )
            )

    return results
