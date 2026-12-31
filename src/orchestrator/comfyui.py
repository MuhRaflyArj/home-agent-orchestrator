"""ComfyUI workflow loader, manifest validator, API client, and CLI checks."""

from __future__ import annotations

import argparse
import copy
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import yaml
from dotenv import dotenv_values

from orchestrator.config import SettingsConfig, load_settings, parse_loopback_listen

REPO_ROOT = Path(__file__).resolve().parents[2]
COMFYUI_DIR = REPO_ROOT / "modules" / "comfyui"
WORKFLOWS_DIR = COMFYUI_DIR / "workflows"
MANIFEST_PATH = COMFYUI_DIR / "custom_nodes.yaml"
_OUTPUT_KEYS = ("images", "audio", "gifs", "videos")


@dataclass(frozen=True)
class ComfyOutput:
    """Reference to an output artifact reported by ComfyUI history."""

    filename: str
    subfolder: str = ""
    output_type: str = "output"


@dataclass(frozen=True)
class ComfyResult:
    """Completed workflow execution metadata and optional saved local files."""

    prompt_id: str
    outputs: list[ComfyOutput]
    saved_files: list[Path]


def _validate_loopback_http_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port is None:
        raise ValueError(f"Router URL must be strictly http://127.0.0.1:<port>, got {url!r}")
    parse_loopback_listen(f"{parsed.hostname}:{parsed.port}")
    return f"http://{parsed.hostname}:{parsed.port}"


def list_workflows(workflows_dir: Path = WORKFLOWS_DIR) -> list[str]:
    """Return sorted relative POSIX paths for bundled ComfyUI workflow JSON files."""
    if not workflows_dir.is_dir():
        return []
    return sorted(
        path.relative_to(workflows_dir).as_posix()
        for path in workflows_dir.rglob("*.json")
        if path.is_file()
    )


