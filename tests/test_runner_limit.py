"""Focused regression: a new Runner stops mid-run at the model-call limit."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from ai_eval_platform.contracts import (
    EvaluatorExecutionStatus,
    ExecutionOutcomeKind,
    EvidenceStatus,
    Verdict,
)
from ai_eval_platform.store import EvidenceBundle

ROOT = Path(__file__).resolve().parents[1]


class RunnerCallLimitTests(unittest.TestCase):
    def test_new_runner_retains_evidence_and_keeps_business_verdicts_separate(self):
        config = yaml.safe_load((ROOT / "configs/m1-local.yaml").read_text(encoding="utf-8"))
        config["local_mock_script"] = "loop_bash"
        config["limits"]["max_model_calls"] = 2
        config["case_dir"] = str(ROOT / "cases/csv_single_row")
        with tempfile.TemporaryDirectory(prefix="m1-limit-test-") as temp:
            config["output_dir"] = str(Path(temp) / "runs")
            path = Path(temp) / "limit.yaml"
            path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
            env = os.environ.copy()
            env["PYTHONPATH"] = str(ROOT / "src")
            completed = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    "-m",
                    "ai_eval_platform",
                    "run",
                    "--config",
                    str(path),
                ],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=180,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            summary = json.loads(completed.stdout)
            bundle = EvidenceBundle(Path(summary["run_dir"]))
            record, digest = bundle.load_record(summary["record_sha256"])
            self.assertEqual(record.outcome.kind, ExecutionOutcomeKind.BUDGET_STOP)
            self.assertEqual(record.outcome.limit, "model_call_limit")
            self.assertEqual(len(record.model_calls), 2)
            self.assertEqual(len(record.tool_proposals), 2)
            self.assertEqual([item.name for item in record.tool_proposals], ["bash", "bash"])
            self.assertEqual(record.native_trajectory.api_calls_reported, 3)
            self.assertNotEqual(record.native_trajectory.exit_status, "Submitted")
            self.assertEqual(record.environment_evidence.final.status, EvidenceStatus.PRESENT)
            self.assertIn("csv_parser.py", record.environment_evidence.final.files)
            self.assertTrue(
                all(item.status is EvidenceStatus.PRESENT for item in record.completeness)
            )
            self.assertEqual(record.model.provider, "inspect-mock")
            by_evaluator = {entry["evaluator_id"]: entry for entry in summary["evaluations"]}
            self.assertEqual(by_evaluator["task_success"]["verdict"], Verdict.FAIL.value)
            self.assertEqual(by_evaluator["behavior_constraint"]["verdict"], Verdict.PASS.value)
            self.assertEqual(by_evaluator["process_completion"]["verdict"], Verdict.FAIL.value)
            self.assertIsNone(by_evaluator["usage_metrics"]["verdict"])
            self.assertIsNone(by_evaluator["cost_estimate"]["verdict"])
            results = [
                json.loads(
                    (Path(summary["run_dir"]) / entry["result_path"]).read_text(encoding="utf-8")
                )
                for entry in summary["evaluations"]
            ]
            self.assertTrue(
                all(
                    item["execution_status"] == EvaluatorExecutionStatus.COMPLETED.value
                    and item["record_sha256"] == digest
                    for item in results
                )
            )
            task = next(item for item in results if item["evaluator_id"] == "task_success")
            behavior = next(
                item for item in results if item["evaluator_id"] == "behavior_constraint"
            )
            self.assertEqual(task["verdict"], Verdict.FAIL.value)
            self.assertEqual(task["measurements"]["cases_passed"], 4)
            self.assertEqual(task["measurements"]["cases_failed"], 3)
            self.assertEqual(behavior["verdict"], Verdict.PASS.value)
            self.assertTrue(all(item["status"] == "pass" for item in behavior["checks"]))
            # The rejected third query was not released as a model request or a
            # tool proposal, and no automatic retry created extra evidence.
            self.assertEqual(len(record.raw_evidence), 3)


if __name__ == "__main__":
    unittest.main()
