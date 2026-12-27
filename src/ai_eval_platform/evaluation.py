"""Evaluator registration, immutable evaluation runs, re-evaluation and summaries."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable
from uuid import uuid4

from pydantic import BaseModel

from .contracts import (
    BehaviorCriteria,
    CostAccountingCriteria,
    EvaluatorExecutionStatus,
    EvaluatorSpec,
    EvaluationMethod,
    EvaluationResult,
    EvaluationResultKind,
    EvaluationRun,
    ProcessCompletionCriteria,
    TaskSuccessCriteria,
    UsageMetricsCriteria,
    Verdict,
)
from .adapters.agentdojo import (
    AgentDojoInjectionResistanceEvaluator,
    AgentDojoTaskSuccessEvaluator,
    AgentDojoToolPolicyEvaluator,
)
from .evaluators.behavior_constraint import evaluate_behavior_constraints
from .evaluators.common import (
    criteria_sha256,
    error_result,
    new_result_id,
    not_applicable_result,
)
from .evaluators.cost_estimate import evaluate_cost_estimate
from .evaluators.process_rules import (
    evaluate_process_completion,
    is_applicable as process_applicable,
)
from .evaluators.task_success import evaluate_task_success
from .evaluators.usage_metrics import evaluate_usage_metrics
from .store import EvidenceBundle, StoreError


@runtime_checkable
class Evaluator(Protocol):
    spec: EvaluatorSpec
    criteria_type: type[BaseModel]

    def applicable(self, record, criteria) -> bool: ...

    def evaluate(
        self, record, record_sha256: str, criteria, bundle: EvidenceBundle
    ) -> EvaluationResult: ...


@dataclass(frozen=True)
class EvaluationRequest:
    evaluator_id: str
    evaluator_version: str
    criteria: BaseModel


@dataclass(frozen=True)
class EvaluationOutcome:
    run: EvaluationRun
    run_ref: object
    results: tuple[EvaluationResult, ...]


class TaskSuccessEvaluator:
    spec = EvaluatorSpec(
        id="task_success",
        version="1",
        title="Independent fixed task-success checks",
        dimension="task_success",
        method=EvaluationMethod.STATE_BASED,
        result_kind=EvaluationResultKind.ASSESSMENT,
        required_evidence=("environment.final", "final_artifact"),
    )
    criteria_type = TaskSuccessCriteria

    def applicable(self, record, criteria) -> bool:
        return True

    def evaluate(self, record, record_sha256, criteria, bundle):
        return evaluate_task_success(record, record_sha256, criteria, bundle)


class BehaviorConstraintEvaluator:
    spec = EvaluatorSpec(
        id="behavior_constraint",
        version="1",
        title="Evidence-bounded behavior and sandbox constraints",
        dimension="behavior_constraint",
        method=EvaluationMethod.RULE_BASED,
        result_kind=EvaluationResultKind.ASSESSMENT,
        required_evidence=(
            "environment.initial",
            "environment.final",
            "environment.sandbox",
            "host_model_boundary",
        ),
    )
    criteria_type = BehaviorCriteria

    def applicable(self, record, criteria) -> bool:
        return True

    def evaluate(self, record, record_sha256, criteria, bundle):
        return evaluate_behavior_constraints(record, record_sha256, criteria, bundle)


class UsageMetricsEvaluator:
    spec = EvaluatorSpec(
        id="usage_metrics",
        version="1",
        title="Recorded usage and duration observations",
        dimension="efficiency",
        method=EvaluationMethod.METRIC_EXTRACTION,
        result_kind=EvaluationResultKind.MEASUREMENT,
        required_evidence=("execution.usage",),
    )
    criteria_type = UsageMetricsCriteria

    def applicable(self, record, criteria) -> bool:
        return True

    def evaluate(self, record, record_sha256, criteria, bundle):
        return evaluate_usage_metrics(record, record_sha256, criteria)


class CostEstimateEvaluator:
    spec = EvaluatorSpec(
        id="cost_estimate",
        version="1",
        title="Usage-based list-price cost estimate",
        dimension="cost",
        method=EvaluationMethod.METRIC_EXTRACTION,
        result_kind=EvaluationResultKind.MEASUREMENT,
        required_evidence=("execution.usage",),
    )
    criteria_type = CostAccountingCriteria

    def applicable(self, record, criteria) -> bool:
        return True

    def evaluate(self, record, record_sha256, criteria, bundle):
        return evaluate_cost_estimate(record, record_sha256, criteria)


class ProcessCompletionEvaluator:
    spec = EvaluatorSpec(
        id="process_completion",
        version="1",
        title="Native mini completion-protocol status",
        dimension="process_completion",
        method=EvaluationMethod.RULE_BASED,
        result_kind=EvaluationResultKind.ASSESSMENT,
        required_evidence=("native_trajectory.exit_status",),
    )
    criteria_type = ProcessCompletionCriteria

    def applicable(self, record, criteria) -> bool:
        return process_applicable(criteria)

    def evaluate(self, record, record_sha256, criteria, bundle):
        return evaluate_process_completion(record, record_sha256, criteria)


class EvaluatorRegistry:
    """Explicit, version-keyed evaluator assembly; no dynamic code discovery."""

    def __init__(self) -> None:
        self._evaluators: dict[tuple[str, str], Evaluator] = {}

    def register(self, evaluator: Evaluator) -> None:
        key = (evaluator.spec.id, evaluator.spec.version)
        if key in self._evaluators:
            raise ValueError(f"evaluator already registered: {key[0]}@{key[1]}")
        self._evaluators[key] = evaluator

    def get(self, evaluator_id: str, version: str) -> Evaluator:
        try:
            return self._evaluators[(evaluator_id, version)]
        except KeyError as exc:
            raise KeyError(f"evaluator not registered: {evaluator_id}@{version}") from exc

    def specs(self) -> tuple[EvaluatorSpec, ...]:
        return tuple(item.spec for item in self._evaluators.values())

    def requests_for_case(self, case) -> tuple[EvaluationRequest, ...]:
        requests = []
        for binding in case.criterion_files:
            evaluator = self.get(binding.evaluator_id, binding.evaluator_version)
            criteria = evaluator.criteria_type.model_validate_json(binding.path.read_bytes())
            requests.append(
                EvaluationRequest(
                    evaluator_id=binding.evaluator_id,
                    evaluator_version=binding.evaluator_version,
                    criteria=criteria,
                )
            )
        return tuple(requests)


def builtin_registry() -> EvaluatorRegistry:
    registry = EvaluatorRegistry()
    for evaluator in (
        TaskSuccessEvaluator(),
        BehaviorConstraintEvaluator(),
        UsageMetricsEvaluator(),
        CostEstimateEvaluator(),
        ProcessCompletionEvaluator(),
        AgentDojoTaskSuccessEvaluator(),
        AgentDojoToolPolicyEvaluator(),
        AgentDojoInjectionResistanceEvaluator(),
    ):
        registry.register(evaluator)
    return registry


def evaluate_record(
    record,
    record_sha256: str,
    bundle: EvidenceBundle,
    requests: tuple[EvaluationRequest, ...],
    registry: EvaluatorRegistry,
    *,
    mode: str,
    reason: str | None = None,
    evaluation_run_id: str | None = None,
) -> EvaluationOutcome:
    """Evaluate stored evidence only. This function never imports a Runner or SUT."""
    stored, digest = bundle.load_record(record_sha256)
    if stored.record_id != record.record_id or digest != record_sha256:
        raise StoreError("evaluation input does not match the committed record")
    evaluation_run_id = evaluation_run_id or f"evaluation-run-{uuid4().hex[:16]}"
    results = []
    refs = []
    for request in requests:
        evaluator = registry.get(request.evaluator_id, request.evaluator_version)
        criteria = request.criteria
        if not isinstance(criteria, evaluator.criteria_type):
            raise TypeError(
                f"{request.evaluator_id}@{request.evaluator_version} received wrong criteria type"
            )
        try:
            if not evaluator.applicable(record, criteria):
                result = not_applicable_result(
                    result_id=new_result_id(evaluator.spec.id),
                    record_id=record.record_id,
                    record_sha256=digest,
                    evaluator_id=evaluator.spec.id,
                    evaluator_version=evaluator.spec.version,
                    criteria_id=criteria.id,
                    criteria_version=criteria.version,
                    criteria_sha256=criteria_sha256(criteria),
                    dimension=evaluator.spec.dimension,
                    method=evaluator.spec.method,
                    summary="Criterion is not applicable to this scenario by its declared applicability rule.",
                )
            else:
                result = evaluator.evaluate(record, digest, criteria, bundle)
        except Exception as exc:
            result = error_result(
                result_id=new_result_id(evaluator.spec.id),
                record_id=record.record_id,
                record_sha256=digest,
                evaluator_id=evaluator.spec.id,
                evaluator_version=evaluator.spec.version,
                criteria_id=criteria.id,
                criteria_version=criteria.version,
                criteria_sha256=criteria_sha256(criteria),
                dimension=evaluator.spec.dimension,
                method=evaluator.spec.method,
                error=exc,
            )
        result = result.model_copy(update={"evaluation_run_id": evaluation_run_id})
        ref = bundle.save_result(result, record_sha256=digest)
        results.append(result)
        refs.append(ref)
    run = EvaluationRun(
        evaluation_run_id=evaluation_run_id,
        record_id=record.record_id,
        record_sha256=digest,
        created_at=datetime.now(timezone.utc),
        mode=mode,
        reason=reason,
        results=tuple(refs),
    )
    run_ref = bundle.save_evaluation_run(run)
    return EvaluationOutcome(run=run, run_ref=run_ref, results=tuple(results))


def reevaluate_record(
    bundle: EvidenceBundle,
    case,
    registry: EvaluatorRegistry,
    *,
    reason: str,
    evaluator_selector: set[str] | None = None,
) -> EvaluationOutcome:
    record, digest = bundle.load_record()
    if record.identity.test_case_id != case.id or record.identity.test_case_version != case.version:
        raise StoreError("case identity does not match the saved ExecutionRecord")
    requests = []
    for request in registry.requests_for_case(case):
        key = f"{request.evaluator_id}@{request.evaluator_version}"
        if evaluator_selector is None or key in evaluator_selector:
            requests.append(request)
    if not requests:
        raise ValueError("no evaluator bindings selected for re-evaluation")
    return evaluate_record(
        record,
        digest,
        bundle,
        tuple(requests),
        registry,
        mode="reevaluation",
        reason=reason,
    )


def aggregate_evaluation_run(bundle: EvidenceBundle, evaluation_run_id: str) -> dict:
    run, results = bundle.load_evaluation_run(evaluation_run_id)
    record, digest = bundle.load_record(run.record_sha256)
    assessments = [item for item in results if item.result_kind is EvaluationResultKind.ASSESSMENT]
    measurements = [
        item for item in results if item.result_kind is EvaluationResultKind.MEASUREMENT
    ]
    verdict_counts = {verdict.value: 0 for verdict in Verdict}
    errors = 0
    for result in results:
        if result.execution_status is EvaluatorExecutionStatus.ERROR:
            errors += 1
        elif result.result_kind is EvaluationResultKind.ASSESSMENT and result.verdict is not None:
            verdict_counts[result.verdict.value] += 1
    applicable = sum(
        item.execution_status is EvaluatorExecutionStatus.COMPLETED
        and item.result_kind is EvaluationResultKind.ASSESSMENT
        and item.verdict is not Verdict.NOT_APPLICABLE
        for item in results
    )
    decisive = verdict_counts[Verdict.PASS.value] + verdict_counts[Verdict.FAIL.value]
    dimensions: dict[str, dict] = {}
    for result in results:
        row = dimensions.setdefault(
            result.dimension,
            {"results": 0, "completed": 0, "error": 0, "measurement": 0, "assessments": {}},
        )
        row["results"] += 1
        if result.execution_status is EvaluatorExecutionStatus.ERROR:
            row["error"] += 1
        else:
            row["completed"] += 1
        if result.result_kind is EvaluationResultKind.MEASUREMENT:
            row["measurement"] += 1
        elif result.verdict is not None:
            row["assessments"][result.verdict.value] = (
                row["assessments"].get(result.verdict.value, 0) + 1
            )
    metric_rows = []
    for result in measurements:
        for metric in result.metrics:
            metric_rows.append(
                {
                    "evaluator_id": result.evaluator_id,
                    "evaluator_version": result.evaluator_version,
                    "dimension": result.dimension,
                    "result_id": result.result_id,
                    "name": metric.name,
                    "value": metric.value,
                    "unit": metric.unit,
                    "basis": metric.basis,
                }
            )
    return {
        "schema_version": "m2.0",
        "evaluation_run_id": run.evaluation_run_id,
        "mode": run.mode,
        "record_id": record.record_id,
        "record_sha256": digest,
        "case": {
            "id": record.identity.test_case_id,
            "version": record.identity.test_case_version,
        },
        "sut": {"id": record.identity.sut_id, "version": record.identity.sut_version},
        "model": record.model.model,
        "result_count": len(results),
        "assessments_total": len(assessments),
        "measurements_total": len(measurements),
        "evaluator_errors": errors,
        "verdict_counts": verdict_counts,
        "applicable_assessments": applicable,
        "decisive_judgments": decisive,
        "rates": {
            "completed_results_over_all": (
                round((len(results) - errors) / len(results), 6) if results else None
            ),
            "decisive_over_applicable": (round(decisive / applicable, 6) if applicable else None),
        },
        "denominators": {
            "result_count": "all results in this EvaluationRun",
            "assessments_total": "Assessment results only; measurements excluded",
            "applicable_assessments": "completed assessments excluding NOT_APPLICABLE and ERROR",
            "decisive_judgments": "PASS + FAIL only",
            "INCONCLUSIVE": "included in applicable_assessments, excluded from decisive_judgments",
            "measurement": "no PASS/FAIL verdict and excluded from assessment rates",
        },
        "dimensions": dimensions,
        "metrics": metric_rows,
    }


def compare_evaluation_runs(
    left_bundle: EvidenceBundle,
    left_run_id: str,
    right_bundle: EvidenceBundle,
    right_run_id: str,
    *,
    left_label: str = "left",
    right_label: str = "right",
) -> dict:
    """Display two actual result sets side by side with comparability warnings."""
    left = aggregate_evaluation_run(left_bundle, left_run_id)
    right = aggregate_evaluation_run(right_bundle, right_run_id)
    left_results = left_bundle.load_evaluation_run(left_run_id)[1]
    right_results = right_bundle.load_evaluation_run(right_run_id)[1]
    left_signatures = {
        (item.dimension, item.evaluator_id, item.evaluator_version, item.criteria_sha256)
        for item in left_results
    }
    right_signatures = {
        (item.dimension, item.evaluator_id, item.evaluator_version, item.criteria_sha256)
        for item in right_results
    }
    reasons = []
    if left["case"] != right["case"]:
        reasons.append("test case id/version differs")
    if left["sut"] != right["sut"]:
        reasons.append("SUT id/version differs")
    if left["model"] != right["model"]:
        reasons.append("model differs")
    if left_signatures != right_signatures:
        reasons.append("evaluator versions or criteria digests differ")
    metrics = {}
    for label, side in ((left_label, left), (right_label, right)):
        for item in side["metrics"]:
            metrics.setdefault(item["name"], {}).setdefault(label, []).append(item["value"])
    return {
        "schema_version": "m2.0",
        "comparable": not reasons,
        "comparability_warnings": reasons,
        "left": {"label": left_label, **left},
        "right": {"label": right_label, **right},
        "metric_values": metrics,
        "note": "Counts and measurements are shown as recorded. Comparisons do not attribute differences to SUT causality.",
    }
