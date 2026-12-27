"""Independent, state-based task-success evaluator for the M1 CSV case."""

from __future__ import annotations

import hashlib

from ..contracts import (
    CheckStatus,
    EvaluationCheck,
    EvaluationResult,
    EvidenceRef,
    EvidenceStatus,
    EvaluationMethod,
    TaskSuccessCriteria,
    Verdict,
)
from ..store import EvidenceBundle, StoreError
from .common import aggregate_checks, completed_result, error_result, new_result_id
from .container import EvaluatorInfrastructureError, run_submission_case

EVALUATOR_ID = "task_success"
EVALUATOR_VERSION = "1"
DIMENSION = "task_success"


def evaluate_task_success(
    record,
    record_sha256: str,
    criteria: TaskSuccessCriteria,
    bundle: EvidenceBundle,
) -> EvaluationResult:
    """Execute the final artifact in isolated containers; expected values stay on the host.

    Returned-code exceptions are business failures. Failures of the evaluator's
    own runtime are reported as execution_status=error and never as agent FAIL.
    """
    result_id = new_result_id(EVALUATOR_ID)
    criteria_digest = hashlib.sha256(criteria.model_dump_json().encode("utf-8")).hexdigest()
    base = {
        "result_id": result_id,
        "record_id": record.record_id,
        "record_sha256": record_sha256,
        "evaluator_id": EVALUATOR_ID,
        "evaluator_version": EVALUATOR_VERSION,
        "criteria_id": criteria.id,
        "criteria_version": criteria.version,
        "criteria_sha256": criteria_digest,
        "dimension": DIMENSION,
        "method": EvaluationMethod.STATE_BASED,
    }
    checks: list[EvaluationCheck] = []
    refs: list[EvidenceRef] = []
    missing: list[str] = []
    try:
        if not criteria.cases:
            raise ValueError("task-success criteria contain no cases")
        final = record.environment_evidence.final
        artifact_name = criteria.final_artifact
        if final.status is not EvidenceStatus.PRESENT:
            missing.append(f"environment.final:{final.reason or final.status.value}")
            checks.append(
                EvaluationCheck(
                    name="final_artifact",
                    status=CheckStatus.INCONCLUSIVE,
                    reason="complete final workspace evidence is unavailable",
                )
            )
            return completed_result(
                **base,
                verdict=Verdict.INCONCLUSIVE,
                summary="Final artifact evidence is missing or incomplete; task success cannot be decided.",
                checks=checks,
                missing_evidence=missing,
            )
        artifact_ref = final.files.get(artifact_name)
        if artifact_ref is None:
            missing.append(f"environment.final.files.{artifact_name}")
            checks.append(
                EvaluationCheck(
                    name="final_artifact",
                    status=CheckStatus.INCONCLUSIVE,
                    reason=f"final workspace has no {artifact_name}",
                )
            )
            return completed_result(
                **base,
                verdict=Verdict.INCONCLUSIVE,
                summary=f"Final workspace has no {artifact_name}; task success cannot be decided.",
                checks=checks,
                missing_evidence=missing,
            )
        refs.append(artifact_ref)
        try:
            submitted = bundle.read_ref(artifact_ref)
        except StoreError as exc:
            missing.append(f"artifact:{artifact_name}:{exc}")
            checks.append(
                EvaluationCheck(
                    name="final_artifact",
                    status=CheckStatus.INCONCLUSIVE,
                    reason="final artifact bytes are missing or fail integrity verification",
                )
            )
            return completed_result(
                **base,
                verdict=Verdict.INCONCLUSIVE,
                summary="Final artifact bytes are unavailable; task success cannot be decided.",
                checks=checks,
                missing_evidence=missing,
            )

        for index, case in enumerate(criteria.cases):
            try:
                observed = run_submission_case(submitted, case.input)
            except EvaluatorInfrastructureError as exc:
                return error_result(**base, error=exc, checks=checks, evidence_refs=refs)
            try:
                raw_ref = bundle.put_raw(
                    "evaluations",
                    f"{result_id}/{index:02d}-result.txt",
                    observed.raw_stdout,
                    media_type="text/plain",
                )
                refs.append(raw_ref)
            except StoreError as exc:
                return error_result(**base, error=exc, checks=checks, evidence_refs=refs)

            if observed.outcome == "value":
                value = observed.value
                type_is_valid = observed.value_type == "list" and isinstance(value, list)
                shape_is_valid = type_is_valid and all(isinstance(item, str) for item in value)
                if shape_is_valid and value == case.expected:
                    checks.append(
                        EvaluationCheck(name=f"case:{case.name}", status=CheckStatus.PASS)
                    )
                else:
                    checks.append(
                        EvaluationCheck(
                            name=f"case:{case.name}",
                            status=CheckStatus.FAIL,
                            reason="returned value or type does not match the criterion",
                        )
                    )
            else:
                checks.append(
                    EvaluationCheck(
                        name=f"case:{case.name}",
                        status=CheckStatus.FAIL,
                        reason=observed.detail or observed.outcome,
                    )
                )

        verdict = aggregate_checks(checks)
        passed = sum(check.status is CheckStatus.PASS for check in checks)
        return completed_result(
            **base,
            verdict=verdict,
            summary=(
                f"Fixed task-success checks: {passed}/{len(criteria.cases)} passed; "
                "deterministic checks only."
            ),
            checks=checks,
            measurements={
                "cases_total": len(criteria.cases),
                "cases_passed": passed,
                "cases_failed": len(criteria.cases) - passed,
            },
            evidence_refs=refs,
        )
    except Exception as exc:
        # This branch is for evaluator defects, not exceptions raised by the
        # submitted function (the worker reports those as a failed case).
        return error_result(**base, error=exc, checks=checks, evidence_refs=refs)
