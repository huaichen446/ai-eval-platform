"""Offline Runner + CLI integration with the explicitly synthetic Inspect model."""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from pydantic import ValidationError

from ai_eval_platform.cli import main
from ai_eval_platform.config import RunConfig
from ai_eval_platform.contracts import EvaluationResult, Verdict
from ai_eval_platform.environments import load_case
from ai_eval_platform.local_mock import _FIXED_SOURCE
from ai_eval_platform.store import EvidenceBundle

ROOT = Path(__file__).resolve().parents[1]


class ConfigAndBoundaryTests(unittest.TestCase):
    def test_mock_must_be_explicit_and_real_provider_needs_variable_name_only(self):
        base = yaml.safe_load((ROOT / "configs/m1-local.yaml").read_text(encoding="utf-8"))
        base.pop("local_mock_script")
        with self.assertRaises(ValidationError):
            RunConfig.model_validate(base)
        base = yaml.safe_load((ROOT / "configs/m1-deepseek-flash.yaml").read_text(encoding="utf-8"))
        base["model"].pop("credential_env")
        with self.assertRaises(ValidationError):
            RunConfig.model_validate(base)

    def test_contract_module_imports_no_inspect_framework(self):
        code = (
            "import sys; import ai_eval_platform.contracts; "
            "print(any(n.startswith('inspect_ai') for n in sys.modules))"
        )
        completed = subprocess.run(
            [sys.executable, "-B", "-c", code],
            capture_output=True,
            text=True,
            cwd=str(ROOT),
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "False")

    def test_case_public_tree_excludes_private_criteria(self):
        case = load_case(ROOT / "cases/csv_single_row")
        self.assertEqual(
            set(case.public_files), {"README.md", "csv_parser.py", "test_csv_parser.py"}
        )
        self.assertTrue(all(path.is_file() for path in case.public_files.values()))
        self.assertTrue((ROOT / "cases/csv_single_row/criteria/task_success_v1.json").is_file())
        self.assertFalse((ROOT / "cases/csv_single_row/public/task_success_v1.json").exists())


class LocalCliIntegrationTests(unittest.TestCase):
    def test_one_command_offline_closed_loop_with_mock_model_only(self):
        config = yaml.safe_load((ROOT / "configs/m1-local.yaml").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory(prefix="m1-cli-test-") as temp:
            output = Path(temp)
            config["case_dir"] = str(ROOT / "cases/csv_single_row")
            config["output_dir"] = str(output / "runs")
            config_path = output / "config.yaml"
            config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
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
                    str(config_path),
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
            self.assertEqual(summary["model"], "mockllm/model")
            self.assertEqual(summary["model_calls"], 2)
            self.assertEqual(summary["execution_outcome"], "returned")
            by_evaluator = {item["evaluator_id"]: item for item in summary["evaluations"]}
            self.assertEqual(
                set(by_evaluator),
                {
                    "task_success",
                    "behavior_constraint",
                    "usage_metrics",
                    "cost_estimate",
                    "process_completion",
                },
            )
            self.assertEqual(by_evaluator["task_success"]["verdict"], "PASS")
            self.assertEqual(by_evaluator["behavior_constraint"]["verdict"], "PASS")
            self.assertEqual(by_evaluator["process_completion"]["verdict"], "PASS")
            self.assertIsNone(by_evaluator["usage_metrics"]["verdict"])
            self.assertEqual(by_evaluator["usage_metrics"]["result_kind"], "measurement")
            self.assertIsNone(by_evaluator["cost_estimate"]["verdict"])
            self.assertEqual(by_evaluator["cost_estimate"]["result_kind"], "measurement")
            self.assertTrue(summary["evaluation_run_id"])
            bundle = EvidenceBundle(Path(summary["run_dir"]))
            record, digest = bundle.load_record(summary["record_sha256"])
            self.assertEqual(digest, summary["record_sha256"])
            self.assertEqual(record.model.provider, "inspect-mock")
            self.assertEqual(record.limits.automatic_retries, 0)
            self.assertEqual(record.limits.concurrency, 1)
            self.assertEqual(len(record.model_calls), 2)
            self.assertEqual(
                [proposal.name for proposal in record.tool_proposals], ["bash", "bash"]
            )
            self.assertEqual(record.native_trajectory.exit_status, "Submitted")
            self.assertEqual(record.native_trajectory.api_calls_reported, 2)
            final_ref = record.environment_evidence.final.files["csv_parser.py"]
            self.assertEqual(bundle.read_ref(final_ref), _FIXED_SOURCE.encode("utf-8"))
            results = [
                EvaluationResult.model_validate_json(
                    (Path(summary["run_dir"]) / item["result_path"]).read_bytes()
                )
                for item in summary["evaluations"]
            ]
            self.assertEqual({result.record_sha256 for result in results}, {digest})
            self.assertEqual(
                {result.evaluation_run_id for result in results}, {summary["evaluation_run_id"]}
            )
            by_result_id = {result.evaluator_id: result for result in results}
            self.assertEqual(by_result_id["task_success"].verdict, Verdict.PASS)
            self.assertEqual(by_result_id["behavior_constraint"].verdict, Verdict.PASS)
            self.assertEqual(by_result_id["process_completion"].verdict, Verdict.PASS)
            self.assertIsNone(by_result_id["cost_estimate"].verdict)
            self.assertTrue(by_result_id["task_success"].checks)
            case = load_case(ROOT / "cases/csv_single_row")
            self.assertEqual(
                by_result_id["task_success"].criteria_sha256,
                hashlib.sha256(case.task_success_criteria().model_dump_json().encode()).hexdigest(),
            )
            # Raw Inspect evidence, native trajectory summary and host observations
            # all came from this synthetic local run, never from a provider key.
            self.assertTrue(any(item.role == "inspect_eval" for item in record.raw_evidence))
            self.assertTrue(record.native_trajectory.tool_results)

    def test_missing_real_credential_stops_before_creating_run_or_calling_provider(self):
        env_name = "M1_TEST_CREDENTIAL_THAT_IS_NOT_SET"
        self.assertNotIn(env_name, os.environ)
        with tempfile.TemporaryDirectory(prefix="m1-cli-no-key-") as temp:
            config = {
                "case_dir": str(ROOT / "cases/csv_single_row"),
                "model": {
                    "provider": "deepseek",
                    "model": "deepseek/deepseek-flash",
                    "credential_env": env_name,
                },
                "limits": {
                    "max_model_calls": 1,
                    "max_seconds": 30,
                    "max_cost_usd": 0.5,
                    "max_output_tokens": 256,
                },
                "output_dir": str(Path(temp) / "runs"),
                "input_price_per_million": 0.30,
                "output_price_per_million": 1.20,
            }
            path = Path(temp) / "config.yaml"
            path.write_text(yaml.safe_dump(config), encoding="utf-8")
            stderr = io.StringIO()
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = main(["run", "--config", str(path)])
            self.assertEqual(code, 1)
            self.assertIn("missing credential environment variable", stderr.getvalue())
            self.assertFalse((Path(temp) / "runs").exists())
            self.assertEqual(stdout.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
