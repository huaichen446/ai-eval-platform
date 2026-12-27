"""Minimal configuration for one M1 CLI invocation."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import AttemptLimits, ModelSpec


class RunConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_dir: str
    model: ModelSpec
    limits: AttemptLimits
    output_dir: str = "runs"
    local_mock_script: Literal["fixed_then_submit", "loop_bash"] | None = None
    local_mock_delay_seconds: float = Field(default=0.0, ge=0.0, le=30.0)
    input_price_per_million: float | None = None
    output_price_per_million: float | None = None

    @model_validator(mode="after")
    def local_mock_is_explicit(self) -> "RunConfig":
        is_mock = self.model.provider == "inspect-mock" and self.model.model == "mockllm/model"
        if is_mock and self.local_mock_script is None:
            raise ValueError("inspect-mock requires an explicit local_mock_script")
        if not is_mock and self.local_mock_script is not None:
            raise ValueError("local_mock_script is only valid for inspect-mock")
        if self.model.provider == "deepseek" and not self.model.credential_env:
            raise ValueError(
                "real provider configuration needs credential_env (the variable name only)"
            )
        return self


def load_run_config(path: Path) -> RunConfig:
    return RunConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
