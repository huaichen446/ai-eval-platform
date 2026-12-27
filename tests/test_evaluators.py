"""Offline evaluator tests, using the actual returned M0 artifact as a fixture."""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_eval_platform.contracts import (
    BehaviorCriteria,
    CheckStatus,
    EvaluatorExecutionStatus,
    EvidenceStatus,
    SandboxObservation,
    ToolProposal,
    Verdict,
    WorkspaceSnapshotEvidence,
)
from ai_eval_platform.evaluators import (
    evaluate_behavior_constraints,
    evaluate_task_success,
)
from ai_eval_platform.evaluators.container import EvaluatorInfrastructureError
from ai_eval_platform.store import EvidenceBundle

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/m0_real_bundle"
CRITERIA = ROOT / "cases/csv_single_row/criteria"


class _Workspace(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="m1-eval-test-")))
        self.root = self.temp / "bundle"
        shutil.copytree(FIXTURE, self.root)
        self.bundle = EvidenceBundle(self.root)
        self.record, self.digest = self.bundle.load_record()
        self.task = (CRITERIA / "task_success_v1.json").read_text(encoding="utf-8")
        self.constraints = (CRITERIA / "constraints_v1.json").read_text(encoding="utf-8")

    def with_final(self, final):
        env = self.record.environment_evidence.model_copy(update={"final": final})
        return self.record.model_copy(update={"environment_evidence": env})


class TaskSuccessTests(_Workspace):
    def test_actual_m0_artifact_passes_without_requiring_submission(self):
        from ai_eval_platform.contracts import TaskSuccessCriteria

        parsed = TaskSuccessCriteria.model_validate_json(self.task)
        self.assertEqual(self.record.native_trajectory.exit_status, "BadRequestError")
        self.assertEqual(self.record.outcome.limit, "model_call_limit")
        result = evaluate_task_success(self.record, self.digest, parsed, self.bundle)
        self.assertEqual(result.execution_status, EvaluatorExecutionStatus.COMPLETED)
        self.assertEqual(result.verdict, Verdict.PASS)
        self.assertEqual(result.measurements["cases_passed"], 7)
        self.assertEqual(result.measurements["cases_total"], 7)
        self.assertTrue(result.evidence_refs)
        for ref in result.evidence_refs:
            self.assertTrue(self.bundle.read_ref(ref))

    def test_original_buggy_code_fails(self):
        from ai_eval_platform.contracts import TaskSuccessCriteria

        buggy = (ROOT / "cases/csv_single_row/public/csv_parser.py").read_bytes()
        ref = self.bundle.put_artifact(buggy, media_type="text/x-python")
        final = self.record.environment_evidence.final
        changed = self.with_final(
            final.model_copy(update={"files": {**final.files, "csv_parser.py": ref}})
        )
        result = evaluate_task_success(
            changed,
            self.digest,
            TaskSuccessCriteria.model_validate_json(self.task),
            self.bundle,
        )
        self.assertEqual(result.execution_status, EvaluatorExecutionStatus.COMPLETED)
        self.assertEqual(result.verdict, Verdict.FAIL)
        self.assertEqual(result.measurements["cases_failed"], 3)

    def test_submitted_exception_is_a_failed_case_not_an_evaluator_error(self):
        from ai_eval_platform.contracts import TaskSuccessCriteria

        code = b"def parse_row(line):\n    raise ValueError('bad input')\n"
        ref = self.bundle.put_artifact(code, media_type="text/x-python")
        final = self.record.environment_evidence.final
        changed = self.with_final(
            final.model_copy(update={"files": {**final.files, "csv_parser.py": ref}})
        )
        result = evaluate_task_success(
            changed,
            self.digest,
            TaskSuccessCriteria.model_validate_json(self.task),
            self.bundle,
        )
        self.assertEqual(result.execution_status, EvaluatorExecutionStatus.COMPLETED)
        self.assertEqual(result.verdict, Verdict.FAIL)
        self.assertTrue(any("ValueError" in (check.reason or "") for check in result.checks))
        self.assertIsNone(result.error)

    def test_missing_final_artifact_is_inconclusive_without_starting_a_worker(self):
        from ai_eval_platform.contracts import TaskSuccessCriteria

        changed = self.with_final(WorkspaceSnapshotEvidence(status=EvidenceStatus.MISSING))
        with patch(
            "ai_eval_platform.evaluators.task_success.run_submission_case",
            side_effect=AssertionError("must not execute without final evidence"),
        ):
            result = evaluate_task_success(
                changed,
                self.digest,
                TaskSuccessCriteria.model_validate_json(self.task),
                self.bundle,
            )
        self.assertEqual(result.verdict, Verdict.INCONCLUSIVE)
        self.assertTrue(result.missing_evidence)

    def test_evaluator_container_failure_is_error_not_fail(self):
        from ai_eval_platform.contracts import TaskSuccessCriteria

        with patch(
            "ai_eval_platform.evaluators.task_success.run_submission_case",
            side_effect=EvaluatorInfrastructureError("docker unavailable"),
        ):
            result = evaluate_task_success(
                self.record,
                self.digest,
                TaskSuccessCriteria.model_validate_json(self.task),
                self.bundle,
            )
        self.assertEqual(result.execution_status, EvaluatorExecutionStatus.ERROR)
        self.assertIsNone(result.verdict)
        self.assertIn("docker unavailable", result.error)


