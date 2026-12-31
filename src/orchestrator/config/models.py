"""Minimal Pydantic v2 schema for unified ``settings.yaml``."""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def parse_loopback_listen(address: str) -> tuple[str, int]:
    """Validate and parse a strict ``127.0.0.1:<port>`` listen address."""
    host, sep, port_str = address.strip().rpartition(":")
    if not sep or host != "127.0.0.1" or not port_str.isdigit() or not 1 <= int(port_str) <= 65535:
        raise ValueError(f"Listen address must be strictly '127.0.0.1:<port>', got {address!r}")
    return host, int(port_str)


def validate_loopback_url(url: str, *, keep_path: bool = False) -> str:
    """Validate a local service URL and return a normalized loopback origin.

    Only ``http://127.0.0.1:<port>`` is accepted (no https, credentials,
    other hosts, or missing/out-of-range ports). By default the path,
    query, and fragment are discarded so callers can safely append their
    own absolute paths. Pass ``keep_path=True`` only when the caller
    preserves a service prefix and appends after it (checks_providers
    and review); the path is then kept with its trailing slash removed
    while query and fragment are still dropped. Docker ingress URLs
    that may be remote hosts are validated separately in
    ``orchestrator.apps.validate_router_docker_url``.
    """
    cleaned = url.strip()
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError:
        raise ValueError(f"URL must be strictly http://127.0.0.1:<port>, got {url!r}") from None
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or port is None
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError(f"URL must be strictly http://127.0.0.1:<port>, got {url!r}")
    try:
        parse_loopback_listen(f"{parsed.hostname}:{port}")
    except ValueError:
        raise ValueError(f"URL must be strictly http://127.0.0.1:<port>, got {url!r}") from None
    origin = f"http://{parsed.hostname}:{port}"
    if keep_path and parsed.path not in ("", "/"):
        return f"{origin}{parsed.path.rstrip('/')}"
    return origin


class RouterSettings(BaseModel):
    """Loopback Model Router listener settings."""

    model_config = ConfigDict(extra="forbid")

    listen: str = "127.0.0.1:4000"

    @field_validator("listen")
    @classmethod
    def _validate_listen(cls, value: str) -> str:
        parse_loopback_listen(value)
        return value.strip()


class EndpointConfig(BaseModel):
    """Provider-agnostic OpenAI-compatible endpoint settings."""

    model_config = ConfigDict(extra="forbid")

    base_url: str
    api_key_env: str | None = None

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
            raise ValueError(f"base_url must start with http:// or https://, got {value!r}")
        return cleaned


class ProfileConfig(BaseModel):
    """Logical alias routing to a concrete endpoint model or passthrough path."""

    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(min_length=1)
    model: str | None = Field(default=None, min_length=1)
    path: str | None = Field(default=None, min_length=1)
    kind: Literal["image"] | None = None
    lora_dir: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _validate_target(self) -> ProfileConfig:
        if (self.model is None) == (self.path is None):
            raise ValueError("Profile must set exactly one of 'model' or 'path'")
        if self.path is not None and not self.path.startswith("/"):
            raise ValueError(f"path must start with '/', got {self.path!r}")
        if self.kind == "image" and self.model is None:
            raise ValueError("kind='image' requires 'model'")
        if self.lora_dir is not None:
            if self.kind != "image":
                raise ValueError("lora_dir requires kind='image'")
            if "\x00" in self.lora_dir:
                raise ValueError("lora_dir must not contain null bytes")
        if (
            self.kind == "image"
            and self.model is not None
            and (
                self.model in {".", ".."}
                or any(ch in self.model for ch in ("/", "\\", "?", "#", "%"))
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in self.model)
            )
        ):
            raise ValueError(f"Invalid image model identifier: {self.model!r}")
        return self


class ToggleConfig(BaseModel):
    """Simple enable/disable switch."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class RemotionModuleConfig(BaseModel):
    """Remotion render worker settings."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    listen: str = "127.0.0.1:3001"
    hw_accel: bool = True
    job_retention_days: int = Field(default=7, ge=1)

    @field_validator("listen")
    @classmethod
    def _validate_listen(cls, value: str) -> str:
        parse_loopback_listen(value)
        return value.strip()


class ModulesSection(BaseModel):
    """Opt-in media module switches."""

    model_config = ConfigDict(extra="forbid")

    remotion: RemotionModuleConfig = Field(default_factory=RemotionModuleConfig)
    comfyui: ToggleConfig = Field(default_factory=ToggleConfig)


class SettingsConfig(BaseModel):
    """Root schema for ``settings.yaml``."""

    model_config = ConfigDict(extra="forbid")

    router: RouterSettings = Field(default_factory=RouterSettings)
    endpoints: dict[str, EndpointConfig] = Field(min_length=1)
    profiles: dict[str, ProfileConfig] = Field(min_length=1)
    apps: dict[str, bool] = Field(default_factory=dict)
    clients: dict[str, bool] = Field(default_factory=dict)
    modules: ModulesSection = Field(default_factory=ModulesSection)

    @model_validator(mode="after")
    def _validate_profile_endpoints(self) -> SettingsConfig:
        unknown = [
            f"{profile_name} -> {profile.endpoint}"
            for profile_name, profile in self.profiles.items()
            if profile.endpoint not in self.endpoints
        ]
        if unknown:
            raise ValueError(f"Profiles reference unknown endpoints: {', '.join(unknown)}")
        return self
