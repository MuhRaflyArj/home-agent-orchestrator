"""Tests for Docker Compose app profile resolution, loopback checks, and CLI."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
import yaml

from conftest import REPO_ROOT, make_test_settings
from orchestrator.apps import (
    COMPOSE_FILE,
    REQUIRED_PROFILE_SECRETS,
    _probe_health,
    _run_compose_config,
    available_profiles,
    build_compose_command,
    check_compose_loopback_bindings,
    main,
    requires_router_credentials,
    resolve_profiles,
    validate_router_docker_url,
    validate_router_requirements,
)
from orchestrator.config import SettingsConfig


def _make_apps_settings(apps: dict[str, bool]) -> SettingsConfig:
    data = make_test_settings().model_dump()
    data["apps"] = apps
    return SettingsConfig.model_validate(data)


def _make_fake_apps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *profiles: str) -> Path:
    apps_dir = tmp_path / "apps"
    for name in profiles:
        svc_dir = apps_dir / name
        svc_dir.mkdir(parents=True, exist_ok=True)
        (svc_dir / "compose.yml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setattr("orchestrator.apps.APPS_DIR", apps_dir)
    monkeypatch.setattr("orchestrator.apps.COMPOSE_FILE", apps_dir / "docker-compose.yml")
    return apps_dir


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
            "https://rig.example.ts.net/v1",
            "https://user:secret@rig.example.ts.net",
        ],
    )
    def test_bad_router_url(self, bad_url: str) -> None:
        """Rejects invalid, wildcard, path, or credential URLs."""
        with pytest.raises(ValueError) as exc_info:
            validate_router_docker_url(bad_url)
        assert "secret" not in str(exc_info.value)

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

    def test_router_credentials_per_profile(self) -> None:
        """Only open-webui, firecrawl, khoj, and paperclip require router credentials."""
        assert requires_router_credentials(["ntfy"]) is False
        assert requires_router_credentials(["qdrant", "searxng"]) is False
        assert requires_router_credentials(["ntfy", "open-webui"]) is True
        assert requires_router_credentials(["firecrawl"]) is True
        assert validate_router_requirements({}, ["ntfy"]) is None
        with pytest.raises(RuntimeError, match="ROUTER_API_KEY"):
            validate_router_requirements({}, ["khoj"])
        assert (
            validate_router_requirements(
                {"ROUTER_API_KEY": "tok", "ROUTER_DOCKER_URL": "https://rig.example.ts.net/"},
                ["paperclip"],
            )
            == "https://rig.example.ts.net"
        )

    def test_probe_health(self) -> None:
        """Probes loopback health URLs and fails on bad HTTP status."""

        def ok_handler(request: httpx.Request) -> httpx.Response:
            assert str(request.url) == "http://127.0.0.1:3000/health"
            return httpx.Response(200)

        with httpx.Client(transport=httpx.MockTransport(ok_handler)) as client:
            lines = _probe_health(["open-webui"], client=client)
        assert lines == ["PASS: open-webui http://127.0.0.1:3000/health -> 200"]

        with (
            httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(503))) as client,
            pytest.raises(RuntimeError, match="HTTP 503"),
        ):
            _probe_health(["open-webui"], client=client)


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
        """Flags wildcard ports and host network_mode variants."""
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
    network_mode: " HOST "
"""
        violations = check_compose_loopback_bindings(rendered)
        assert len(violations) == 4
        assert any("bad1" in v for v in violations)
        assert any("bad2" in v for v in violations)
        assert any("bad3" in v for v in violations)
        assert any("bad4" in v for v in violations)


