"""FastAPI composition root for the loopback Model Router."""

from __future__ import annotations

import hmac
import json
import math
import os
import posixpath
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse

from orchestrator.config.models import ProfileConfig, SettingsConfig
from router.client import ProxyResponse, RouterClient

SD_UI_PATH = Path(__file__).with_name("sd_ui.html")
_LORA_EXTENSIONS = frozenset({".safetensors", ".gguf", ".ckpt", ".pt"})
_SD_UI_CSP = (
    "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self';"
)


def _to_response(proxy_resp: ProxyResponse) -> Response:
    return Response(
        content=proxy_resp.content,
        status_code=proxy_resp.status_code,
        media_type=proxy_resp.media_type,
    )


def _reject_query_params(request: Request) -> None:
    raw_path = request.scope.get("raw_path", b"")
    if request.url.query or b"?" in raw_path:
        raise HTTPException(
            status_code=400,
            detail="URL query parameters are not allowed on this endpoint",
        )


async def _parse_json_object(request: Request, *, allow_empty: bool = False) -> dict[str, Any]:
    raw = await request.body()
    if allow_empty and not raw.strip():
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON request body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    return payload


def _validate_model_segment(model: str) -> str:
    if (
        not model
        or model in {".", ".."}
        or any(ch in model for ch in ("/", "\\", "?", "#", "%"))
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in model)
    ):
        raise HTTPException(status_code=400, detail="Invalid image model identifier")
    return model


def _scan_lora_dir(lora_dir: str | None) -> list[dict[str, str]]:
    if not lora_dir:
        return []
    root = Path(lora_dir).expanduser().resolve()
    if not root.is_dir():
        return []
    found: dict[str, dict[str, str]] = {}
    for entry in root.rglob("*"):
        if not entry.is_file() or entry.suffix.lower() not in _LORA_EXTENSIONS:
            continue
        resolved = entry.resolve()
        if not resolved.is_relative_to(root):
            continue
        rel = resolved.relative_to(root).as_posix()
        found[rel] = {"name": rel, "path": rel}
    return [found[key] for key in sorted(found)]


def _validate_loras(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="lora must be a list of objects")
    validated: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise HTTPException(status_code=400, detail="Each lora entry must be an object")
        path = item.get("path")
        if (
            not isinstance(path, str)
            or not path
            or path.startswith("/")
            or any(ch in path for ch in ("\\", "?", "#"))
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
            or any(seg in {"", ".", ".."} for seg in path.split("/"))
        ):
            raise HTTPException(status_code=400, detail="Invalid lora path")
        mult = item.get("multiplier", 1.0)
        if isinstance(mult, bool) or not isinstance(mult, int | float) or not math.isfinite(mult):
            raise HTTPException(status_code=400, detail="lora multiplier must be a finite number")
        high_noise = item.get("is_high_noise", False)
        if not isinstance(high_noise, bool):
            raise HTTPException(status_code=400, detail="lora is_high_noise must be a boolean")
        validated.append(
            {
                "path": path,
                "multiplier": float(mult),
                "is_high_noise": high_noise,
            }
        )
    return validated


