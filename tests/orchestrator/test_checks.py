"""Tests for pluggable shell, media, and browser check runners."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import ModuleType

import pytest

from orchestrator.checks import (
    BrowserCheckRunner,
    CheckOutcome,
    MediaCheckRunner,
    ShellCheckRunner,
    run_checks,
)
from orchestrator.queue.models import CheckSpec


class _FakeProc:
    def __init__(self, stdout: bytes, stderr: bytes, returncode: int) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True


class TestShellCheck:
    async def test_pass(self, tmp_path: Path) -> None:
        """Reports passed outcome when shell command exits zero."""
        spec = CheckSpec(name="ok", kind="shell", command="echo hello")
        outcome = await ShellCheckRunner(allow_shell=True).run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is True
        assert outcome.name == "ok"
        assert outcome.kind == "shell"
        assert "hello" in outcome.summary

    async def test_fail(self, tmp_path: Path) -> None:
        """Reports failed outcome when shell command exits non-zero."""
        spec = CheckSpec(name="fail", kind="shell", command="echo boom >&2 && exit 3")
        outcome = await ShellCheckRunner(allow_shell=True).run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is False
        assert "boom" in outcome.summary

    async def test_timeout(self, tmp_path: Path) -> None:
        """Kills timed-out shell command and returns a failed outcome."""
        spec = CheckSpec(
            name="slow",
            kind="shell",
            command="sleep 5",
            timeout_seconds=1,
        )
        outcome = await ShellCheckRunner(allow_shell=True).run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is False
        assert "Timed out" in outcome.summary

    async def test_strips_secrets(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Drops dummy credentials and keeps PATH before shell verification commands."""
        monkeypatch.setenv("ROUTER_API_KEY", "secret-val")
        monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-val")
        monkeypatch.setenv("DB_PASSWORD", "db-dummy")
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        spec = CheckSpec(
            name="env",
            kind="shell",
            command=(
                'test -z "${ROUTER_API_KEY:-}" && test -z "${OPENROUTER_API_KEY:-}" '
                '&& test -z "${DB_PASSWORD:-}" && test -n "${PATH:-}"'
            ),
        )
        outcome = await ShellCheckRunner(allow_shell=True).run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is True

    async def test_shell_disabled_by_default(self, tmp_path: Path) -> None:
        """Refuses shell checks by default unless allow_shell is explicitly enabled."""
        spec = CheckSpec(name="ok", kind="shell", command="echo hello")
        outcome = await ShellCheckRunner().run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is False
        assert "allow_shell" in outcome.summary


