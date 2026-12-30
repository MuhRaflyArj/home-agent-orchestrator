"""Typed Pydantic v2 schema for unified ``settings.yaml``."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def parse_loopback_listen(address: str) -> tuple[str, int]:
    """Validate and parse a strict ``127.0.0.1:<port>`` listen address."""
    host, sep, port_str = address.strip().rpartition(":")
    if (
        not sep
        or host != "127.0.0.1"
        or not port_str.isascii()
        or not port_str.isdigit()
        or not 1 <= int(port_str) <= 65535
    ):
        raise ValueError(f"Listen address must be strictly '127.0.0.1:<port>', got {address!r}")
    return host, int(port_str)


class ModelPricing(BaseModel):
    """Per-1M-token USD pricing for optional per-task budget enforcement."""

    model_config = ConfigDict(extra="forbid")

    input_per_1m_usd: float = Field(ge=0.0)
    output_per_1m_usd: float = Field(ge=0.0)


class EndpointConfig(BaseModel):
    """Provider-agnostic OpenAI-compatible endpoint settings."""

    model_config = ConfigDict(extra="forbid")

    base_url: str
    api_key_env: str | None = None
    budget_usd_per_task: float | None = Field(default=None, gt=0.0)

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
    endpoint_path: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _validate_target(self) -> ProfileConfig:
        if (self.model is None) == (self.endpoint_path is None):
            raise ValueError("Profile must set exactly one of 'model' or 'endpoint_path'")
        if self.endpoint_path is not None and not self.endpoint_path.startswith("/"):
            raise ValueError(f"endpoint_path must start with '/', got {self.endpoint_path!r}")
        return self


class RouterSettings(BaseModel):
    """Loopback Model Router listener settings."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    listen: str = "127.0.0.1:4000"

    @field_validator("listen")
    @classmethod
    def _validate_listen(cls, value: str) -> str:
        parse_loopback_listen(value)
        return value.strip()


class ToggleConfig(BaseModel):
    """Simple enable/disable switch."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class McpAppToggleConfig(ToggleConfig):
    """App toggle with optional MCP sidecar switch."""

    mcp: bool = False


class AppsSection(BaseModel):
    """Docker application profile switches."""

    model_config = ConfigDict(extra="forbid")

    open_webui: ToggleConfig = Field(default_factory=ToggleConfig)
    searxng: ToggleConfig = Field(default_factory=ToggleConfig)
    dify: ToggleConfig = Field(default_factory=ToggleConfig)
    khoj: ToggleConfig = Field(default_factory=ToggleConfig)
    paperclip: ToggleConfig = Field(default_factory=ToggleConfig)
    penpot: McpAppToggleConfig = Field(default_factory=McpAppToggleConfig)
    firecrawl: McpAppToggleConfig = Field(default_factory=McpAppToggleConfig)
    qdrant: ToggleConfig = Field(default_factory=ToggleConfig)
    ntfy: ToggleConfig = Field(default_factory=ToggleConfig)
    observability: ToggleConfig = Field(default_factory=ToggleConfig)


class ClientsSection(BaseModel):
    """Host CLI and knowledge client switches."""

    model_config = ConfigDict(extra="forbid")

    hermes: ToggleConfig = Field(default_factory=ToggleConfig)
    opencode: ToggleConfig = Field(default_factory=ToggleConfig)
    obsidian: ToggleConfig = Field(default_factory=ToggleConfig)


class RemotionModuleConfig(ToggleConfig):
    """Remotion render worker settings."""

    worker_listen: str = "127.0.0.1:3001"
    hw_accel: bool = True
    job_retention_days: int = Field(default=7, ge=1)

    @field_validator("worker_listen")
    @classmethod
    def _validate_worker_listen(cls, value: str) -> str:
        parse_loopback_listen(value)
        return value.strip()


class ModulesSection(BaseModel):
    """Opt-in media module switches."""

    model_config = ConfigDict(extra="forbid")

    remotion: RemotionModuleConfig = Field(default_factory=RemotionModuleConfig)
    comfyui: ToggleConfig = Field(default_factory=ToggleConfig)


class SettingsConfig(BaseModel):
    """Root schema for unified ``settings.yaml``."""

    model_config = ConfigDict(extra="forbid")

    router: RouterSettings = Field(default_factory=RouterSettings)
    endpoints: dict[str, EndpointConfig] = Field(min_length=1)
    pricing: dict[str, ModelPricing] = Field(default_factory=dict)
    profiles: dict[str, ProfileConfig] = Field(min_length=1)
    apps: AppsSection = Field(default_factory=AppsSection)
    clients: ClientsSection = Field(default_factory=ClientsSection)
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
