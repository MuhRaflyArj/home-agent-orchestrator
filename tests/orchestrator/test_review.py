"""Tests for automated/human review gates and single-job runner."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from orchestrator.cli import app
from orchestrator.config import SettingsConfig
from orchestrator.queue import CheckSpec, JobStore, TaskSpec
from orchestrator.review import ReviewDecision, notify_ntfy, run_automated_review
from orchestrator.runner import execute_job
from orchestrator.workers import WorkerResult


class FakeWorker:
    def __init__(self, ok: bool = True, output: str = "done") -> None:
        self.ok = ok
        self.output = output

    async def run(self, task: TaskSpec, prompt: str, cwd: Path) -> WorkerResult:
        return WorkerResult(ok=self.ok, output=self.output)


def _settings() -> SettingsConfig:
    return SettingsConfig.model_validate(
        {
            "router": {"listen": "127.0.0.1:4000"},
            "endpoints": {"primary": {"base_url": "http://127.0.0.1:8080/v1"}},
            "profiles": {
                "code-worker": {"endpoint": "primary", "model": "qwen4-35b"},
                "supervisor": {"endpoint": "primary", "model": "muse-glimmer-30b"},
                "decision-gate": {"endpoint": "primary", "model": "onejev-9b"},
            },
            "apps": {"ntfy": True},
        }
    )


class TestAutomatedReview:
    async def test_decision_gate(self) -> None:
        """Uses HIR System One state and named questions, approving noul 0.99."""
        import json as _json

        task = TaskSpec(id="t1", title="Demo", decision_profile="decision-gate")

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/systemone"
            payload = _json.loads(request.content)
            assert isinstance(payload["questions"], dict)
            assert payload["questions"]["approved"]["type"] == "noul"
            assert "instructions" in payload["questions"]["approved"]
            assert "screen" in payload["state"]
            return httpx.Response(200, json={"answers": {"approved": {"noul": 0.99}}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            decision = await run_automated_review(
                task,
                "http://127.0.0.1:4000",
                "key",
                worker_output="ok",
                checks_summary="all pass",
                http_client=client,
            )
        assert decision.approved is True
        assert decision.source == "decision-gate"

    async def test_decision_gate_threshold(self) -> None:
        """Approves at the 0.9 threshold and sends below it to human review."""
        task = TaskSpec(id="t-thr", title="Demo", decision_profile="decision-gate")

        async def run_with(noul: float) -> ReviewDecision:
            def handler(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(200, json={"answers": {"approved": {"noul": noul}}})

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await run_automated_review(
                    task,
                    "http://127.0.0.1:4000",
                    "key",
                    worker_output="x",
                    checks_summary="y",
                    http_client=client,
                )

        ok = await run_with(0.9)
        assert ok.approved is True
        assert ok.source == "decision-gate"
        low = await run_with(0.89)
        assert low.approved is False
        assert low.source == "decision-gate"
        assert low.reason

    async def test_decision_gate_malformed(self) -> None:
        """Sends malformed System One replies to human review."""
        task = TaskSpec(id="t-mal", title="Demo", decision_profile="decision-gate")
        for body in (
            {"approved": True},
            {"answers": None},
            {"answers": {"approved": {"noul": "high"}}},
            {"answers": {"approved": {"noul": True}}},
            {"answers": {"approved": {"noul": -0.1}}},
            {"answers": {"approved": {"noul": 1.5}}},
            {"answers": {}},
        ):

            def handler(_request: httpx.Request, _body: dict[str, object] = body) -> httpx.Response:
                return httpx.Response(200, json=_body)

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                decision = await run_automated_review(
                    task,
                    "http://127.0.0.1:4000",
                    "key",
                    worker_output="x",
                    checks_summary="y",
                    http_client=client,
                )
            assert decision.approved is False
            assert decision.source == "decision-gate"

    async def test_supervisor_json(self) -> None:
        """Uses supervisor chat completion when decision_profile is None."""
        task = TaskSpec(id="t2", title="Demo", decision_profile=None)

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/chat/completions"
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": '{"approved": false, "reason": "needs test"}'}}
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            decision = await run_automated_review(
                task,
                "http://127.0.0.1:4000",
                "key",
                worker_output="partial",
                checks_summary="missing",
                http_client=client,
            )
        assert decision.approved is False
        assert decision.reason == "needs test"

    async def test_string_false_verdict(self) -> None:
        """Rejects supervisor string 'false' and legacy decision-gate {'approved': 'false'}."""
        sup_task = TaskSpec(id="s1", title="Demo", decision_profile=None)

        def sup_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": '{"approved": "false", "reason": "no"}'}}]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(sup_handler)) as client:
            decision = await run_automated_review(
                sup_task,
                "http://127.0.0.1:4000",
                "key",
                worker_output="x",
                checks_summary="y",
                http_client=client,
            )
        assert decision.approved is False

        gate_task = TaskSpec(id="g1", title="Demo", decision_profile="decision-gate")

        def gate_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"approved": "false"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(gate_handler)) as client:
            decision = await run_automated_review(
                gate_task,
                "http://127.0.0.1:4000",
                "key",
                worker_output="x",
                checks_summary="y",
                http_client=client,
            )
        assert decision.approved is False
        assert decision.source == "decision-gate"
        assert "malformed" in decision.reason

    async def test_invalid_json_response(self) -> None:
        """Returns rejected decision when review endpoint returns invalid JSON."""
        task = TaskSpec(id="j1", title="Demo", decision_profile="decision-gate")

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="not-json")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            decision = await run_automated_review(
                task,
                "http://127.0.0.1:4000",
                "key",
                worker_output="x",
                checks_summary="y",
                http_client=client,
            )
        assert decision.approved is False
        assert "invalid JSON" in decision.reason

    async def test_ntfy_post(self) -> None:
        """Posts approval alert to ntfy with Bearer token when configured."""
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers.get("authorization", "")
            seen["title"] = request.headers.get("title", "")
            return httpx.Response(200)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            ok = await notify_ntfy(
                "http://127.0.0.1:8090/hao",
                "Approval",
                "Waiting",
                token="ntfy-tok",
                http_client=client,
            )
        assert ok is True
        assert seen["auth"] == "Bearer ntfy-tok"


class TestJobRunner:
    async def test_happy_path(self, tmp_path: Path) -> None:
        """Runs worker, shell check, review, and writes status.json and report.md."""
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        task = TaskSpec(
            id="demo",
            title="Demo",
            checks=[CheckSpec(name="echo", kind="shell", command="echo ok")],
        )
        job = store.enqueue(task, job_id="j1")

        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"answers": {"approved": {"noul": 0.99}}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await execute_job(
                store,
                task,
                job.job_id,
                prompt="do it",
                settings=_settings(),
                router_key="key",
                worker=FakeWorker(),
                http_client=client,
            )
        assert result.status == "completed"
        assert (store.job_dir("j1") / "status.json").is_file()
        assert (store.job_dir("j1") / "report.md").is_file()

    async def test_human_gate(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stops in waiting_review when require_human_approval is enabled."""
        monkeypatch.setenv("NTFY_URL", "http://127.0.0.1:8090/hao")
        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        task = TaskSpec(id="gate", title="Gate", require_human_approval=True)
        job = store.enqueue(task, job_id="j2")
        notified: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            notified.append(str(request.url))
            return httpx.Response(200)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await execute_job(
                store,
                task,
                job.job_id,
                prompt="review me",
                settings=_settings(),
                router_key="key",
                worker=FakeWorker(),
                http_client=client,
            )
        assert result.status == "waiting_review"
        assert notified == ["http://127.0.0.1:8090/hao"]

    async def test_exception_marks_failed(self, tmp_path: Path) -> None:
        """Marks job failed and writes artifacts when an unexpected error is raised."""

        class _BoomWorker:
            async def run(self, task: TaskSpec, prompt: str, cwd: Path) -> WorkerResult:
                del task, prompt, cwd
                raise RuntimeError("boom")

        store = JobStore(tmp_path / "hao.db", tmp_path / "jobs")
        task = TaskSpec(id="boom", title="Boom")
        job = store.enqueue(task, job_id="j3")

        result = await execute_job(
            store,
            task,
            job.job_id,
            prompt="crash",
            settings=_settings(),
            router_key="key",
            worker=_BoomWorker(),
        )
        assert result.status == "failed"
        assert result.error == "RuntimeError: boom"
        assert (store.job_dir("j3") / "report.md").is_file()

    def test_prompt_file_escape(self, tmp_path: Path) -> None:
        """Rejects task prompt_file paths escaping the task directory in hao run."""
        settings = tmp_path / "settings.yaml"
        settings.write_text(
            "router:\n  listen: 127.0.0.1:4000\n"
            "endpoints:\n  primary:\n    base_url: http://127.0.0.1:8080/v1\n"
            "profiles:\n  supervisor:\n    endpoint: primary\n    model: m\n",
            encoding="utf-8",
        )
        task_dir = tmp_path / "task"
        task_dir.mkdir()
        task_file = task_dir / "task.yaml"
        task_file.write_text(
            "id: esc\ntitle: Escape\nprompt_file: ../secret.txt\n",
            encoding="utf-8",
        )
        (tmp_path / "secret.txt").write_text("top-secret", encoding="utf-8")

        res = CliRunner().invoke(app, ["run", str(task_file), "--settings", str(settings)])
        assert res.exit_code == 1
        assert "escapes task directory" in res.output
