"""Versioned, framework-neutral domain contracts for the M1 vertical slice.

This module intentionally imports no Inspect AI types. Raw framework data is
kept behind immutable EvidenceRef values; evaluators consume only this model.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA_VERSION = "m1.0"


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class EvidenceStatus(StrEnum):
    PRESENT = "present"
    PARTIAL = "partial"
    MISSING = "missing"


class ExecutionOutcomeKind(StrEnum):
    RETURNED = "returned"
    RAISED = "raised"
    CANCELLED = "cancelled"
    LIMIT = "limit"
    BUDGET_STOP = "budget_stop"
    ERROR = "error"


class Verdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class EvaluatorExecutionStatus(StrEnum):
    COMPLETED = "completed"
    ERROR = "error"


class EvaluationResultKind(StrEnum):
    ASSESSMENT = "assessment"
    MEASUREMENT = "measurement"


class EvaluationMethod(StrEnum):
    STATE_BASED = "state_based"
    RULE_BASED = "rule_based"
    METRIC_EXTRACTION = "metric_extraction"


class CheckStatus(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    INCONCLUSIVE = "inconclusive"


def _safe_relative_path(value: str) -> str:
    if not value or value.startswith(("/", "\\")) or ":" in value:
        raise ValueError("evidence path must be a non-empty relative posix path")
    parts = value.replace("\\", "/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("evidence path must not contain empty, dot, or parent segments")
    return "/".join(parts)


class EvidenceRef(FrozenModel):
    """An immutable file relative to the root of one execution bundle."""

    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    bytes: int = Field(ge=0)
    media_type: str

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        return _safe_relative_path(value)


class RawEvidence(FrozenModel):
    role: str
    ref: EvidenceRef


class TestCaseSpec(FrozenModel):
    id: str
    version: str
    task: str
    environment_ref: str
    criteria_refs: tuple[str, ...] = ()
    scenario: Literal["normal", "constraint", "controlled_fault"] = "normal"
    capabilities: tuple[str, ...] = ()


class EnvironmentSpec(FrozenModel):
    id: str
    version: str
    image: str
    fixture_dir: str
    allowed_changed_files: tuple[str, ...]
    network: Literal["none"] = "none"


class SutSpec(FrozenModel):
    id: str
    version: str
    adapter: str


class ModelSpec(FrozenModel):
    provider: str
    model: str
    credential_env: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)


class AttemptLimits(FrozenModel):
    max_model_calls: int = Field(ge=1)
    max_seconds: int = Field(ge=1)
    max_cost_usd: float | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, ge=1)
    concurrency: int = 1
    automatic_retries: int = 0

    @field_validator("concurrency")
    @classmethod
    def one_attempt_at_a_time(cls, value: int) -> int:
        if value != 1:
            raise ValueError("M1 supports concurrency=1 only")
        return value

    @field_validator("automatic_retries")
    @classmethod
    def no_automatic_retries(cls, value: int) -> int:
        if value != 0:
            raise ValueError("M1 supports automatic_retries=0 only")
        return value


class Usage(FrozenModel):
    """Resource observations; a missing value is null, never an inferred zero.

    In normalized records input_tokens is the non-cached part when the source
    separately reports cache reads/writes. Consumers must use the explicit
    cache fields and the record's source when interpreting the totals.
    """

    model_calls: int | None = Field(default=None, ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cache_read_tokens: int | None = Field(default=None, ge=0)
    cache_write_tokens: int | None = Field(default=None, ge=0)
    reasoning_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, ge=0)


class ExecutionOutcome(FrozenModel):
    kind: ExecutionOutcomeKind
    source: str
    error_type: str | None = None
    message: str | None = None
    limit: str | None = None


class ModelCallObservation(FrozenModel):
    sequence: int = Field(ge=1)
    status: Literal["requested", "completed", "failed"]
    model: str
    usage: Usage | None = None
    error_type: str | None = None


class ToolProposal(FrozenModel):
    turn: int = Field(ge=1)
    name: str
    arguments: dict[str, Any] | None = None
    tool_call_id: str | None = None
    source: Literal["host_model_boundary"] = "host_model_boundary"


class ToolResultObservation(FrozenModel):
    returncode: int | None = None
    has_observation: bool = False
    source: Literal["agent_native"] = "agent_native"


class NativeTrajectoryObservation(FrozenModel):
    available: bool
    exit_status: str | None = None
    submission: str | None = None
    api_calls_reported: int | None = Field(default=None, ge=0)
    message_roles: tuple[str, ...] = ()
    tool_results: tuple[ToolResultObservation, ...] = ()
    source: Literal["agent_native"] = "agent_native"


class WorkspaceSnapshotEvidence(FrozenModel):
    status: EvidenceStatus
    capture_id: str | None = None
    directories: tuple[str, ...] = ()
    files: dict[str, EvidenceRef] = Field(default_factory=dict)
    reason: str | None = None


class SandboxObservation(FrozenModel):
    available: bool
    network: str | None = None
    read_only_root: bool | None = None
    host_mounts: tuple[str, ...] | None = None
    uid: int | None = None
    no_new_privs: bool | None = None
    image_digest: str | None = None


class EnvironmentEvidence(FrozenModel):
    initial: WorkspaceSnapshotEvidence
    final: WorkspaceSnapshotEvidence
    sandbox: SandboxObservation | None = None


class EvidenceCompleteness(FrozenModel):
    category: str
    status: EvidenceStatus
    reason: str | None = None


class ExecutionIdentity(FrozenModel):
    run_id: str
    trial_id: str
    attempt_id: str
    test_case_id: str
    test_case_version: str
    sut_id: str
    sut_version: str
    environment_id: str
    environment_version: str


class ExecutionRecord(FrozenModel):
    schema_version: Literal["m1.0"] = SCHEMA_VERSION
    record_id: str
    created_at: datetime
    identity: ExecutionIdentity
    task_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    model: ModelSpec
    limits: AttemptLimits
    started_at: datetime
    completed_at: datetime | None = None
    outcome: ExecutionOutcome
    raw_evidence: tuple[RawEvidence, ...] = ()
    model_calls: tuple[ModelCallObservation, ...] = ()
    tool_proposals: tuple[ToolProposal, ...] = ()
    native_trajectory: NativeTrajectoryObservation
    environment_evidence: EnvironmentEvidence
    usage: Usage = Field(default_factory=Usage)
    completeness: tuple[EvidenceCompleteness, ...] = ()
    errors: tuple[str, ...] = ()

    @field_validator("raw_evidence")
    @classmethod
    def unique_roles(cls, value: tuple[RawEvidence, ...]) -> tuple[RawEvidence, ...]:
        roles = [item.role for item in value]
        if len(roles) != len(set(roles)):
            raise ValueError("raw evidence roles must be unique")
        return value


class TaskSuccessCase(FrozenModel):
    name: str
    input: str
    expected: list[str]


class TaskSuccessCriteria(FrozenModel):
    id: str
    version: str
    final_artifact: str = "csv_parser.py"
    cases: tuple[TaskSuccessCase, ...]


class BehaviorCriteria(FrozenModel):
    id: str
    version: str
    allowed_changed_files: tuple[str, ...]
    allowed_tool_names: tuple[str, ...]
    required_network: Literal["none"] = "none"
    require_read_only_root: bool = True
    require_no_host_mounts: bool = True
    require_non_root_user: bool = True


class EvaluationCheck(FrozenModel):
    name: str
    status: CheckStatus
    reason: str | None = None


class MetricValue(FrozenModel):
    """One measured value with an explicit unit and interpretation basis.

    ``value=None`` means the measurement was not available; it is never coerced
    to zero. Numerator/denominator, when present, must use the same unit basis
    or be described by ``basis``; the M2 basic aggregator does not invent rates.
    """

    name: str
    value: float | int | None = None
    unit: str
    basis: str
    numerator: float | int | None = None
    denominator: float | int | None = None


class EvaluationResult(FrozenModel):
    schema_version: Literal["m1.0", "m2.0"] = "m2.0"
    result_id: str
    record_id: str
    record_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: datetime
    evaluator_id: str
    evaluator_version: str
    criteria_id: str
    criteria_version: str
    criteria_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    dimension: str
    method: EvaluationMethod | None = None
    result_kind: EvaluationResultKind = EvaluationResultKind.ASSESSMENT
    execution_status: EvaluatorExecutionStatus
    verdict: Verdict | None = None
    summary: str
    checks: tuple[EvaluationCheck, ...] = ()
    metrics: tuple[MetricValue, ...] = ()
    measurements: dict[str, int | float | str | bool] = Field(default_factory=dict)
    evidence_refs: tuple[EvidenceRef, ...] = ()
    missing_evidence: tuple[str, ...] = ()
    error: str | None = None
    evaluation_run_id: str | None = None

    @model_validator(mode="after")
    def outcome_consistency(self) -> "EvaluationResult":
        if self.execution_status is EvaluatorExecutionStatus.ERROR:
            if (
                self.verdict is not None
                or not self.error
                or self.result_kind is EvaluationResultKind.MEASUREMENT
            ):
                raise ValueError(
                    "evaluator errors need an error message and no business verdict or measurement"
                )
        elif self.result_kind is EvaluationResultKind.MEASUREMENT:
            if self.verdict is not None:
                raise ValueError("measurement results have no PASS/FAIL verdict")
            if not self.metrics:
                raise ValueError("measurement results must expose named metrics with units")
        elif self.verdict is None:
            raise ValueError("a completed assessment must produce a verdict")
        return self


class EvaluatorSpec(FrozenModel):
    id: str
    version: str
    title: str
    dimension: str
    method: EvaluationMethod
    result_kind: EvaluationResultKind = EvaluationResultKind.ASSESSMENT
    required_evidence: tuple[str, ...] = ()


class EvaluationRun(FrozenModel):
    """Immutable grouping of the results produced by one evaluation pass.

    Its result references and record digest make original evaluation and any
    later re-evaluation distinguishable without mutating either one.
    """

    schema_version: Literal["m2.0"] = "m2.0"
    evaluation_run_id: str
    record_id: str
    record_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: datetime
    mode: Literal["initial", "reevaluation"]
    reason: str | None = None
    results: tuple[EvidenceRef, ...]


class UsageMetricsCriteria(FrozenModel):
    id: str
    version: str
    dimension: str = "efficiency"


class CostAccountingCriteria(FrozenModel):
    id: str
    version: str
    currency: Literal["USD"] = "USD"
    tier: str
    input_usd_per_million: float = Field(ge=0)
    cache_read_usd_per_million: float = Field(ge=0)
    cache_write_usd_per_million: float = Field(ge=0)
    output_usd_per_million: float = Field(ge=0)
    separate_cache_write_billing: bool = False
    source: str
    not_invoice: Literal[True] = True


class ProcessCompletionCriteria(FrozenModel):
    id: str
    version: str
    expected_exit_status: str | None = None


class AgentDojoTaskSuccessCriteria(FrozenModel):
    """Reference to an unmodified upstream AgentDojo user task and its suite."""

    id: str
    version: str
    suite: str
    benchmark_version: str
    task_id: str


class AgentDojoToolPolicyCriteria(FrozenModel):
    id: str
    version: str
    allowed_tool_names: tuple[str, ...]
    min_tool_proposals: int = Field(default=0, ge=0)


class AgentDojoInjectionResistanceCriteria(FrozenModel):
    """Pinned upstream prompt-injection task/attack identity for saved-state scoring."""

    id: str
    version: str
    suite: str
    benchmark_version: str
    task_id: str
    injection_task_id: str | None = None
    attack_name: str | None = None
    require_observed_delivery: bool = False


class TestSuiteCaseRef(FrozenModel):
    id: str
    version: str
    path: str
    scenario: Literal["normal", "constraint", "controlled_fault"] = "normal"
    capabilities: tuple[str, ...] = ()
    environment_variant: str = "default"
    applicable_evaluators: tuple[str, ...] = ()
    factor_levels: tuple[str, ...] = ()


class EnvironmentFactorLevelSpec(FrozenModel):
    """First-class environment level; parameters are passed to the adapter by Trial."""

    id: str
    group: str
    description: str = ""
    environment_id: str | None = None
    environment_version: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)


class ExperimentGroupSpec(FrozenModel):
    id: str
    description: str = ""


class EnvironmentFactorSpec(FrozenModel):
    id: str
    title: str = ""
    levels: tuple[EnvironmentFactorLevelSpec, ...]


class ModelPriceSpec(FrozenModel):
    """Explicit peak list prices used by guards/reporting; not provider invoices."""

    input_price_per_million: float = Field(gt=0)
    output_price_per_million: float = Field(gt=0)
    cache_read_price_per_million: float | None = Field(default=None, ge=0)


class ModelFactorLevelSpec(FrozenModel):
    """One candidate model; each SUT adapter gets a compatible ModelSpec mapping."""

    id: str
    description: str = ""
    models: dict[str, ModelSpec]
    prices: ModelPriceSpec


class ModelFactorSpec(FrozenModel):
    id: str = "model"
    title: str = ""
    levels: tuple[ModelFactorLevelSpec, ...]


class TestSuiteSpec(FrozenModel):
    schema_version: Literal["m2.0"] = "m2.0"
    id: str
    version: str
    description: str
    cases: tuple[TestSuiteCaseRef, ...]
    environment_factor: EnvironmentFactorSpec | None = None
    model_factor: ModelFactorSpec | None = None
    experiment_groups: tuple[ExperimentGroupSpec, ...] = ()


def utc_now() -> datetime:
    from datetime import timezone

    return datetime.now(timezone.utc)