def _prepare_image_payload(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    raw_model = payload.get("model")
    if raw_model is not None and not isinstance(raw_model, str):
        raise HTTPException(status_code=400, detail="model must be a string")
    profile_name = raw_model or "image"

    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise HTTPException(status_code=400, detail="prompt must be a non-empty string")

    forward = {k: v for k, v in payload.items() if k != "model"}
    if "lora" in forward:
        if forward["lora"] is None:
            forward.pop("lora")
        else:
            forward["lora"] = _validate_loras(forward["lora"])
    return profile_name, forward


def create_app(
    settings: SettingsConfig,
    http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    """Create the loopback Model Router FastAPI application."""
    owns_client = http_client is None
    client = http_client if http_client is not None else httpx.AsyncClient(timeout=600.0)
    clients = {
        name: RouterClient(
            cfg,
            os.environ.get(cfg.api_key_env) if cfg.api_key_env else None,
            client,
        )
        for name, cfg in settings.endpoints.items()
    }

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_client:
                await client.aclose()

    app = FastAPI(
        title="home-agent-orchestrator Model Router",
        version="0.1.0",
        lifespan=lifespan,
    )

    def require_auth(request: Request) -> None:
        expected = os.environ.get("ROUTER_API_KEY", "").strip()
        if not expected:
            raise HTTPException(status_code=503, detail="ROUTER_API_KEY is not configured")
        auth_header = request.headers.get("authorization", "")
        scheme, sep, token = auth_header.partition(" ")
        if not sep or scheme.lower() != "bearer" or not token:
            raise HTTPException(status_code=401, detail="Missing or invalid Bearer token")
        if not hmac.compare_digest(token.strip().encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(status_code=401, detail="Invalid Bearer token")

    def resolve(profile_name: str) -> tuple[ProfileConfig, RouterClient]:
        profile = settings.profiles.get(profile_name)
        if profile is None:
            raise HTTPException(status_code=404, detail=f"Unknown profile: {profile_name!r}")
        return profile, clients[profile.endpoint]

    async def forward_json(
        request: Request,
        path: str,
        default_profile: str,
        *,
        allow_stream: bool = False,
    ) -> Response:
        try:
            payload = await request.json()
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON request body") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object")
        profile_name = str(payload.get("model") or default_profile)
        profile, upstream = resolve(profile_name)
        model = profile.model or profile_name
        try:
            if allow_stream and payload.get("stream"):
                stream = await upstream.stream_json(path, payload, model=model)
                return StreamingResponse(
                    stream.chunks,
                    status_code=stream.status_code,
                    media_type=stream.media_type,
                )
            resp = await upstream.post_json(path, payload, model=model)
            return _to_response(resp)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "endpoints": sorted(settings.endpoints.keys()),
            "profiles": sorted(settings.profiles.keys()),
        }

    @app.get("/v1/models", dependencies=[Depends(require_auth)])
    async def list_models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [
                {"id": name, "object": "model", "owned_by": profile.endpoint}
                for name, profile in settings.profiles.items()
            ],
        }

    @app.post("/v1/chat/completions", dependencies=[Depends(require_auth)])
    async def chat_completions(request: Request) -> Response:
        return await forward_json(
            request,
            "/v1/chat/completions",
            "chat-default",
            allow_stream=True,
        )

    @app.post("/v1/embeddings", dependencies=[Depends(require_auth)])
    async def embeddings(request: Request) -> Response:
        return await forward_json(request, "/v1/embeddings", "embeddings")

    @app.post("/v1/rerank", dependencies=[Depends(require_auth)])
    async def rerank(request: Request) -> Response:
        return await forward_json(request, "/v1/rerank", "rerank")

    @app.post("/v1/systemone", dependencies=[Depends(require_auth)])
    async def systemone(request: Request) -> Response:
        return await forward_json(request, "/v1/systemone", "decision-gate")

    @app.post("/v1/audio/speech", dependencies=[Depends(require_auth)])
    async def audio_speech(request: Request) -> Response:
        return await forward_json(request, "/v1/audio/speech", "tts")

    @app.post("/v1/audio/transcriptions", dependencies=[Depends(require_auth)])
    async def audio_transcriptions(
        request: Request,
        file: UploadFile = File(...),  # noqa: B008
    ) -> Response:
        form = await request.form()
        form_data = {k: str(v) for k, v in form.items() if k != "file"}
        profile_name = form_data.get("model") or "stt"
        profile, upstream = resolve(profile_name)
        file_bytes = await file.read()
        file_field = (
            file.filename or "audio.wav",
            file_bytes,
            file.content_type or "application/octet-stream",
        )
        try:
            resp = await upstream.post_multipart(
                "/v1/audio/transcriptions",
                form_data,
                file_field,
                model=profile.model or profile_name,
            )
            return _to_response(resp)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    def resolve_image_profile(profile_name: str) -> tuple[ProfileConfig, RouterClient]:
        profile = settings.profiles.get(profile_name)
        if profile is None or profile.kind != "image" or profile.model is None:
            raise HTTPException(
                status_code=404,
                detail=f"Unknown image profile: {profile_name!r}",
            )
        _validate_model_segment(profile.model)
        return profile, clients[profile.endpoint]

    @app.get("/sd", response_class=HTMLResponse)
    async def sd_studio_ui() -> HTMLResponse:
        return HTMLResponse(
            SD_UI_PATH.read_text(encoding="utf-8"),
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": _SD_UI_CSP,
            },
        )

    @app.post("/v1/images/generations", dependencies=[Depends(require_auth)])
    async def images_generations(request: Request) -> Response:
        return await forward_json(request, "/v1/images/generations", "image")

    @app.post("/v1/images/models", dependencies=[Depends(require_auth)])
    async def images_models(request: Request) -> dict[str, Any]:
        _reject_query_params(request)
        await _parse_json_object(request, allow_empty=True)
        return {
            "object": "list",
            "data": [
                {
                    "id": name,
                    "endpoint": profile.endpoint,
                    "model": profile.model,
                    "has_lora_dir": bool(profile.lora_dir),
                }
                for name, profile in settings.profiles.items()
                if profile.kind == "image" and profile.model is not None
            ],
        }

    @app.post("/v1/images/loras", dependencies=[Depends(require_auth)])
    async def images_loras(request: Request) -> dict[str, Any]:
        _reject_query_params(request)
        payload = await _parse_json_object(request, allow_empty=True)
        raw_model = payload.get("model")
        if raw_model is not None and not isinstance(raw_model, str):
            raise HTTPException(status_code=400, detail="model must be a string")
        profile_name = raw_model or "image"
        profile, _upstream = resolve_image_profile(profile_name)
        return {
            "model": profile_name,
            "loras": _scan_lora_dir(profile.lora_dir),
        }

    @app.post("/v1/images/txt2img", dependencies=[Depends(require_auth)])
    async def images_txt2img(request: Request) -> Response:
        _reject_query_params(request)
        payload = await _parse_json_object(request)
        profile_name, forward = _prepare_image_payload(payload)
        profile, upstream = resolve_image_profile(profile_name)
        try:
            resp = await upstream.post_root_json(
                f"/upstream/{profile.model}/sdapi/v1/txt2img",
                forward,
            )
            return _to_response(resp)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/v1/images/img2img", dependencies=[Depends(require_auth)])
    async def images_img2img(request: Request) -> Response:
        _reject_query_params(request)
        payload = await _parse_json_object(request)
        profile_name, forward = _prepare_image_payload(payload)
        init_images = forward.get("init_images")
        if (
            not isinstance(init_images, list)
            or not init_images
            or not all(isinstance(item, str) and item.strip() for item in init_images)
        ):
            raise HTTPException(
                status_code=400,
                detail="init_images must be a non-empty list of strings",
            )
        if (
            "mask" in forward
            and forward["mask"] is not None
            and not isinstance(forward["mask"], str)
        ):
            raise HTTPException(status_code=400, detail="mask must be a string")
        if "denoising_strength" in forward and forward["denoising_strength"] is not None:
            strength = forward["denoising_strength"]
            if (
                isinstance(strength, bool)
                or not isinstance(strength, int | float)
                or not math.isfinite(strength)
                or not 0.0 <= float(strength) <= 1.0
            ):
                raise HTTPException(
                    status_code=400,
                    detail="denoising_strength must be a number between 0 and 1",
                )
        profile, upstream = resolve_image_profile(profile_name)
        try:
            resp = await upstream.post_root_json(
                f"/upstream/{profile.model}/sdapi/v1/img2img",
                forward,
            )
            return _to_response(resp)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.api_route(
        "/upstream/comfyui/{path:path}",
        methods=["GET", "POST", "PUT", "DELETE"],
        dependencies=[Depends(require_auth)],
    )
    async def comfyui_passthrough(path: str, request: Request) -> Response:
        segments = path.replace("\\", "/").split("/")
        if (
            ".." in segments
            or any(ch in path for ch in ("\\", "?", "#"))
            or any(ord(ch) < 32 for ch in path)
        ):
            raise HTTPException(status_code=400, detail="Invalid ComfyUI path")
        profile, upstream = resolve("comfyui")
        prefix = (profile.path or "/upstream/comfyui").rstrip("/")
        target_path = f"{prefix}/{path.lstrip('/')}" if path else prefix
        normalized = posixpath.normpath(target_path)
        if normalized != prefix and not normalized.startswith(f"{prefix}/"):
            raise HTTPException(status_code=400, detail="Invalid ComfyUI path")
        body = await request.body()
        try:
            resp = await upstream.passthrough(
                request.method,
                normalized,
                request.url.query,
                request.headers,
                body,
            )
            return _to_response(resp)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    return app
