"""Pydantic HTTP request body schemas for the presentation gateway."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class MemoryConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    keep: bool


class CurationModeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["dry-run", "apply"]


class TurnInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=32_768)
    input_mode: Literal["text", "speech"] = "text"


class GoalPathsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paths: tuple[str, ...] = Field(min_length=1, max_length=5)


class GoalRevisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1, strict=True)


class CancelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="user", min_length=1, max_length=512)


class SelfActivityPauseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool


class WorkContextScopeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app_metadata: bool | None = None
    screen: bool | None = None


class WorkContextSharedInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=200)
    ttl_minutes: int = Field(default=240, ge=1, le=720)


class WorkContextAppInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app_name: str = Field(min_length=1, max_length=128)
    window_title: str = Field(default="", max_length=512)
    locked: bool = False
    fullscreen: bool = False
    focus_mode: bool = False


class DesktopPositionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x: int = Field(ge=-20000, le=20000)
    y: int = Field(ge=-20000, le=20000)


class DesktopSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gpu: bool
    position: DesktopPositionInput | None = None


class KillSwitchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class MemoryCorrectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=32_768)
    reason: str = Field(default="owner correction", min_length=1, max_length=512)


class SpeechInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4_000)
    rate: float = Field(default=1.0, ge=0.5, le=2.0)
    pitch: float = Field(default=0.0, ge=-1.0, le=1.0)
    energy: float = Field(default=0.5, ge=0.0, le=1.0)


class SpeechPlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=16_000)


class ToolApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: bool


class SkillCandidateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    capability: str = Field(strict=True, min_length=1, max_length=128)


class SkillActivationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    package_hash: str = Field(
        strict=True,
        min_length=86,
        max_length=86,
        pattern=r"^siro-skill-package-v1:[0-9a-f]{64}$",
    )


class SkillInstallInput(SkillActivationInput):
    review_id: str = Field(
        strict=True,
        min_length=36,
        max_length=36,
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    )
