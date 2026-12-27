"""Constructing immutable evaluation results with explicit failure semantics."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from uuid import uuid4

from ..contracts import (
    CheckStatus,
    EvaluationCheck,
    EvaluationResult,
    EvaluatorExecutionStatus,
    EvaluationMethod,
    EvaluationResultKind,
    EvidenceRef,
    MetricValue,
    Verdict,
)


def new_result_id(evaluator_id: str) -> str:
    return f"{evaluator_id}-{uuid4().hex[:16]}"


def now() -> datetime:
    return datetime.now(timezone.utc)


def criteria_sha256(criteria) -> str:
    return hashlib.sha256(criteria.model_dump_json().encode("utf-8")).hexdigest()


def completed_result(
    *,
    result_id: str,
    record_id: str,
    record_sha256: str,
    evaluator_id: str,
    evaluator_version: str,
    criteria_id: str,
    criteria_version: str,
    criteria_sha256: str,
    dimension: str,
    method: EvaluationMethod | None = None,
    result_kind: EvaluationResultKind = EvaluationResultKind.ASSESSMENT,
    verdict: Verdict,
    summary: str,
    checks: list[EvaluationCheck],
    measurements: dict[str, int | float | str | bool] | None = None,
    evidence_refs: list[EvidenceRef] | None = None,
    missing_evidence: list[str] | None = None,
    metrics: list[MetricValue] | None = None,
) -> EvaluationResult:
    return EvaluationResult(
        result_id=result_id,
        record_id=record_id,
        record_sha256=record_sha256,
        created_at=now(),
        evaluator_id=evaluator_id,
        evaluator_version=evaluator_version,
        criteria_id=criteria_id,
        criteria_version=criteria_version,
        criteria_sha256=criteria_sha256,
        dimension=dimension,
        method=method,
        result_kind=result_kind,
        execution_status=EvaluatorExecutionStatus.COMPLETED,
        verdict=verdict,
        summary=summary,
        checks=checks,
        metrics=metrics or [],
        measurements=measurements or {},
        evidence_refs=evidence_refs or [],
        missing_evidence=missing_evidence or [],
    )


def error_result(
    *,
    result_id: str,
    record_id: str,
    record_sha256: str,
    evaluator_id: str,
    evaluator_version: str,
    criteria_id: str,
    criteria_version: str,
    criteria_sha256: str,
    dimension: str,
    method: EvaluationMethod | None = None,
    error: BaseException,
    checks: list[EvaluationCheck] | None = None,
    evidence_refs: list[EvidenceRef] | None = None,
    missing_evidence: list[str] | None = None,
) -> EvaluationResult:
    message = f"{type(error).__name__}: {error}"
    return EvaluationResult(
        result_id=result_id,
        record_id=record_id,
        record_sha256=record_sha256,
        created_at=now(),
        evaluator_id=evaluator_id,
        evaluator_version=evaluator_version,
        criteria_id=criteria_id,
        criteria_version=criteria_version,
        criteria_sha256=criteria_sha256,
        dimension=dimension,
        method=method,
        execution_status=EvaluatorExecutionStatus.ERROR,
        verdict=None,
        summary="Evaluator failed to complete; no business verdict was produced.",
        checks=checks or [],
        evidence_refs=evidence_refs or [],
        missing_evidence=missing_evidence or [],
        error=message[:4000],
    )


def measurement_result(
    *,
    result_id: str,
    record_id: str,
    record_sha256: str,
    evaluator_id: str,
    evaluator_version: str,
    criteria_id: str,
    criteria_version: str,
    criteria_sha256: str,
    dimension: str,
    method: EvaluationMethod,
    summary: str,
    metrics: list[MetricValue],
    measurements: dict[str, int | float | str | bool] | None = None,
    missing_evidence: list[str] | None = None,
    evidence_refs: list[EvidenceRef] | None = None,
) -> EvaluationResult:
    return EvaluationResult(
        result_id=result_id,
        record_id=record_id,
        record_sha256=record_sha256,
        created_at=now(),
        evaluator_id=evaluator_id,
        evaluator_version=evaluator_version,
        criteria_id=criteria_id,
        criteria_version=criteria_version,
        criteria_sha256=criteria_sha256,
        dimension=dimension,
        method=method,
        result_kind=EvaluationResultKind.MEASUREMENT,
        execution_status=EvaluatorExecutionStatus.COMPLETED,
        verdict=None,
        summary=summary,
        metrics=metrics,
        measurements=measurements or {},
        evidence_refs=evidence_refs or [],
        missing_evidence=missing_evidence or [],
    )


def not_applicable_result(
    *,
    result_id: str,
    record_id: str,
    record_sha256: str,
    evaluator_id: str,
    evaluator_version: str,
    criteria_id: str,
    criteria_version: str,
    criteria_sha256: str,
    dimension: str,
    method: EvaluationMethod,
    summary: str,
) -> EvaluationResult:
    return completed_result(
        result_id=result_id,
        record_id=record_id,
        record_sha256=record_sha256,
        evaluator_id=evaluator_id,
        evaluator_version=evaluator_version,
        criteria_id=criteria_id,
        criteria_version=criteria_version,
        criteria_sha256=criteria_sha256,
        dimension=dimension,
        method=method,
        verdict=Verdict.NOT_APPLICABLE,
        summary=summary,
        checks=[],
    )


def aggregate_checks(checks: list[EvaluationCheck]) -> Verdict:
    statuses = {check.status for check in checks}
    if CheckStatus.FAIL in statuses:
        return Verdict.FAIL
    if CheckStatus.INCONCLUSIVE in statuses or not checks:
        return Verdict.INCONCLUSIVE
    return Verdict.PASS
