"""Tests for settings.yaml Pydantic schemas, loader, and template parity."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from conftest import REPO_ROOT
from orchestrator.config import (
    SettingsConfig,
    is_placeholder_secret,
    load_settings,
    parse_loopback_listen,
    validate_settings,
)


class TestTemplates:
    def test_template_parity(self) -> None:
        """Verifies settings.example.yaml structure and api_key_env parity with .env.example."""
        raw = (REPO_ROOT / "settings.example.yaml").read_text(encoding="utf-8")
        data: Any = yaml.safe_load(raw)
        assert isinstance(data, dict)
        assert set(data.keys()) == {"router", "endpoints", "profiles", "apps", "clients", "modules"}
        assert data["router"] == {"listen": "127.0.0.1:4000"}

        env_keys = {
            line.split("=", 1)[0].strip()
            for line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
            if "=" in line and not line.lstrip().startswith("#")
        }
        assert set(data["endpoints"].keys()) == {"primary", "openrouter"}
        for endpoint in data["endpoints"].values():
            assert set(endpoint.keys()) == {"base_url", "api_key_env"}
            assert endpoint["api_key_env"] in env_keys

        assert data["profiles"]["supervisor"]["endpoint"] == "primary"
        assert data["profiles"]["comfyui"]["path"] == "/upstream/comfyui"
        assert all(isinstance(enabled, bool) for enabled in data["apps"].values())
        assert all(isinstance(enabled, bool) for enabled in data["clients"].values())
        assert data["modules"]["remotion"] == {
            "enabled": True,
            "listen": "127.0.0.1:3001",
            "hw_accel": True,
            "job_retention_days": 7,
        }
        assert data["modules"]["comfyui"] == {"enabled": True}


class TestSettingsConfig:
    def test_example_file(self) -> None:
        """Loads settings.example.yaml with expected endpoints, profiles, and toggles."""
        settings = load_settings(REPO_ROOT / "settings.example.yaml")

        assert settings.router.listen == "127.0.0.1:4000"
        assert set(settings.endpoints.keys()) == {"primary", "openrouter"}
        assert settings.profiles["supervisor"].endpoint == "primary"
        assert settings.profiles["image"].kind == "image"
        assert settings.profiles["comfyui"].path == "/upstream/comfyui"
        assert settings.apps["qdrant"] is False
        assert settings.clients["hermes"] is True
        assert settings.modules.remotion.listen == "127.0.0.1:3001"
        assert settings.modules.remotion.hw_accel is True
        assert settings.modules.remotion.job_retention_days == 7
        assert settings.modules.comfyui.enabled is True

    @pytest.mark.parametrize(
        "bad_listen",
        ["0.0.0.0:4000", "localhost:4000", "127.0.0.1", "127.0.0.1:0", "127.0.0.1:70000"],
    )
    def test_bad_listen(self, bad_listen: str) -> None:
        """Rejects non-loopback hosts and invalid ports for router and remotion."""
        with pytest.raises(ValueError):
            parse_loopback_listen(bad_listen)

        base = {
            "endpoints": {"primary": {"base_url": "http://127.0.0.1:8080/v1"}},
            "profiles": {"chat-default": {"endpoint": "primary", "model": "m"}},
        }
        with pytest.raises(ValidationError):
            SettingsConfig.model_validate({**base, "router": {"listen": bad_listen}})

        with pytest.raises(ValidationError):
            SettingsConfig.model_validate({**base, "modules": {"remotion": {"listen": bad_listen}}})

        with pytest.raises(ValidationError):
            SettingsConfig.model_validate(
                {**base, "modules": {"remotion": {"job_retention_days": 0}}}
            )

    def test_unknown_endpoint(self) -> None:
        """Rejects profiles referencing an endpoint not defined in endpoints."""
        with pytest.raises(ValidationError, match="unknown endpoints"):
            SettingsConfig.model_validate(
                {
                    "endpoints": {"primary": {"base_url": "http://127.0.0.1:8080/v1"}},
                    "profiles": {"chat-default": {"endpoint": "missing", "model": "foo"}},
                }
            )

    def test_profile_target(self) -> None:
        """Requires each profile to set exactly one of model or path."""
        base = {"endpoints": {"primary": {"base_url": "http://127.0.0.1:8080/v1"}}}
        with pytest.raises(ValidationError):
            SettingsConfig.model_validate({**base, "profiles": {"bad": {"endpoint": "primary"}}})

        with pytest.raises(ValidationError):
            SettingsConfig.model_validate(
                {
                    **base,
                    "profiles": {
                        "bad": {
                            "endpoint": "primary",
                            "model": "x",
                            "path": "/upstream/comfyui",
                        }
                    },
                }
            )

    def test_image_profile_fields(self) -> None:
        """Validates kind='image' and lora_dir constraints on ProfileConfig."""
        base = {"endpoints": {"primary": {"base_url": "http://127.0.0.1:8080/v1"}}}
        ok = SettingsConfig.model_validate(
            {
                **base,
                "profiles": {
                    "img": {
                        "endpoint": "primary",
                        "model": "sd-krea",
                        "kind": "image",
                        "lora_dir": "~/models/image/loras",
                    }
                },
            }
        )
        assert ok.profiles["img"].kind == "image"
        assert ok.profiles["img"].lora_dir == "~/models/image/loras"

        bad_cases = [
            {"endpoint": "primary", "model": "m", "lora_dir": "/tmp/loras"},
            {"endpoint": "primary", "path": "/upstream/sd", "kind": "image"},
            {
                "endpoint": "primary",
                "model": "sd",
                "kind": "image",
                "lora_dir": "/tmp/\x00loras",
            },
            {"endpoint": "primary", "model": "sd", "kind": "video"},
            {"endpoint": "primary", "model": "bad/model", "kind": "image"},
            {"endpoint": "primary", "model": ".", "kind": "image"},
            {"endpoint": "primary", "model": "..", "kind": "image"},
            {"endpoint": "primary", "model": "bad\x00model", "kind": "image"},
        ]
        for profile in bad_cases:
            with pytest.raises(ValidationError):
                SettingsConfig.model_validate({**base, "profiles": {"bad": profile}})

    def test_invalid_yaml(self, tmp_path: Path) -> None:
        """Raises ValueError with file context when settings.yaml has invalid YAML."""
        bad_file = tmp_path / "settings.yaml"
        bad_file.write_text("router: [unclosed\n", encoding="utf-8")

        with pytest.raises(ValueError, match="Invalid YAML"):
            load_settings(bad_file)

    def test_missing_secret(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Raises RuntimeError when required secrets are missing and not allowed."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=secret-value\n", encoding="utf-8")

        with pytest.raises(RuntimeError, match="PRIMARY_API_KEY"):
            validate_settings(
                REPO_ROOT / "settings.example.yaml",
                env_file=env_file,
                allow_missing_secrets=False,
            )

    def test_local_setup_without_cloud_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Passes with only router and primary keys when no profile uses openrouter."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text(
            "ROUTER_API_KEY=router-real\nPRIMARY_API_KEY=primary-real\n"
            "OPENROUTER_API_KEY=<token_here>\n",
            encoding="utf-8",
        )

        settings, problems = validate_settings(
            REPO_ROOT / "settings.example.yaml", env_file=env_file
        )
        assert settings.profiles["chat-default"].endpoint == "primary"
        assert problems == []

    def test_placeholder_rejected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Rejects placeholder values for required secrets instead of accepting the example."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text(
            "ROUTER_API_KEY=<token_here>\nPRIMARY_API_KEY=primary-real\n", encoding="utf-8"
        )

        with pytest.raises(RuntimeError, match="Placeholder.*ROUTER_API_KEY"):
            validate_settings(REPO_ROOT / "settings.example.yaml", env_file=env_file)

    def test_placeholder_primary_notes_hir_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Placeholder PRIMARY_API_KEY error notes it should match HIR SERVER_API_KEY."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text(
            "ROUTER_API_KEY=router-real\nPRIMARY_API_KEY=<token_here>\n", encoding="utf-8"
        )

        with pytest.raises(RuntimeError, match="SERVER_API_KEY"):
            validate_settings(REPO_ROOT / "settings.example.yaml", env_file=env_file)

    def test_missing_primary_notes_hir_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Missing or empty PRIMARY_API_KEY error notes it should match HIR SERVER_API_KEY."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=router-real\nPRIMARY_API_KEY=   \n", encoding="utf-8")

        with pytest.raises(RuntimeError, match="Missing.*PRIMARY_API_KEY.*SERVER_API_KEY"):
            validate_settings(REPO_ROOT / "settings.example.yaml", env_file=env_file)

    def test_empty_angle_placeholder_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rejects an empty <> placeholder for required secrets."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=<>\nPRIMARY_API_KEY=primary-real\n", encoding="utf-8")

        with pytest.raises(RuntimeError, match="Placeholder.*ROUTER_API_KEY"):
            validate_settings(REPO_ROOT / "settings.example.yaml", env_file=env_file)

    def test_active_openrouter_requires_real_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Requires a non-placeholder OPENROUTER_API_KEY when a profile uses openrouter."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        settings_file = tmp_path / "settings.yaml"
        raw = yaml.safe_load((REPO_ROOT / "settings.example.yaml").read_text(encoding="utf-8"))
        raw["profiles"]["cloud"] = {"endpoint": "openrouter", "model": "vendor/model"}
        settings_file.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

        env_file = tmp_path / ".env"
        env_file.write_text(
            "ROUTER_API_KEY=router-real\nPRIMARY_API_KEY=primary-real\n", encoding="utf-8"
        )
        with pytest.raises(RuntimeError, match="Missing.*OPENROUTER_API_KEY"):
            validate_settings(settings_file, env_file=env_file)

        monkeypatch.setenv("OPENROUTER_API_KEY", "<token_here>")
        with pytest.raises(RuntimeError, match="Placeholder.*OPENROUTER_API_KEY"):
            validate_settings(settings_file, env_file=env_file)

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("", True),
            ("   \t  ", True),
            ("<>", True),
            (" <> ", True),
            ("<token_here>", True),
            ("  <secret_here>  ", True),
            ("real-secret", False),
            ("<not-closed", False),
            ("a<b>c", False),
        ],
    )
    def test_is_placeholder_secret(self, value: str, expected: bool) -> None:
        """Classifies empty, whitespace-only, and angle-bracket placeholders accurately."""
        assert is_placeholder_secret(value) is expected

    def test_allow_missing_reports_placeholders(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reports missing and placeholder required vars without raising when allowed."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=<token_here>\n", encoding="utf-8")

        _, problems = validate_settings(
            REPO_ROOT / "settings.example.yaml",
            env_file=env_file,
            allow_missing_secrets=True,
        )
        assert problems == ["ROUTER_API_KEY", "PRIMARY_API_KEY"]

    def test_template_validation_separate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Loads the example template without any secret environment present."""
        for key in ("ROUTER_API_KEY", "PRIMARY_API_KEY", "OPENROUTER_API_KEY"):
            monkeypatch.delenv(key, raising=False)

        settings = load_settings(REPO_ROOT / "settings.example.yaml")
        assert set(settings.endpoints) == {"primary", "openrouter"}