def load_workflow(
    workflow_ref: str | Path,
    *,
    workflows_dir: Path = WORKFLOWS_DIR,
) -> dict[str, Any]:
    """Load and validate a ComfyUI API workflow JSON by name or explicit path."""
    if isinstance(workflow_ref, Path) and workflow_ref.is_file():
        target = workflow_ref
    else:
        raw_str = str(workflow_ref)
        candidate_direct = Path(raw_str)
        if candidate_direct.is_absolute() and candidate_direct.is_file():
            target = candidate_direct
        else:
            root = workflows_dir.resolve()
            resolved = (root / raw_str).resolve()
            if not resolved.is_relative_to(root):
                raise ValueError(f"Workflow path escapes workflows directory: {raw_str!r}")
            target = resolved

    if not target.is_file():
        raise FileNotFoundError(f"Workflow file not found: {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data:
        raise ValueError(f"Workflow must be a non-empty JSON object: {target}")
    for node_id, node in data.items():
        if (
            not isinstance(node, dict)
            or not isinstance(node.get("class_type"), str)
            or not node["class_type"].strip()
            or not isinstance(node.get("inputs"), dict)
        ):
            raise ValueError(f"Invalid ComfyUI node {node_id!r} in {target}")
    return data


def apply_workflow_overrides(
    workflow: dict[str, Any],
    *,
    prompt: str | None = None,
    negative_prompt: str | None = None,
    seed: int | None = None,
    steps: int | None = None,
    width: int | None = None,
    height: int | None = None,
) -> dict[str, Any]:
    """Return a deep copy of workflow with prompt, sampler, and dimension overrides applied."""
    updated: dict[str, Any] = copy.deepcopy(workflow)
    for node in updated.values():
        if not isinstance(node, dict):
            continue
        cls = str(node.get("class_type") or "")
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        meta = node.get("_meta")
        title = str(meta.get("title") or "").lower() if isinstance(meta, dict) else ""

        if cls == "CLIPTextEncode":
            if "negative" in title:
                if negative_prompt is not None:
                    inputs["text"] = negative_prompt
            elif prompt is not None:
                inputs["text"] = prompt
        if cls == "KSampler":
            if seed is not None:
                inputs["seed"] = seed
            if steps is not None:
                inputs["steps"] = steps
        if "width" in inputs and width is not None:
            inputs["width"] = width
        if "height" in inputs and height is not None:
            inputs["height"] = height
    return updated


def load_custom_nodes_manifest(manifest_path: Path = MANIFEST_PATH) -> dict[str, Any]:
    """Load and validate the pinned ComfyUI and custom-nodes YAML manifest."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Custom nodes manifest not found: {manifest_path}")
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Custom nodes manifest must be a YAML mapping")

    comfy = data.get("comfyui")
    if (
        not isinstance(comfy, dict)
        or not isinstance(comfy.get("repo"), str)
        or not comfy["repo"].strip()
        or not isinstance(comfy.get("ref"), str)
        or not comfy["ref"].strip()
    ):
        raise ValueError("Manifest 'comfyui' section must define non-empty 'repo' and 'ref'")

    nodes = data.get("nodes")
    if not isinstance(nodes, list):
        raise ValueError("Manifest 'nodes' section must be a list")
    for idx, node in enumerate(nodes):
        if not isinstance(node, dict):
            raise ValueError(f"Manifest node at index {idx} must be a mapping")
        name = node.get("name")
        repo = node.get("repo")
        ref = node.get("ref")
        if (
            not isinstance(name, str)
            or not name.strip()
            or "/" in name
            or "\\" in name
            or ".." in name
        ):
            raise ValueError(f"Invalid manifest node name at index {idx}: {name!r}")
        if not isinstance(repo, str) or not repo.strip():
            raise ValueError(f"Manifest node {name!r} must define a non-empty 'repo'")
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError(f"Manifest node {name!r} must define a non-empty pinned 'ref'")
    return data


def check_static(
    *,
    manifest_path: Path = MANIFEST_PATH,
    workflows_dir: Path = WORKFLOWS_DIR,
) -> list[str]:
    """Validate manifest and verify audio, image, and video workflow JSONs exist."""
    manifest = load_custom_nodes_manifest(manifest_path)
    workflows = list_workflows(workflows_dir)
    if not workflows:
        raise ValueError(f"No ComfyUI workflow JSON files found under {workflows_dir}")
    for wf in workflows:
        load_workflow(wf, workflows_dir=workflows_dir)
    categories = {wf.split("/", 1)[0] for wf in workflows if "/" in wf}
    missing = sorted({"audio", "image", "video"} - categories)
    if missing:
        raise ValueError(f"Missing ComfyUI workflow categories: {', '.join(missing)}")
    return [
        f"PASS: manifest {manifest_path.name} ({len(manifest['nodes'])} pinned nodes)",
        f"PASS: {len(workflows)} workflows valid ({', '.join(workflows)})",
    ]


def _history_failure(entry: dict[str, Any], prompt_id: str) -> str | None:
    """Return the original execution failure from a history entry, if any."""
    status = entry.get("status")
    if not isinstance(status, dict):
        return None
    messages = status.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, (list, tuple)) or len(message) < 2:
                continue
            event_type, data = message[0], message[1]
            if event_type not in ("execution_error", "execution_interrupted"):
                continue
            if isinstance(data, dict):
                detail = data.get("exception_message") or data.get("message")
                if isinstance(detail, str) and detail:
                    return f"ComfyUI execution failed for {prompt_id}: {detail}"
                node_parts = [
                    f"{key}={data[key]}"
                    for key in ("node_id", "node_type")
                    if not isinstance(data.get(key), bool)
                    and isinstance(data.get(key), (str, int))
                    and str(data[key])
                ]
                if node_parts:
                    return (
                        f"ComfyUI execution failed for {prompt_id} "
                        f"({event_type}: {', '.join(node_parts)})"
                    )
            return f"ComfyUI execution failed for {prompt_id} ({event_type})"
    status_str = status.get("status_str")
    if isinstance(status_str, str) and status_str.lower() in {
        "error",
        "failed",
        "cancelled",
        "canceled",
        "interrupted",
    }:
        return f"ComfyUI execution failed for {prompt_id} with status {status_str}"
    return None


class ComfyUIClient:
    """Thin HTTP client for ComfyUI via the loopback router or a direct endpoint."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        client: httpx.Client | None = None,
        timeout: float = 120.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip() if api_key else None
        self._client = client
        self.timeout = timeout

    @classmethod
    def from_settings(
        cls,
        settings: SettingsConfig,
        *,
        router_url: str | None = None,
        api_key: str | None = None,
        direct: bool = False,
        client: httpx.Client | None = None,
    ) -> ComfyUIClient:
        """Build a client targeting the loopback Model Router or direct ComfyUI endpoint."""
        if direct:
            profile = settings.profiles.get("comfyui")
            if profile is None or not profile.path:
                raise ValueError("settings.profiles['comfyui'] must define a 'path'")
            endpoint = settings.endpoints[profile.endpoint]
            root = endpoint.base_url.rstrip("/").removesuffix("/v1")
            resolved_key = api_key
            if resolved_key is None and endpoint.api_key_env:
                resolved_key = os.environ.get(endpoint.api_key_env)
            return cls(f"{root}{profile.path}", api_key=resolved_key, client=client)

        target_router = _validate_loopback_http_url(
            router_url or f"http://{settings.router.listen}"
        )
        resolved_key = api_key if api_key is not None else os.environ.get("ROUTER_API_KEY")
        return cls(f"{target_router}/upstream/comfyui", api_key=resolved_key, client=client)

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers: dict[str, str] = dict(kwargs.pop("headers", {}))
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        owns_client = self._client is None
        http = self._client if self._client is not None else httpx.Client(timeout=self.timeout)
        try:
            resp = http.request(method, f"{self.base_url}{path}", headers=headers, **kwargs)
        finally:
            if owns_client:
                http.close()
        resp.raise_for_status()
        return resp

    def system_stats(self) -> dict[str, Any]:
        """Fetch ComfyUI /system_stats and verify the response payload."""
        data = self._request("GET", "/system_stats").json()
        if not isinstance(data, dict) or "system" not in data:
            raise ValueError("Unexpected ComfyUI /system_stats response")
        return data

    def submit_workflow(self, workflow: dict[str, Any], *, client_id: str | None = None) -> str:
        """Submit an API workflow JSON to /prompt and return its prompt_id."""
        body: dict[str, Any] = {"prompt": workflow}
        if client_id:
            body["client_id"] = client_id
        data = self._request("POST", "/prompt", json=body).json()
        prompt_id = data.get("prompt_id") if isinstance(data, dict) else None
        if not isinstance(prompt_id, str) or not prompt_id:
            raise ValueError("ComfyUI /prompt response missing prompt_id")
        return prompt_id

    def get_history(self, prompt_id: str) -> dict[str, Any]:
        """Fetch execution history for a submitted prompt_id."""
        if not prompt_id or any(ch in prompt_id for ch in ("/", "\\", "..")):
            raise ValueError(f"Invalid prompt_id: {prompt_id!r}")
        data = self._request("GET", f"/history/{prompt_id}").json()
        if not isinstance(data, dict):
            raise ValueError("ComfyUI /history response must be a JSON object")
        return data

    def wait_for_outputs(
        self,
        prompt_id: str,
        *,
        poll_interval: float = 0.5,
        timeout: float = 300.0,
    ) -> list[ComfyOutput]:
        """Poll ComfyUI history until outputs appear or timeout expires."""
        deadline = time.monotonic() + timeout
        while True:
            history = self.get_history(prompt_id)
            entry = history.get(prompt_id)
            if isinstance(entry, dict):
                failure = _history_failure(entry, prompt_id)
                if failure is not None:
                    raise RuntimeError(failure)
            if isinstance(entry, dict) and isinstance(entry.get("outputs"), dict):
                outputs: list[ComfyOutput] = []
                for node_out in entry["outputs"].values():
                    if not isinstance(node_out, dict):
                        continue
                    for key in _OUTPUT_KEYS:
                        items = node_out.get(key)
                        if not isinstance(items, list):
                            continue
                        for item in items:
                            if isinstance(item, dict) and isinstance(item.get("filename"), str):
                                outputs.append(
                                    ComfyOutput(
                                        filename=item["filename"],
                                        subfolder=str(item.get("subfolder") or ""),
                                        output_type=str(item.get("type") or "output"),
                                    )
                                )
                if outputs:
                    return outputs
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for ComfyUI outputs ({prompt_id})")
            if poll_interval > 0:
                time.sleep(poll_interval)

    def download_output(self, output: ComfyOutput) -> bytes:
        """Download a generated output artifact from ComfyUI /view."""
        resp = self._request(
            "GET",
            "/view",
            params={
                "filename": output.filename,
                "subfolder": output.subfolder,
                "type": output.output_type,
            },
        )
        return resp.content

    def run_workflow(
        self,
        workflow: dict[str, Any],
        *,
        output_dir: Path | None = None,
        poll_interval: float = 0.5,
        timeout: float = 300.0,
    ) -> ComfyResult:
        """Submit a workflow, wait for outputs, and optionally save files into output_dir."""
        prompt_id = self.submit_workflow(workflow)
        outputs = self.wait_for_outputs(prompt_id, poll_interval=poll_interval, timeout=timeout)
        saved: list[Path] = []
        if output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)
            for out in outputs:
                dest = output_dir / Path(out.filename).name
                dest.write_bytes(self.download_output(out))
                saved.append(dest)
        return ComfyResult(prompt_id=prompt_id, outputs=outputs, saved_files=saved)