class TestMediaCheck:
    async def test_missing_file(self, tmp_path: Path) -> None:
        """Fails cleanly when target media file does not exist."""
        spec = CheckSpec(name="clip", kind="media", target="missing.mp4")
        outcome = await MediaCheckRunner().run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is False
        assert "not found" in outcome.summary

    async def test_path_escape(self, tmp_path: Path) -> None:
        """Rejects target paths that escape the workspace directory."""
        outside = tmp_path.parent / "secret.mp4"
        spec = CheckSpec(name="escape", kind="media", target=f"../{outside.name}")
        outcome = await MediaCheckRunner().run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is False
        assert "escapes" in outcome.summary

    async def test_ffprobe_ok(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Passes when mocked ffprobe returns valid duration JSON."""
        media = tmp_path / "demo.mp4"
        media.write_bytes(b"fake")

        async def fake_exec(*args: object, **kwargs: object) -> _FakeProc:
            del kwargs
            assert args[0] == "ffprobe"
            assert str(media) in args
            return _FakeProc(b'{"format": {"duration": "2.5"}}', b"", 0)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        spec = CheckSpec(name="demo", kind="media", target="demo.mp4")
        outcome = await MediaCheckRunner().run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is True
        assert "2.50s" in outcome.summary

    async def test_ffprobe_allowlisted_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ffprobe subprocess inherits only allowlisted vars, not dummy credentials."""
        media = tmp_path / "demo.mp4"
        media.write_bytes(b"fake")
        seen: dict[str, object] = {}

        async def fake_exec(*args: object, **kwargs: object) -> _FakeProc:
            seen["env"] = kwargs["env"]
            return _FakeProc(b'{"format": {"duration": "1.0"}}', b"", 0)

        monkeypatch.setenv("DB_PASSWORD", "db-dummy")
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        spec = CheckSpec(name="demo", kind="media", target="demo.mp4")
        outcome = await MediaCheckRunner().run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is True
        assert isinstance(seen["env"], dict)
        assert "DB_PASSWORD" not in seen["env"]
        assert seen["env"].get("PATH") == "/usr/bin:/bin"

    async def test_ffprobe_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fails cleanly when ffprobe executable is unavailable."""
        media = tmp_path / "demo.mp4"
        media.write_bytes(b"fake")

        async def missing_exec(*args: object, **kwargs: object) -> _FakeProc:
            del args, kwargs
            raise FileNotFoundError("ffprobe")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", missing_exec)
        spec = CheckSpec(name="demo", kind="media", target="demo.mp4")
        outcome = await MediaCheckRunner().run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is False
        assert "not installed" in outcome.summary

    @pytest.mark.parametrize("raw_duration", ["0", "-1.5", "nan", "inf"])
    async def test_invalid_duration(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        raw_duration: str,
    ) -> None:
        """Rejects zero, negative, or non-finite media durations from ffprobe."""
        media = tmp_path / "demo.mp4"
        media.write_bytes(b"fake")

        async def bad_duration_exec(*args: object, **kwargs: object) -> _FakeProc:
            del args, kwargs
            payload = f'{{"format": {{"duration": "{raw_duration}"}}}}'.encode()
            return _FakeProc(payload, b"", 0)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", bad_duration_exec)
        spec = CheckSpec(name="demo", kind="media", target="demo.mp4")
        outcome = await MediaCheckRunner().run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is False
        assert "invalid duration" in outcome.summary

    async def test_invalid_json(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fails cleanly when ffprobe emits malformed JSON."""
        media = tmp_path / "demo.mp4"
        media.write_bytes(b"fake")

        async def bad_json_exec(*args: object, **kwargs: object) -> _FakeProc:
            del args, kwargs
            return _FakeProc(b"{bad", b"", 0)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", bad_json_exec)
        spec = CheckSpec(name="demo", kind="media", target="demo.mp4")
        outcome = await MediaCheckRunner().run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is False
        assert "invalid JSON" in outcome.summary


class TestBrowserCheck:
    async def test_missing_playwright(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Returns expected failure message when Playwright is not installed."""
        monkeypatch.setitem(sys.modules, "playwright.async_api", None)
        spec = CheckSpec(name="home", kind="browser", target="http://127.0.0.1:3000")
        outcome = await BrowserCheckRunner().run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is False
        assert outcome.summary == "Playwright is not installed"

    async def test_invalid_scheme(self, tmp_path: Path) -> None:
        """Rejects non-http target URLs before launching Playwright."""
        spec = CheckSpec(name="local", kind="browser", target="file:///etc/passwd")
        outcome = await BrowserCheckRunner().run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is False
        assert "http or https" in outcome.summary

    async def test_screenshot_escape(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Rejects screenshot paths that escape the outputs directory."""
        fake_mod = ModuleType("playwright.async_api")
        monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
        spec = CheckSpec.model_construct(
            name="../escape",
            kind="browser",
            target="https://example.com",
            timeout_seconds=30,
        )
        outcome = await BrowserCheckRunner().run(spec, tmp_path, tmp_path / "out")
        assert outcome.passed is False
        assert "escapes" in outcome.summary

    async def test_screenshot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Saves screenshot artifact when mocked Playwright navigates successfully."""
        seen: list[str] = []

        class _FakePage:
            async def goto(self, url: str, timeout: int) -> None:
                del timeout
                seen.append(url)

            async def screenshot(self, path: str) -> None:
                Path(path).write_bytes(b"png")

        class _FakeBrowser:
            async def new_page(self) -> _FakePage:
                return _FakePage()

            async def close(self) -> None:
                return None

        class _FakeChromium:
            def __init__(self) -> None:
                self.env: dict[str, str] | None = None

            async def launch(self, *, env: dict[str, str] | None = None) -> _FakeBrowser:
                self.env = env
                return _FakeBrowser()

        chromium = _FakeChromium()

        class _FakeContext:
            async def __aenter__(self) -> object:
                return type("_PW", (), {"chromium": chromium})()

            async def __aexit__(self, *args: object) -> None:
                del args

        monkeypatch.setenv("DB_PASSWORD", "db-dummy")
        monkeypatch.setenv("ROUTER_API_KEY", "secret-val")
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        fake_mod = ModuleType("playwright.async_api")
        fake_mod.async_playwright = lambda: _FakeContext()  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)

        out_dir = tmp_path / "out"
        spec = CheckSpec(name="home", kind="browser", target="https://example.com")
        outcome = await BrowserCheckRunner().run(spec, tmp_path, out_dir)
        assert outcome.passed is True
        assert outcome.artifact == out_dir / "home.png"
        assert (out_dir / "home.png").is_file()
        assert seen == ["https://example.com"]
        assert isinstance(chromium.env, dict)
        assert "DB_PASSWORD" not in chromium.env
        assert "ROUTER_API_KEY" not in chromium.env
        assert chromium.env.get("PATH") == "/usr/bin:/bin"


class TestRunChecks:
    async def test_dispatch(self, tmp_path: Path) -> None:
        """Dispatches each check spec to the matching runner by kind."""
        calls: list[str] = []

        class _StubRunner:
            def __init__(self, label: str) -> None:
                self._label = label

            async def run(self, spec: CheckSpec, cwd: Path, outputs_dir: Path) -> CheckOutcome:
                del cwd, outputs_dir
                calls.append(f"{self._label}:{spec.name}")
                return CheckOutcome(spec.name, spec.kind, True, "ok")

        specs = [
            CheckSpec(name="unit", kind="shell", command="true"),
            CheckSpec(name="clip", kind="media", target="clip.mp4"),
        ]
        outcomes = await run_checks(
            specs,
            tmp_path,
            tmp_path / "out",
            runners={"shell": _StubRunner("sh"), "media": _StubRunner("md")},
        )
        assert calls == ["sh:unit", "md:clip"]
        assert [o.passed for o in outcomes] == [True, True]

    async def test_shell_disabled_by_default(self, tmp_path: Path) -> None:
        """Default run_checks disables shell checks unless allow_shell is True."""
        spec = CheckSpec(name="unit", kind="shell", command="echo hi")
        outcomes = await run_checks([spec], tmp_path, tmp_path / "out")
        assert len(outcomes) == 1
        assert outcomes[0].passed is False
        assert "allow_shell" in outcomes[0].summary

    async def test_unknown_runner(self, tmp_path: Path) -> None:
        """Returns a failed outcome when no runner matches a check kind."""
        spec = CheckSpec(name="unit", kind="shell", command="true")
        outcomes = await run_checks([spec], tmp_path, tmp_path / "out", runners={})
        assert len(outcomes) == 1
        assert outcomes[0].passed is False
        assert "No runner" in outcomes[0].summary
