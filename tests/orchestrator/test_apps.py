"""Tests for Docker Compose app profile resolution, loopback checks, and CLI."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import REPO_ROOT, make_test_settings
from orchestrator.apps import (
    COMPOSE_FILE,
    available_profiles,
    build_compose_command,
    check_compose_loopback_bindings,
    main,
    resolve_profiles,
    validate_router_docker_url,
)
from orchestrator.config import SettingsConfig


def _make_apps_settings(apps: dict[str, bool]) -> SettingsConfig:
    data = make_test_settings().model_dump()
    data["apps"] = apps
    return SettingsConfig.model_validate(data)


class TestAppsHelpers:
    def test_valid_router_url(self) -> None:
        """Accepts http/https origin URLs and strips trailing slashes."""
        assert (
            validate_router_docker_url("https://rig.example.ts.net/")
            == "https://rig.example.ts.net"
        )
        assert validate_router_docker_url("http://172.18.0.1:4000") == "http://172.18.0.1:4000"

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "<url_here>",
            "ftp://rig.example.ts.net",
            "http://0.0.0.0:4000",
            "http://[::]:4000",
            "https://rig.example.ts.net?foo=bar",
            "https://rig.example.ts.net#frag",
            "https://rig.example.ts.net\nX-Bad: 1",
        ],
    )
    def test_bad_router_url(self, bad_url: str) -> None:
        """Rejects missing, placeholder, wildcard, non-http, query, or whitespace URLs."""
        with pytest.raises(ValueError):
            validate_router_docker_url(bad_url)

    def test_resolve_profiles(self, tmp_path: Path) -> None:
        """Resolves enabled, requested, and all profiles present on disk."""
        for name in ("open-webui", "searxng", "qdrant"):
            d = tmp_path / name
            d.mkdir()
            (d / "compose.yml").write_text("services: {}\n", encoding="utf-8")

        settings = _make_apps_settings({"open_webui": True, "searxng": True, "qdrant": False})
        assert available_profiles(tmp_path) == ["open-webui", "searxng", "qdrant"]
        assert resolve_profiles(settings, apps_dir=tmp_path) == ["open-webui", "searxng"]
        assert resolve_profiles(settings, apps_dir=tmp_path, include_all=True) == [
            "open-webui",
            "searxng",
            "qdrant",
        ]
        assert resolve_profiles(
            settings,
            apps_dir=tmp_path,
            requested=["qdrant", "qdrant"],
        ) == ["qdrant"]

        with pytest.raises(ValueError, match="Unknown app profile"):
            resolve_profiles(settings, apps_dir=tmp_path, requested=["bogus"])

        with pytest.raises(ValueError, match="no compose.yml"):
            resolve_profiles(settings, apps_dir=tmp_path, requested=["dify"])

    def test_compose_command(self, tmp_path: Path) -> None:
        """Builds docker compose command with optional env-file and profile flags."""
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        cmd = build_compose_command(
            tmp_path / "docker-compose.yml",
            env_file,
            ["open-webui", "searxng"],
            ["up", "-d"],
        )
        assert cmd == [
            "docker",
            "compose",
            "-f",
            str(tmp_path / "docker-compose.yml"),
            "--env-file",
            str(env_file),
            "--profile",
            "open-webui",
            "--profile",
            "searxng",
            "up",
            "-d",
        ]


class TestLoopbackPortGuard:
    def test_valid_bindings(self) -> None:
        """Accepts empty services and ports strictly bound to 127.0.0.1."""
        assert check_compose_loopback_bindings("name: test\nservices: {}\n") == []
        rendered = """
services:
  web:
    ports:
      - "127.0.0.1:3000:8080"
      - mode: ingress
        host_ip: "127.0.0.1"
        target: 8081
        published: "8081"
"""
        assert check_compose_loopback_bindings(rendered) == []

    def test_rejects_wildcard_and_host_net(self) -> None:
        """Flags wildcard host_ip, missing host_ip, string bare ports, and host network mode."""
        rendered = """
services:
  bad1:
    ports:
      - "3000:8080"
  bad2:
    ports:
      - host_ip: "0.0.0.0"
        target: 8080
        published: "8080"
  bad3:
    ports:
      - target: 8080
        published: "8080"
  bad4:
    network_mode: host
"""
        violations = check_compose_loopback_bindings(rendered)
        assert len(violations) == 4
        assert any("bad1" in v for v in violations)
        assert any("bad2" in v for v in violations)
        assert any("bad3" in v for v in violations)
        assert any("bad4" in v for v in violations)


class TestAppsCli:
    def test_install_dry_run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Allows install --dry-run without secrets and validates compose when available."""
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        monkeypatch.delenv("ROUTER_DOCKER_URL", raising=False)
        code = main(
            [
                "install",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(tmp_path / "missing.env"),
                "--dry-run",
            ]
        )
        assert code == 0
        out = capsys.readouterr().out
        assert "No enabled app profiles" in out or "Dry run" in out

    def test_install_requires_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Rejects live install when ROUTER_API_KEY or ROUTER_DOCKER_URL is missing."""
        apps_dir = tmp_path / "apps"
        svc_dir = apps_dir / "open-webui"
        svc_dir.mkdir(parents=True)
        (svc_dir / "compose.yml").write_text("services: {}\n", encoding="utf-8")
        monkeypatch.setattr("orchestrator.apps.APPS_DIR", apps_dir)
        monkeypatch.setattr("orchestrator.apps.COMPOSE_FILE", apps_dir / "docker-compose.yml")
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        monkeypatch.delenv("ROUTER_DOCKER_URL", raising=False)

        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        code = main(
            [
                "install",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(env_file),
            ]
        )
        assert code == 1
        assert "ROUTER_API_KEY" in capsys.readouterr().out

        env_file.write_text("ROUTER_API_KEY=tok\n", encoding="utf-8")
        code2 = main(
            [
                "install",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(env_file),
            ]
        )
        assert code2 == 1
        assert "ROUTER_DOCKER_URL" in capsys.readouterr().out

    def test_install_runs_compose(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Invokes docker compose up -d when required env vars are set."""
        apps_dir = tmp_path / "apps"
        svc_dir = apps_dir / "open-webui"
        svc_dir.mkdir(parents=True)
        (svc_dir / "compose.yml").write_text("services: {}\n", encoding="utf-8")
        monkeypatch.setattr("orchestrator.apps.APPS_DIR", apps_dir)
        monkeypatch.setattr("orchestrator.apps.COMPOSE_FILE", apps_dir / "docker-compose.yml")
        monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/docker")
        monkeypatch.setenv("ROUTER_API_KEY", "test-key")
        monkeypatch.setenv("ROUTER_DOCKER_URL", "https://rig.example.ts.net")

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(subprocess, "run", fake_run)
        code = main(
            [
                "install",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(tmp_path / "missing.env"),
                "--profile",
                "open-webui",
            ]
        )
        assert code == 0
        assert calls and calls[0][-2:] == ["up", "-d"]

    @pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not installed")
    def test_check_repo_compose(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Validates the repository root apps/docker-compose.yml and loopback bindings."""
        assert COMPOSE_FILE.is_file()
        code = main(
            [
                "check",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--all",
            ]
        )
        assert code == 0, capsys.readouterr().out