def check_live(
    router_url: str,
    env_file: Path,
    settings_path: Path,
    *,
    client: httpx.Client | None = None,
) -> list[str]:
    """Verify unauthenticated 401 and authenticated /upstream/comfyui/system_stats."""
    checked_url = _validate_loopback_http_url(router_url)
    settings_cfg = load_settings(settings_path)
    env_map: dict[str, str] = {}
    if env_file.is_file():
        for key, value in dotenv_values(env_file).items():
            if value is not None:
                env_map[key] = value
    env_map.update(os.environ)
    api_key = env_map.get("ROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing required secret environment variable: ROUTER_API_KEY")

    owns_client = client is None
    http = client if client is not None else httpx.Client(timeout=30.0)
    try:
        unauth = http.get(f"{checked_url}/upstream/comfyui/system_stats")
        if unauth.status_code != 401:
            raise RuntimeError(
                f"Unauthenticated ComfyUI check returned {unauth.status_code}, expected 401"
            )
        comfy = ComfyUIClient.from_settings(
            settings_cfg,
            router_url=checked_url,
            api_key=api_key,
            client=http,
        )
        comfy.system_stats()
    finally:
        if owns_client:
            http.close()
    return [
        "PASS: GET /upstream/comfyui/system_stats (no auth) -> 401",
        "PASS: GET /upstream/comfyui/system_stats (auth) -> 200",
    ]


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for checking ComfyUI manifest, workflows, and optional live endpoint."""
    parser = argparse.ArgumentParser(description="Validate ComfyUI manifest and workflows.")
    sub = parser.add_subparsers(dest="command", required=True)

    check_p = sub.add_parser("check", help="Validate ComfyUI manifest, workflows, and router.")
    check_p.add_argument("--settings", type=Path, default=None)
    check_p.add_argument("--env-file", type=Path, default=REPO_ROOT / ".env")
    check_p.add_argument("--router-url", default="http://127.0.0.1:4000")
    check_p.add_argument("--live", action="store_true")

    args = parser.parse_args(argv)
    if args.settings is None:
        local = REPO_ROOT / "settings.yaml"
        settings_path = local if local.is_file() else REPO_ROOT / "settings.example.yaml"
    else:
        settings_path = args.settings

    try:
        lines = check_static()
        if args.live:
            lines.extend(check_live(args.router_url, args.env_file, settings_path))
    except (FileNotFoundError, RuntimeError, ValueError, OSError, httpx.HTTPError) as exc:
        print(f"[comfyui] ERROR: {exc}")
        return 1

    for line in lines:
        print(f"[comfyui] {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
