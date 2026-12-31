"""Minimal Pydantic v2 schemas for task.yaml and queue.yaml plus job records."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

JobStatus = Literal["queued", "running", "waiting_review", "completed", "failed", "blocked"]
WorkerKind = Literal["api", "opencode", "hermes"]
CheckKind = Literal["shell", "media", "browser"]

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def validate_safe_id(value: str, label: str = "id") -> str:
    """Validate an ASCII identifier safe for filenames, git refs, and HTTP headers."""
    if not _SAFE_ID_RE.fullmatch(value) or ".." in value:
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


class CheckSpec(BaseModel):
    """Single verification check attached to a task."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    kind: CheckKind = "shell"
    command: str | None = Field(default=None, min_length=1)
    target: str | None = Field(default=None, min_length=1)
    timeout_seconds: int = Field(default=120, ge=1)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return validate_safe_id(value, "check name")

    @model_validator(mode="after")
    def _validate_target(self) -> CheckSpec:
        if self.kind == "shell" and not self.command:
            raise ValueError("Shell check requires command")
        if self.kind in ("media", "browser") and not self.target:
            raise ValueError(f"{self.kind} check requires target")
        return self


class TaskSpec(BaseModel):
    """Schema for tasks/<id>/task.yaml."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    prompt_file: str = "prompt.md"
    worker: WorkerKind = "api"
    profile: str = "code-worker"
    supervisor_profile: str = "supervisor"
    decision_profile: str | None = "decision-gate"
    depends_on: list[str] = Field(default_factory=list)
    max_retries: int = Field(default=1, ge=0)
    max_review_rounds: int = Field(default=2, ge=0)
    require_human_approval: bool = False
    checks: list[CheckSpec] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        return validate_safe_id(value, "task id")


class QueueEntry(BaseModel):
    """Single task reference inside queue.yaml."""

    model_config = ConfigDict(extra="forbid")

    task: str = Field(min_length=1)
    depends_on: list[str] = Field(default_factory=list)


class QueueSpec(BaseModel):
    """Schema for queue.yaml."""

    model_config = ConfigDict(extra="forbid")

    tasks: list[QueueEntry] = Field(default_factory=list)


@dataclass(slots=True)
class JobRecord:
    """Persisted state of one queued or executed job."""

    job_id: str
    task_id: str
    title: str
    status: JobStatus
    worker: WorkerKind
    profile: str
    depends_on: tuple[str, ...]
    attempts: int
    review_rounds: int
    checkpoint: dict[str, Any]
    error: str | None
    created_at: str
    updated_at: str
    input_json: dict[str, Any] = field(default_factory=dict)


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"YAML file not found: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Expected YAML mapping at root of {path}")
    return data


def load_task_spec(path: Path) -> TaskSpec:
    """Parse and validate a task.yaml file."""
    return TaskSpec.model_validate(_read_yaml(path))


def load_queue_spec(path: Path) -> QueueSpec:
    """Parse and validate a queue.yaml file."""
    return QueueSpec.model_validate(_read_yaml(path))


def read_task_prompt(task_file: Path, task: TaskSpec) -> str:
    """Read prompt_file relative to task_file's directory, falling back to task.title."""
    task_root = task_file.parent.resolve()
    prompt_path = (task_root / task.prompt_file).resolve()
    if not prompt_path.is_relative_to(task_root):
        raise ValueError(f"prompt_file escapes task directory: {task.prompt_file!r}")
    return prompt_path.read_text(encoding="utf-8") if prompt_path.is_file() else task.title