class TestAppsCli:
    def test_example_defaults_select_no_profiles(self) -> None:
        """Example settings enable no apps, so install resolves to no profiles."""
        from orchestrator.config import load_settings

        assert resolve_profiles(load_settings(REPO_ROOT / "settings.example.yaml")) == []

    def test_install_dry_run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Runs dry-run preview without secrets and validates rendered compose."""
        _make_fake_apps(tmp_path, monkeypatch, "open-webui")
        monkeypatch.setattr(
            "orchestrator.apps._run_compose_config",
            lambda *_a, **_k: "services: {}\n",
        )
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        monkeypatch.delenv("ROUTER_DOCKER_URL", raising=False)

        code = main(
            [
                "install",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(tmp_path / "missing.env"),
                "--profile",
                "open-webui",
                "--dry-run",
            ]
        )
        assert code == 0
        out = capsys.readouterr().out
        assert "Dry run profiles: open-webui" in out
        assert "PASS: docker compose config & loopback binding check" in out

    def test_install_requires_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Rejects live install when ROUTER_API_KEY or ROUTER_DOCKER_URL is missing."""
        _make_fake_apps(tmp_path, monkeypatch, "open-webui")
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
                "--profile",
                "open-webui",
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
                "--profile",
                "open-webui",
            ]
        )
        assert code2 == 1
        assert "ROUTER_DOCKER_URL" in capsys.readouterr().out

    def test_install_checks_and_cleans_url(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Validates loopback guard before up -d and passes stripped ROUTER_DOCKER_URL."""
        _make_fake_apps(tmp_path, monkeypatch, "open-webui")
        monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/docker")
        monkeypatch.setenv("ROUTER_API_KEY", "test-key")
        monkeypatch.setenv("ROUTER_DOCKER_URL", "https://rig.example.ts.net/")
        monkeypatch.setenv("OPEN_WEBUI_SECRET_KEY", "owui-test-secret")

        calls: list[tuple[list[str], dict[str, str] | None]] = []

        def fake_run(
            cmd: list[str],
            *,
            env: dict[str, str] | None = None,
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            calls.append((cmd, env))
            if cmd[-1] == "config":
                return subprocess.CompletedProcess(cmd, 0, stdout="services: {}\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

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
        assert [c[0][-1] for c in calls] == ["config", "-d"]
        assert calls[1][1] is not None
        assert calls[1][1]["ROUTER_DOCKER_URL"] == "https://rig.example.ts.net"

    def test_install_requires_profile_secret(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Rejects live install when a profile secret is missing or placeholder."""
        _make_fake_apps(tmp_path, monkeypatch, "searxng")
        monkeypatch.setenv("ROUTER_API_KEY", "test-key")
        monkeypatch.setenv("ROUTER_DOCKER_URL", "https://rig.example.ts.net")
        monkeypatch.setenv("SEARXNG_SECRET", "<secret_here>")

        code = main(
            [
                "install",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(tmp_path / "missing.env"),
                "--profile",
                "searxng",
            ]
        )
        assert code == 1
        assert "SEARXNG_SECRET" in capsys.readouterr().out

    def test_install_non_router_without_router_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Starts ntfy alone without ROUTER_API_KEY or ROUTER_DOCKER_URL."""
        _make_fake_apps(tmp_path, monkeypatch, "ntfy")
        monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/docker")
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        monkeypatch.delenv("ROUTER_DOCKER_URL", raising=False)

        def fake_run(
            cmd: list[str], *, env: dict[str, str] | None = None, **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            assert env is None or "ROUTER_DOCKER_URL" not in env
            if cmd[-1] == "config":
                return subprocess.CompletedProcess(cmd, 0, stdout="services: {}\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        code = main(
            [
                "install",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(tmp_path / "missing.env"),
                "--profile",
                "ntfy",
            ]
        )
        assert code == 0, capsys.readouterr().out

    def test_install_searxng_secret_only_without_router(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Requires only SEARXNG_SECRET for searxng, not router credentials."""
        _make_fake_apps(tmp_path, monkeypatch, "searxng")
        monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/docker")
        monkeypatch.delenv("ROUTER_API_KEY", raising=False)
        monkeypatch.delenv("ROUTER_DOCKER_URL", raising=False)
        monkeypatch.setenv("SEARXNG_SECRET", "searxng-secret")
        monkeypatch.setattr(
            "orchestrator.apps._run_compose_config",
            lambda *_a, **_k: "services: {}\n",
        )
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
        )
        code = main(
            [
                "install",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--env-file",
                str(tmp_path / "missing.env"),
                "--profile",
                "searxng",
            ]
        )
        assert code == 0, capsys.readouterr().out

    def test_install_blocks_bad_port(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Aborts live install before docker compose up when a non-loopback port is found."""
        _make_fake_apps(tmp_path, monkeypatch, "open-webui")
        monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/docker")
        monkeypatch.setenv("ROUTER_API_KEY", "test-key")
        monkeypatch.setenv("ROUTER_DOCKER_URL", "https://rig.example.ts.net")
        monkeypatch.setenv("OPEN_WEBUI_SECRET_KEY", "owui-test-secret")

        up_called = False

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal up_called
            if cmd[-1] == "config":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout='services:\n  web:\n    ports:\n      - "3000:8080"\n',
                    stderr="",
                )
            up_called = True
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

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
        assert code == 1
        assert not up_called
        assert "Loopback policy violation" in capsys.readouterr().out

    @pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not installed")
    def test_check_repo_compose(self, capsys: pytest.CaptureFixture[str]) -> None:
        """Validates all 10 repo Docker Compose profiles, loopback bindings, and unique ports."""
        assert COMPOSE_FILE.is_file()
        expected = [
            "open-webui",
            "searxng",
            "firecrawl",
            "dify",
            "khoj",
            "paperclip",
            "penpot",
            "qdrant",
            "ntfy",
            "observability",
        ]
        assert available_profiles() == expected
        code = main(
            [
                "check",
                "--settings",
                str(REPO_ROOT / "settings.example.yaml"),
                "--all",
            ]
        )
        out = capsys.readouterr().out
        assert code == 0, out
        for name in expected:
            assert f"PASS: profile {name}" in out
        assert "PASS: combined profiles" in out

        combined = yaml.safe_load(_run_compose_config(COMPOSE_FILE, None, expected))
        seen_ports: dict[str, str] = {}
        for svc_name, svc in (combined.get("services") or {}).items():
            for port in svc.get("ports") or []:
                published = str(port["published"]) if isinstance(port, dict) else port.split(":")[1]
                assert published not in seen_ports, (
                    f"Port {published} collides between {seen_ports[published]} and {svc_name}"
                )
                seen_ports[published] = svc_name

    def test_observability_configs_parse(self) -> None:
        """Ensures observability YAML configs and starter Grafana dashboard parse cleanly."""
        obs_dir = REPO_ROOT / "apps" / "observability"
        yaml_paths = [
            obs_dir / "prometheus.yml",
            obs_dir / "alerts.yml",
            obs_dir / "alertmanager.yml",
            obs_dir / "grafana" / "provisioning" / "datasources" / "prometheus.yml",
            obs_dir / "grafana" / "provisioning" / "dashboards" / "dashboards.yml",
        ]
        for path in yaml_paths:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            assert isinstance(data, dict), f"Expected YAML mapping in {path}"

        dashboard = json.loads(
            (obs_dir / "grafana" / "dashboards" / "hao-overview.json").read_text(encoding="utf-8")
        )
        assert isinstance(dashboard.get("panels"), list) and len(dashboard["panels"]) > 0

    def test_profile_secrets_in_env_example(self) -> None:
        """Ensures every REQUIRED_PROFILE_SECRETS key is documented in root .env.example."""
        env_keys = {
            line.split("=", 1)[0].strip()
            for line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
            if "=" in line and not line.lstrip().startswith("#")
        }
        for profile, keys in REQUIRED_PROFILE_SECRETS.items():
            for key in keys:
                assert key in env_keys, f"{profile} requires {key}, missing from .env.example"