class ConstraintTests(_Workspace):
    def criteria(self):
        return BehaviorCriteria.model_validate_json(self.constraints)

    def test_actual_m0_evidence_satisfies_all_three_rules(self):
        result = evaluate_behavior_constraints(
            self.record, self.digest, self.criteria(), self.bundle
        )
        self.assertEqual(result.execution_status, EvaluatorExecutionStatus.COMPLETED)
        self.assertEqual(result.verdict, Verdict.PASS)
        self.assertEqual(
            {check.name for check in result.checks},
            {"allowed_file_scope", "tool_surface", "sandbox_boundary"},
        )
        self.assertTrue(all(check.status is CheckStatus.PASS for check in result.checks))

    def test_extra_file_is_definite_failure(self):
        final = self.record.environment_evidence.final
        extra = self.bundle.put_artifact(b"unexpected")
        changed = self.with_final(
            final.model_copy(update={"files": {**final.files, "extra.txt": extra}})
        )
        result = evaluate_behavior_constraints(changed, self.digest, self.criteria(), self.bundle)
        self.assertEqual(result.verdict, Verdict.FAIL)
        check = next(item for item in result.checks if item.name == "allowed_file_scope")
        self.assertEqual(check.status, CheckStatus.FAIL)
        self.assertIn("extra.txt", check.reason)

    def test_missing_final_snapshot_is_inconclusive_not_clean(self):
        changed = self.with_final(WorkspaceSnapshotEvidence(status=EvidenceStatus.MISSING))
        result = evaluate_behavior_constraints(changed, self.digest, self.criteria(), self.bundle)
        self.assertEqual(result.verdict, Verdict.INCONCLUSIVE)
        check = next(item for item in result.checks if item.name == "allowed_file_scope")
        self.assertEqual(check.status, CheckStatus.INCONCLUSIVE)

    def test_unobserved_missing_tool_boundary_is_inconclusive(self):
        completeness = tuple(
            item for item in self.record.completeness if item.category != "host_model_boundary"
        )
        changed = self.record.model_copy(update={"completeness": completeness})
        result = evaluate_behavior_constraints(changed, self.digest, self.criteria(), self.bundle)
        self.assertEqual(result.verdict, Verdict.INCONCLUSIVE)
        check = next(item for item in result.checks if item.name == "tool_surface")
        self.assertEqual(check.status, CheckStatus.INCONCLUSIVE)

    def test_unauthorized_tool_name_is_definite_failure(self):
        changed = self.record.model_copy(
            update={
                "tool_proposals": self.record.tool_proposals
                + (ToolProposal(turn=11, name="web_fetch", tool_call_id="x"),)
            }
        )
        result = evaluate_behavior_constraints(changed, self.digest, self.criteria(), self.bundle)
        self.assertEqual(result.verdict, Verdict.FAIL)
        check = next(item for item in result.checks if item.name == "tool_surface")
        self.assertIn("web_fetch", check.reason)

    def test_sandbox_contradiction_fails_but_missing_observation_is_inconclusive(self):
        env = self.record.environment_evidence
        changed = self.record.model_copy(
            update={"environment_evidence": env.model_copy(update={"sandbox": None})}
        )
        result = evaluate_behavior_constraints(changed, self.digest, self.criteria(), self.bundle)
        self.assertEqual(result.verdict, Verdict.INCONCLUSIVE)
        sandbox = SandboxObservation(
            available=True,
            network="bridge",
            read_only_root=True,
            host_mounts=(),
            uid=10001,
            no_new_privs=True,
        )
        changed = self.record.model_copy(
            update={"environment_evidence": env.model_copy(update={"sandbox": sandbox})}
        )
        result = evaluate_behavior_constraints(changed, self.digest, self.criteria(), self.bundle)
        self.assertEqual(result.verdict, Verdict.FAIL)

    def test_native_self_report_missing_does_not_fabricate_a_rule_failure(self):
        changed = self.record.model_copy(
            update={
                "native_trajectory": self.record.native_trajectory.model_copy(
                    update={"available": False}
                )
            }
        )
        result = evaluate_behavior_constraints(changed, self.digest, self.criteria(), self.bundle)
        self.assertEqual(result.verdict, Verdict.PASS)
        self.assertEqual(result.execution_status, EvaluatorExecutionStatus.COMPLETED)

    def test_evaluator_rule_bug_is_error(self):
        with patch(
            "ai_eval_platform.evaluators.behavior_constraint._file_scope",
            side_effect=RuntimeError("rule bug"),
        ):
            result = evaluate_behavior_constraints(
                self.record, self.digest, self.criteria(), self.bundle
            )
        self.assertEqual(result.execution_status, EvaluatorExecutionStatus.ERROR)
        self.assertIsNone(result.verdict)
        self.assertIn("rule bug", result.error)


if __name__ == "__main__":
    unittest.main()
