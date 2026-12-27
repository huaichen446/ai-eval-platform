"""Versioned M3 Experiment configuration and deterministic plan generation."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Literal
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import RunConfig
from .contracts import AttemptLimits, ModelSpec
from .evaluation import EvaluatorRegistry, builtin_registry
from .suite import LoadedSuite


class ExperimentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["m3.0"] = "m3.0"
    id: str
    version: str
    suite_manifest: str
    model: ModelSpec
    limits: AttemptLimits
    local_mock_script: Literal["fixed_then_submit", "loop_bash"] | None = None
    local_mock_delay_seconds: float = Field(default=0.0, ge=0.0, le=30.0)
    repeats: int = Field(ge=1, le=1000)
    concurrency: int = Field(ge=1, le=64)
    max_attempts: int = Field(default=1, ge=1, le=10)
    max_evaluation_attempts: int = Field(default=1, ge=1, le=10)
    lease_seconds: float = Field(default=15.0, gt=0.5, le=3600)
    poll_seconds: float = Field(default=0.1, gt=0, le=60)
    database_url_env: str = "AI_EVAL_DATABASE_URL"
    output_dir: str
    total_max_model_calls: int | None = Field(default=None, ge=1)
    total_max_cost_usd: float | None = Field(default=None, gt=0)
    input_price_per_million: float | None = None
    output_price_per_million: float | None = None
    cache_read_price_per_million: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_run_settings(self) -> "ExperimentConfig":
        # Reuse the M1 model-configuration validator without inventing a second
        # definition of mock/credential safety.
        RunConfig(
            case_dir=".",
            model=self.model,
            limits=self.limits,
            output_dir=self.output_dir,
            local_mock_script=self.local_mock_script,
            local_mock_delay_seconds=self.local_mock_delay_seconds,
            input_price_per_million=self.input_price_per_million,
            output_price_per_million=self.output_price_per_million,
        )
        if not self.id or not self.version or not self.database_url_env:
            raise ValueError("experiment id, version, and database_url_env must be non-empty")
        if self.model.provider != "inspect-mock":
            if self.total_max_model_calls is None or self.total_max_cost_usd is None:
                raise ValueError(
                    "real provider experiments require explicit total_max_model_calls "
                    "and total_max_cost_usd"
                )
            if self.limits.max_cost_usd is None:
                raise ValueError("real provider experiments require per-Attempt max_cost_usd")
        return self

    def snapshot(self) -> dict:
        return self.model_dump(mode="json")

    def sha256(self) -> str:
        raw = json.dumps(self.snapshot(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def run_config_for(self, case_dir: Path, attempt_dir: Path) -> RunConfig:
        return RunConfig(
            case_dir=str(case_dir),
            model=self.model,
            limits=self.limits,
            output_dir=str(attempt_dir),
            local_mock_script=self.local_mock_script,
            local_mock_delay_seconds=self.local_mock_delay_seconds,
            input_price_per_million=self.input_price_per_million,
            output_price_per_million=self.output_price_per_million,
        )

    def database_url(self) -> str:
        value = os.environ.get(self.database_url_env)
        if not value:
            raise RuntimeError(
                f"missing PostgreSQL URL environment variable {self.database_url_env}; "
                "no experiment or model call was started"
            )
        return value

    def execution_envelope(self, plans: list[TrialPlan]) -> dict:
        """Check sum-of-Attempt hard limits before any Task is created.

        Attempts are disjoint fresh executions. With no automatic business
        retry, the sum of per-Attempt upper bounds is a hard upper bound on
        total model calls and reserve-accounted cost for this configured Run.
        """
        planned = [item for item in plans if item.status == "queued"]
        worst_attempts = len(planned) * self.max_attempts
        worst_calls = worst_attempts * self.limits.max_model_calls
        if self.limits.max_cost_usd is None:
            worst_cost: Decimal | None = None
        else:
            worst_cost = Decimal(str(self.limits.max_cost_usd)) * worst_attempts
        enforced = self.total_max_model_calls is not None and self.total_max_cost_usd is not None
        if enforced:
            if worst_calls > self.total_max_model_calls:
                raise ValueError(
                    f"model-call envelope exceeded: worst case {worst_calls} > "
                    f"total_max_model_calls {self.total_max_model_calls}"
                )
            if worst_cost is None or worst_cost > Decimal(str(self.total_max_cost_usd)):
                raise ValueError(
                    f"cost envelope exceeded: worst case {worst_cost} > "
                    f"total_max_cost_usd {self.total_max_cost_usd}"
                )
        return {
            "enforced": enforced,
            "planned_trials": len(planned),
            "excluded_trials": len(plans) - len(planned),
            "max_attempts_per_trial": self.max_attempts,
            "worst_case_execution_attempts": worst_attempts,
            "per_attempt_max_model_calls": self.limits.max_model_calls,
            "per_attempt_max_seconds": self.limits.max_seconds,
            "per_attempt_max_cost_usd": self.limits.max_cost_usd,
            "per_attempt_automatic_retries": self.limits.automatic_retries,
            "worst_case_model_calls": worst_calls,
            "worst_case_cost_usd": float(worst_cost) if worst_cost is not None else None,
            "total_max_model_calls": self.total_max_model_calls,
            "total_max_cost_usd": self.total_max_cost_usd,
            "worker_concurrency": self.concurrency,
            "basis": "sum over planned trials x max_attempts of disjoint per-Attempt upper bounds; actual usage can be lower",
        }


@dataclass(frozen=True)
class TrialPlan:
    trial_id: str
    ordinal: int
    case_id: str
    case_version: str
    case_dir: str
    repeat_index: int
    environment_variant: str
    applicable_evaluators: tuple[str, ...]
    status: str
    exclude_reason: str | None
    environment_factor: str | None = None
    environment_level: str | None = None
    experiment_group: str | None = None
    environment_id: str | None = None
    environment_version: str | None = None
    environment_parameters: dict = field(default_factory=dict)
    model_factor: str | None = None
    model_level: str | None = None
    model_spec: dict | None = None
    model_prices: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


def load_experiment_config(path: Path) -> ExperimentConfig:
    return ExperimentConfig.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def make_run_id() -> str:
    return f"exp-{uuid4().hex[:16]}"


def _valid_binding(key: str, case, registry: EvaluatorRegistry) -> str | None:
    if key.count("@") != 1:
        return f"invalid evaluator selector {key!r}"
    evaluator_id, version = key.split("@", 1)
    try:
        registry.get(evaluator_id, version)
    except KeyError:
        return f"evaluator not registered: {key}"
    bound = {f"{item.evaluator_id}@{item.evaluator_version}" for item in case.criterion_files}
    if key not in bound:
        return f"suite declares evaluator not bound to case criteria: {key}"
    return None


def build_trial_plans(
    config: ExperimentConfig,
    suite: LoadedSuite,
    registry: EvaluatorRegistry | None = None,
    *,
    run_id: str | None = None,
) -> list[TrialPlan]:
    """Expand cases × optional environment/model levels × repeats; legacy keeps one model."""
    registry = registry or builtin_registry()
    run_id = run_id or make_run_id()
    plans: list[TrialPlan] = []
    ordinal = 0
    factor = suite.spec.environment_factor
    levels = {level.id: level for level in factor.levels} if factor is not None else {}
    model_factor = suite.spec.model_factor
    for ref in suite.spec.cases:
        case = suite.cases[f"{ref.id}@{ref.version}"]
        case_environment_id = getattr(case, "environment_id", None) or case.environment.id
        case_environment_version = getattr(case, "environment_version", None) or str(
            case.environment.version
        )
        reasons = []
        if not ref.applicable_evaluators:
            reasons.append("no applicable evaluators declared")
        for key in ref.applicable_evaluators:
            reason = _valid_binding(key, case, registry)
            if reason:
                reasons.append(reason)
        assignments = (
            [
                {
                    "factor": factor.id,
                    "level": level.id,
                    "group": level.group,
                    "variant": level.id,
                    "environment_id": level.environment_id or case_environment_id,
                    "environment_version": level.environment_version or case_environment_version,
                    "parameters": dict(level.parameters),
                }
                for level in (levels[level_id] for level_id in ref.factor_levels)
            ]
            if factor is not None
            else [
                {
                    "factor": None,
                    "level": None,
                    "group": None,
                    "variant": ref.environment_variant,
                    "environment_id": case_environment_id,
                    "environment_version": case_environment_version,
                    "parameters": {},
                }
            ]
        )
        model_assignments = (
            [
                {
                    "factor": model_factor.id,
                    "level": level.id,
                    "spec": level.models[case.adapter].model_dump(mode="json"),
                    "prices": level.prices.model_dump(mode="json"),
                }
                for level in model_factor.levels
            ]
            if model_factor is not None
            else [
                {
                    "factor": None,
                    "level": None,
                    "spec": config.model.model_dump(mode="json"),
                    "prices": {
                        "input_price_per_million": config.input_price_per_million,
                        "output_price_per_million": config.output_price_per_million,
                        "cache_read_price_per_million": config.cache_read_price_per_million,
                    },
                }
            ]
        )
        for assignment in assignments:
            for model_assignment in model_assignments:
                for repeat_index in range(1, config.repeats + 1):
                    ordinal += 1
                    plans.append(
                        TrialPlan(
                            trial_id=f"{run_id}-t{ordinal:04d}",
                            ordinal=ordinal,
                            case_id=ref.id,
                            case_version=ref.version,
                            case_dir=str(case.root),
                            repeat_index=repeat_index,
                            environment_variant=assignment["variant"],
                            applicable_evaluators=tuple(ref.applicable_evaluators),
                            status="excluded" if reasons else "queued",
                            exclude_reason="; ".join(reasons) or None,
                            environment_factor=assignment["factor"],
                            environment_level=assignment["level"],
                            experiment_group=assignment["group"],
                            environment_id=assignment["environment_id"],
                            environment_version=assignment["environment_version"],
                            environment_parameters=assignment["parameters"],
                            model_factor=model_assignment["factor"],
                            model_level=model_assignment["level"],
                            model_spec=model_assignment["spec"],
                            model_prices=model_assignment["prices"],
                        )
                    )
    return plans
