"""Tests for declarative client config generation and idempotent sync."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
import yaml

from conftest import make_test_settings
from orchestrator.clients import (
    build_hermes_config,
    build_hermes_env,
    build_obsidian_config,
    build_opencode_config,
    sync_client_configs,
)
from orchestrator.config import SettingsConfig


def _make_settings(
    *,
    apps: dict[str, bool] | None = None,
    clients: dict[str, bool] | None = None,
    include_code_worker: bool = True,
) -> SettingsConfig:
    data = make_test_settings().model_dump()
    if include_code_worker:
        data["profiles"]["code-worker"] = {"endpoint": "primary", "model": "qwen4-35b"}
    data["apps"] = apps if apps is not None else {"firecrawl": True, "penpot": True}
    data["clients"] = (
        clients if clients is not None else {"hermes": True, "opencode": True, "obsidian": True}
    )
    return SettingsConfig.model_validate(data)


class TestClientConfigBuilders:
    def test_hermes_config(self) -> None:
        """Builds Hermes YAML config with router endpoint and enabled MCP servers."""
        settings = _make_settings(apps={"firecrawl": True, "penpot": True})
        cfg = build_hermes_config(settings, repo_root=Path("/opt/hao"))

        assert cfg["model"] == {
            "default": "chat-default",
            "provider": "custom",
            "base_url": "http://127.0.0.1:4000/v1",
            "key_env": "OPENAI_API_KEY",
        }
        assert cfg["mcp_servers"]["home-agent-orchestrator"]["command"] == "uv"
        assert cfg["mcp_servers"]["home-agent-orchestrator"]["args"] == [
            "--directory",
            "/opt/hao",
            "run",
            "--locked",
            "hao",
            "mcp",
            "--transport",
            "stdio",
        ]
        assert cfg["mcp_servers"]["firecrawl"]["env"] == {
            "FIRECRAWL_API_URL": "http://127.0.0.1:3002"
        }
        assert cfg["mcp_servers"]["penpot"] == {"url": "http://127.0.0.1:4401/mcp"}

    def test_hermes_merge_prunes(self) -> None:
        """Preserves user keys and prunes disabled managed MCP entries for Hermes."""
        settings = _make_settings(apps={"firecrawl": False, "penpot": False})
        existing = {
            "theme": "dark",
            "mcp_servers": {
                "custom": {"command": "my-mcp"},
                "firecrawl": {"command": "old"},
                "penpot": {"url": "http://old"},
            },
        }
        cfg = build_hermes_config(settings, repo_root=Path("/opt/hao"), existing=existing)

        assert cfg["theme"] == "dark"
        assert "custom" in cfg["mcp_servers"]
        assert "home-agent-orchestrator" in cfg["mcp_servers"]
        assert "firecrawl" not in cfg["mcp_servers"]
        assert "penpot" not in cfg["mcp_servers"]

    def test_hermes_env_merge(self) -> None:
        """Merges managed router env keys while preserving comments and custom vars."""
        settings = _make_settings()
        existing = "# personal config\nCUSTOM_VAR=keep\nexport OPENAI_API_KEY=old\n"
        merged = build_hermes_env(settings, router_api_key="new-secret", existing_text=existing)

        assert "# personal config" in merged
        assert "CUSTOM_VAR=keep" in merged
        assert "OPENAI_API_KEY=new-secret" in merged
        assert "OPENAI_API_KEY=old" not in merged
        assert "ROUTER_URL=http://127.0.0.1:4000" in merged
        assert "OPENAI_BASE_URL=http://127.0.0.1:4000/v1" in merged
        assert merged.endswith("\n")

    def test_opencode_config(self) -> None:
        """Builds OpenCode JSON with chat-only profiles, env key ref, and MCP servers."""
        settings = _make_settings(apps={"firecrawl": True, "penpot": True})
        existing = {
            "provider": {"other": {"name": "Other"}},
            "mcp": {"custom": {"type": "remote", "url": "http://127.0.0.1:9000/mcp"}},
        }
        cfg = build_opencode_config(settings, repo_root=Path("/opt/hao"), existing=existing)

        assert cfg["$schema"] == "https://opencode.ai/config.json"
        assert cfg["model"] == "hao/code-worker"
        assert cfg["small_model"] == "hao/chat-default"
        assert "other" in cfg["provider"]
        hao = cfg["provider"]["hao"]
        assert hao["npm"] == "@ai-sdk/openai-compatible"
        assert hao["options"] == {
            "baseURL": "http://127.0.0.1:4000/v1",
            "apiKey": "{env:ROUTER_API_KEY}",
        }
        assert "chat-default" in hao["models"]
        assert "code-worker" in hao["models"]
        for non_chat in ("embeddings", "rerank", "tts", "stt", "image", "decision-gate", "comfyui"):
            assert non_chat not in hao["models"]
        assert cfg["mcp"]["custom"]["url"] == "http://127.0.0.1:9000/mcp"
        assert cfg["mcp"]["firecrawl"]["type"] == "local"
        assert cfg["mcp"]["penpot"] == {"type": "remote", "url": "http://127.0.0.1:4401/mcp"}

    def test_opencode_drops_small(self) -> None:
        """Removes stale hao small_model when code-worker profile is absent."""
        settings = _make_settings(include_code_worker=False)
        cfg = build_opencode_config(
            settings,
            repo_root=Path("/opt/hao"),
            existing={"small_model": "hao/chat-default"},
        )
        assert cfg["model"] == "hao/chat-default"
        assert "small_model" not in cfg

    def test_obsidian_config(self) -> None:
        """Builds secret-free Obsidian reference JSON with Copilot, Smart Connections, and CORS."""
        settings = _make_settings(apps={"firecrawl": True})
        cfg = build_obsidian_config(settings)

        assert cfg["router"] == {
            "base_url": "http://127.0.0.1:4000/v1",
            "api_key_env": "ROUTER_API_KEY",
        }
        assert cfg["copilot"]["chat_model"] == "chat-default"
        assert cfg["copilot"]["embedding_model"] == "embeddings"
        assert cfg["copilot"]["enable_cors"] is True
        assert cfg["smart_connections"]["rerank_url"] == "http://127.0.0.1:4000/v1/rerank"
        assert cfg["smart_connections"]["rerank_model"] == "rerank"
        assert cfg["local_rest_api"] == {
            "base_url": "http://127.0.0.1:27123",
            "api_key_env": "OBSIDIAN_API_KEY",
        }
        assert cfg["cors_allowed_origins"] == ["app://obsidian.md", "capacitor://localhost"]
        assert cfg["firecrawl"] == {
            "enabled": True,
            "scrape_url": "http://127.0.0.1:3002/v1/scrape",
        }


class TestSyncClientConfigs:
    def test_idempotent_sync(self, tmp_path: Path) -> None:
        """Writes all enabled client configs once with 0600 env perms, then reports unchanged."""
        settings = _make_settings()
        hermes_dir = tmp_path / "hermes"
        opencode_path = tmp_path / "opencode" / "opencode.json"
        obsidian_path = tmp_path / "obsidian.json"

        first = sync_client_configs(
            settings,
            router_api_key="test-token",
            repo_root=Path("/opt/hao"),
            hermes_dir=hermes_dir,
            opencode_path=opencode_path,
            obsidian_path=obsidian_path,
        )
        assert [r.status for r in first] == ["written", "written", "written", "written"]

        env_path = hermes_dir / ".env"
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
        assert "OPENAI_API_KEY=test-token" in env_path.read_text(encoding="utf-8")
        assert all("test-token" not in r.preview for r in first)

        parsed_yaml = yaml.safe_load((hermes_dir / "config.yaml").read_text(encoding="utf-8"))
        assert parsed_yaml["model"]["base_url"] == "http://127.0.0.1:4000/v1"
        parsed_oc = json.loads(opencode_path.read_text(encoding="utf-8"))
        assert parsed_oc["provider"]["hao"]["options"]["apiKey"] == "{env:ROUTER_API_KEY}"
        parsed_ob = json.loads(obsidian_path.read_text(encoding="utf-8"))
        assert parsed_ob["router"]["api_key_env"] == "ROUTER_API_KEY"

        second = sync_client_configs(
            settings,
            router_api_key="test-token",
            repo_root=Path("/opt/hao"),
            hermes_dir=hermes_dir,
            opencode_path=opencode_path,
            obsidian_path=obsidian_path,
        )
        assert [r.status for r in second] == ["unchanged", "unchanged", "unchanged", "unchanged"]

    def test_dry_run_redacts(self, tmp_path: Path) -> None:
        """Writes zero files during dry-run and hides real and existing env secrets."""
        settings = _make_settings()
        hermes_dir = tmp_path / "hermes"
        hermes_dir.mkdir()
        (hermes_dir / ".env").write_text("SECRET_OTHER=existing-secret\n", encoding="utf-8")
        opencode_path = tmp_path / "opencode.json"
        obsidian_path = tmp_path / "obsidian.json"

        results = sync_client_configs(
            settings,
            router_api_key="super-secret",
            hermes_dir=hermes_dir,
            opencode_path=opencode_path,
            obsidian_path=obsidian_path,
            dry_run=True,
        )
        assert [r.status for r in results] == ["dry-run", "dry-run", "dry-run", "dry-run"]
        assert not (hermes_dir / "config.yaml").exists()
        assert not opencode_path.exists()
        assert not obsidian_path.exists()
        joined = "\n".join(r.preview for r in results)
        assert "<ROUTER_API_KEY>" in joined
        assert "super-secret" not in joined
        assert "existing-secret" not in joined

    def test_dry_run_only_proposed_changes(self, tmp_path: Path) -> None:
        """Dry-run previews show only HAO changes and omit existing user secrets."""
        settings = _make_settings()
        hermes_dir = tmp_path / "hermes"
        hermes_dir.mkdir()
        (hermes_dir / "config.yaml").write_text(
            "theme: dark\nuser_secret: dummy-hermes-secret\n", encoding="utf-8"
        )
        opencode_path = tmp_path / "opencode.json"
        opencode_path.write_text(
            json.dumps(
                {
                    "theme": "dark",
                    "provider": {
                        "other": {"options": {"apiKey": "dummy-opencode-key"}},
                    },
                    "mcp": {"custom": {"type": "remote", "url": "http://127.0.0.1:9000/mcp"}},
                }
            ),
            encoding="utf-8",
        )
        obsidian_path = tmp_path / "obsidian.json"

        results = sync_client_configs(
            settings,
            router_api_key="super-secret",
            hermes_dir=hermes_dir,
            opencode_path=opencode_path,
            obsidian_path=obsidian_path,
            dry_run=True,
        )
        joined = "\n".join(r.preview for r in results)
        opencode_preview = next(r.preview for r in results if r.client == "opencode")
        assert "dummy-opencode-key" not in joined
        assert "dummy-hermes-secret" not in joined
        assert "super-secret" not in joined
        assert "theme: dark" not in joined
        assert '"other"' not in joined
        assert '"custom"' not in joined
        assert "custom" not in opencode_preview
        assert "http://127.0.0.1:9000/mcp" not in joined
        assert "hao/code-worker" in joined
        assert "http://127.0.0.1:4000/v1" in joined
        assert not (hermes_dir / ".env").exists()
        assert not obsidian_path.exists()

    def test_dry_run_hides_unmanaged_small_model(self, tmp_path: Path) -> None:
        """Omits unmanaged small_model from OpenCode dry-run preview while preserving on write."""
        settings = _make_settings(clients={"opencode": True}, include_code_worker=False)
        opencode_path = tmp_path / "opencode.json"
        original = json.dumps({"small_model": "other-provider/my-small"}) + "\n"
        opencode_path.write_text(original, encoding="utf-8")

        dry_results = sync_client_configs(
            settings,
            opencode_path=opencode_path,
            dry_run=True,
        )
        assert len(dry_results) == 1
        assert dry_results[0].status == "dry-run"
        assert "other-provider/my-small" not in dry_results[0].preview
        assert "small_model" not in dry_results[0].preview
        assert "hao/chat-default" in dry_results[0].preview
        assert opencode_path.read_text(encoding="utf-8") == original

        write_results = sync_client_configs(
            settings,
            opencode_path=opencode_path,
            dry_run=False,
        )
        assert len(write_results) == 1
        assert write_results[0].status == "written"
        written = json.loads(opencode_path.read_text(encoding="utf-8"))
        assert written["small_model"] == "other-provider/my-small"

    def test_missing_or_placeholder_key(self, tmp_path: Path) -> None:
        """Rejects missing or placeholder ROUTER_API_KEY when writing Hermes .env."""
        settings = _make_settings(clients={"hermes": True})
        for bad_key in (None, "", "<token_here>"):
            with pytest.raises(RuntimeError, match="ROUTER_API_KEY"):
                sync_client_configs(
                    settings,
                    router_api_key=bad_key,
                    hermes_dir=tmp_path / "hermes",
                )

    def test_filter_and_disabled(self, tmp_path: Path) -> None:
        """Honors settings.clients flags, only filter, and rejects unknown client names."""
        settings = _make_settings(clients={"hermes": False, "opencode": True, "obsidian": True})
        results = sync_client_configs(
            settings,
            hermes_dir=tmp_path / "hermes",
            opencode_path=tmp_path / "opencode.json",
            obsidian_path=tmp_path / "obsidian.json",
            only={"hermes", "obsidian"},
        )
        assert [r.client for r in results] == ["obsidian"]

        with pytest.raises(ValueError, match="Unknown client"):
            sync_client_configs(settings, only={"bogus"})

    def test_malformed_existing(self, tmp_path: Path) -> None:
        """Raises ValueError when existing client config files cannot be parsed."""
        settings = _make_settings()
        hermes_dir = tmp_path / "hermes"
        hermes_dir.mkdir()
        (hermes_dir / "config.yaml").write_text("model: [unclosed\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid YAML"):
            sync_client_configs(
                settings,
                router_api_key="test-token",
                hermes_dir=hermes_dir,
                only={"hermes"},
            )

        opencode_path = tmp_path / "opencode.json"
        opencode_path.write_text("{bad json", encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid JSON"):
            sync_client_configs(
                settings,
                opencode_path=opencode_path,
                only={"opencode"},
            )
