"""Tests for router service template rendering and validation."""

from __future__ import annotations

import platform
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from conftest import REPO_ROOT
from orchestrator.services import (
    LAUNCHD_TEMPLATE,
    REMOTION_LAUNCHD_TEMPLATE,
    REMOTION_SYSTEMD_TEMPLATE,
    SYSTEMD_TEMPLATE,
    build_substitutions,
    install_service,
    main,
    render_template,
)


class TestRouterServices:
    def test_render_templates(self) -> None:
        """Renders systemd and launchd templates with XML escaping for plist output."""
        subs = build_substitutions(
            repo_root=Path("/tmp/repo&test"),
            uv_bin="/usr/local/bin/uv",
            host="127.0.0.1",
            port=4000,
            settings_path=Path("/tmp/repo&test/settings.yaml"),
            env_file=Path("/tmp/repo&test/.env"),
            log_dir=Path("/tmp/logs"),
        )

        systemd = render_template(SYSTEMD_TEMPLATE, subs, xml=False)
        assert (
            'ExecStart="/usr/local/bin/uv" run --locked hao router --host 127.0.0.1 --port 4000 '
            '--settings "/tmp/repo&test/settings.yaml" --env-file "/tmp/repo&test/.env"'
        ) in systemd
        assert "__" not in systemd

        plist = render_template(LAUNCHD_TEMPLATE, subs, xml=True)
        assert "/tmp/repo&amp;test" in plist
        assert "__" not in plist

    def test_render_remotion_templates(self) -> None:
        """Renders Remotion worker systemd and launchd templates with loopback listen settings."""
        subs = {
            **build_substitutions(
                repo_root=Path("/tmp/repo&test"),
                uv_bin="",
                host="127.0.0.1",
                port=3001,
                settings_path=Path("/tmp/repo&test/settings.yaml"),
                env_file=Path("/tmp/repo&test/.env"),
                log_dir=Path("/tmp/logs"),
            ),
            "NPM_BIN": "/usr/local/bin/npm",
            "HW_ACCEL": "true",
            "JOB_RETENTION_DAYS": "7",
        }
        systemd = render_template(REMOTION_SYSTEMD_TEMPLATE, subs, xml=False)
        assert "REMOTION_LISTEN=127.0.0.1:3001" in systemd
        assert "REMOTION_JOB_RETENTION_DAYS=7" in systemd
        assert "__" not in systemd

        plist = render_template(REMOTION_LAUNCHD_TEMPLATE, subs, xml=True)
        assert "/tmp/repo&amp;test/modules/remotion" in plist
        assert "__" not in plist

    def test_non_loopback(self) -> None:
        """Refuses to render service templates for non-loopback hosts."""
        with pytest.raises(ValueError):
            build_substitutions(
                repo_root=Path("/tmp/repo"),
                uv_bin="uv",
                host="0.0.0.0",
                port=4000,
                settings_path=Path("/tmp/settings.yaml"),
                env_file=Path("/tmp/.env"),
                log_dir=Path("/tmp/logs"),
            )

    def test_systemd_restart(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Runs daemon-reload, enable, and restart using ~/.local/bin/uv on Linux."""
        local_uv = tmp_path / ".local" / "bin" / "uv"
        local_uv.parent.mkdir(parents=True)
        local_uv.write_text("#!/bin/sh\n", encoding="utf-8")
        local_uv.chmod(0o755)
        env_file = tmp_path / ".env"
        env_file.write_text("ROUTER_API_KEY=test-key\n", encoding="utf-8")

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setattr(shutil, "which", lambda _cmd: None)
        monkeypatch.setattr(platform, "system", lambda: "Linux")
        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr("orchestrator.services.wait_for_port", lambda _h, _p: None)

        dest = install_service(
            settings_path=REPO_ROOT / "settings.example.yaml",
            env_file=env_file,
        )

        unit = Path(dest).read_text(encoding="utf-8")
        assert f'ExecStart="{local_uv}"' in unit
        assert calls == [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "hao-router.service"],
            ["systemctl", "--user", "restart", "hao-router.service"],
        ]

    def test_remotion_dry_run(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Renders Remotion service unit via --service remotion --dry-run on Linux."""
        fake_npm = tmp_path / "npm"
        fake_npm.write_text("#!/bin/sh\n", encoding="utf-8")
        fake_npm.chmod(0o755)
        monkeypatch.setattr(shutil, "which", lambda name: str(fake_npm) if name == "npm" else None)
        monkeypatch.setattr(platform, "system", lambda: "Linux")
        data = yaml.safe_load((REPO_ROOT / "settings.example.yaml").read_text(encoding="utf-8"))
        data["modules"]["remotion"]["enabled"] = True
        enabled = tmp_path / "settings-remotion.yaml"
        enabled.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        rendered = install_service(
            settings_path=enabled,
            env_file=tmp_path / ".env",
            service="remotion",
            dry_run=True,
        )
        assert "REMOTION_LISTEN=127.0.0.1:3001" in rendered
        assert "REMOTION_HW_ACCEL=true" in rendered

    def test_missing_uv(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Raises RuntimeError when uv cannot be found on PATH or in ~/.local/bin."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setattr(shutil, "which", lambda _cmd: None)

        with pytest.raises(RuntimeError, match="Required command not found: uv"):
            install_service(
                settings_path=REPO_ROOT / "settings.example.yaml",
                env_file=tmp_path / ".env",
                dry_run=True,
            )

    def test_missing_settings(self, tmp_path: Path) -> None:
        """Raises FileNotFoundError when explicit --settings path does not exist."""
        missing = tmp_path / "missing.yaml"
        with pytest.raises(FileNotFoundError, match="Config file not found"):
            main(["--settings", str(missing), "--dry-run"])

    def test_default_settings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Falls back to settings.example.yaml when --settings is omitted."""
        example = tmp_path / "settings.example.yaml"
        example.write_text((REPO_ROOT / "settings.example.yaml").read_text(encoding="utf-8"))
        local_uv = tmp_path / ".local" / "bin" / "uv"
        local_uv.parent.mkdir(parents=True)
        local_uv.write_text("#!/bin/sh\n", encoding="utf-8")
        local_uv.chmod(0o755)
        monkeypatch.setattr("orchestrator.services.REPO_ROOT", tmp_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setattr(shutil, "which", lambda _cmd: None)

        code = main(["--dry-run"])
        assert code == 0
        assert str(example) in capsys.readouterr().out
