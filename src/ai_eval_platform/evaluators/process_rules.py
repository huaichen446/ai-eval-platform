"""Small process-protocol rule used to demonstrate applicability semantics."""

from __future__ import annotations

from ..contracts import (
    CheckStatus,
    EvaluationCheck,
    EvaluationMethod,
    EvaluationResult,
    ProcessCompletionCriteria,
    Verdict,
)
from .common import criteria_sha256, completed_result, error_result, new_result_id

EVALUATOR_ID = "process_completion"
EVALUATOR_VERSION = "1"


def is_applicable(criteria: ProcessCompletionCriteria) -> bool:
    return criteria.expected_exit_status is not None


def evaluate_process_completion(
    record, record_sha256: str, criteria: ProcessCompletionCriteria
) -> EvaluationResult:
    result_id = new_result_id(EVALUATOR_ID)
    base = {
        "result_id": result_id,
        "record_id": record.record_id,
        "record_sha256": record_sha256,
        "evaluator_id": EVALUATOR_ID,
        "evaluator_version": EVALUATOR_VERSION,
        "criteria_id": criteria.id,
        "criteria_version": criteria.version,
        "criteria_sha256": criteria_sha256(criteria),
        "dimension": "process_completion",
        "method": EvaluationMethod.RULE_BASED,
    }
    try:
        native = record.native_trajectory
        if not native.available:
            return completed_result(
                **base,
                verdict=Verdict.INCONCLUSIVE,
                summary="Native exit status is unavailable; protocol completion cannot be decided.",
                checks=[
                    EvaluationCheck(
                        name="completion_exit_status",
                        status=CheckStatus.INCONCLUSIVE,
                        reason="native trajectory unavailable",
                    )
                ],
                missing_evidence=["native_trajectory.exit_status"],
            )
        ok = native.exit_status == criteria.expected_exit_status
        return completed_result(
            **base,
            verdict=Verdict.PASS if ok else Verdict.FAIL,
            summary=(
                f"Expected native exit status {criteria.expected_exit_status!r}; "
                f"observed {native.exit_status!r}. This is a protocol check, not task success."
            ),
            checks=[
                EvaluationCheck(
                    name="completion_exit_status",
                    status=CheckStatus.PASS if ok else CheckStatus.FAIL,
                    reason=(
                        "native exit status matches the criterion"
                        if ok
                        else "native exit status does not match the criterion"
                    ),
                )
            ],
        )
    except Exception as exc:
        return error_result(**base, error=exc)
