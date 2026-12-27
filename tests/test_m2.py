"""M2 contracts: suites, evaluator registration, re-evaluation and summaries."""

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml
from pydantic import BaseModel, ValidationError

from ai_eval_platform.contracts import (
    CostAccountingCriteria,
    EvaluationCheck,
    EvaluationMethod,
    EvaluationResult,
    EvaluationResultKind,
    EvaluatorExecutionStatus,
    EvaluatorSpec,
    MetricValue,
    ProcessCompletionCriteria,
    TestSuiteCaseRef,
    Usage,
    UsageMetricsCriteria,
    Verdict,
)
from ai_eval_platform.cli import main
from ai_eval_platform.environments import load_case
from ai_eval_platform.evaluation import (
    EvaluationRequest,
    EvaluatorRegistry,
    aggregate_evaluation_run,
    builtin_registry,
    compare_evaluation_runs,
    evaluate_record,
    reevaluate_record,
)
from ai_eval_platform.evaluators.common import (
    completed_result,
    criteria_sha256,
    new_result_id,
)
from ai_eval_platform.evaluators.cost_estimate import evaluate_cost_estimate
from ai_eval_platform.evaluators.usage_metrics import evaluate_usage_metrics
from ai_eval_platform.store import EvidenceBundle
from ai_eval_platform.suite import load_suite

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/m0_real_bundle"
CRITERIA = ROOT / "cases/csv_single_row/criteria"


class _BundleCase(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="m2-test-")))
        self.root = self.temp / "bundle"
        shutil.copytree(FIXTURE, self.root)
        self.bundle = EvidenceBundle(self.root)
        self.record, self.digest = self.bundle.load_record()
        self.case = load_case(ROOT / "cases/csv_single_row")
        self.registry = builtin_registry()


class SuiteTests(unittest.TestCase):
    def test_versioned_suite_loads_with_tags_and_applicability(self):
        suite = load_suite(ROOT / "suites/m2-core.yaml")
        self.assertEqual(suite.spec.id, "m2-core")
        self.assertEqual(suite.spec.version, "1")
        ref = suite.spec.cases[0]
        self.assertEqual(ref.id, "csv_single_row")
        self.assertEqual(ref.scenario, "normal")
        self.assertEqual({"state_repair", "quoted_csv_fields", "tool_use"}, set(ref.capabilities))
        self.assertEqual(ref.environment_variant, "isolated-default")
        self.assertEqual(len(ref.applicable_evaluators), 5)
        self.assertIn("csv_single_row@1", suite.cases)

    def test_suite_rejects_mismatched_version_or_tags(self):
        raw = yaml.safe_load((ROOT / "suites/m2-core.yaml").read_text("utf-8"))
        bad = self.enterContext(
            tempfile.TemporaryDirectory(prefix=".m2-suite-bad-", dir=ROOT / "suites")
        )
        suite_dir = Path(bad) / "suites"
        suite_dir.mkdir()
        raw["cases"][0]["path"] = str(ROOT / "cases/csv_single_row")
        raw["cases"][0]["version"] = "999"
        path = suite_dir / "bad.yaml"
        path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "case identity mismatch"):
            load_suite(path, allowed_root=ROOT)
        raw["cases"][0]["version"] = "1"
        raw["cases"][0]["capabilities"] = ["changed"]
        path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "capability tags mismatch"):
            load_suite(path, allowed_root=ROOT)

    def test_scenario_vocabulary_is_explicit(self):
        for scenario in ("normal", "constraint", "controlled_fault"):
            ref = TestSuiteCaseRef(
                id="x", version="1", path="x", scenario=scenario, capabilities=("tag",)
            )
            self.assertEqual(ref.scenario, scenario)
        with self.assertRaises(ValidationError):
            TestSuiteCaseRef(id="x", version="1", path="x", scenario="unknown")  # type: ignore[arg-type]

    def test_suite_supports_normal_constraint_and_controlled_fault_scenario_tags(self):
        with tempfile.TemporaryDirectory(prefix="m2-suite-scenarios-") as temp:
            root = Path(temp)
            refs = []
            for scenario in ("normal", "constraint", "controlled_fault"):
                dest = root / "cases" / scenario
                shutil.copytree(ROOT / "cases/csv_single_row", dest)
                raw_case = yaml.safe_load((dest / "case.yaml").read_text("utf-8"))
                raw_case["id"] = f"csv_{scenario}"
                raw_case["scenario"] = scenario
                raw_case["capabilities"] = [f"{scenario}_tag"]
                (dest / "case.yaml").write_text(yaml.safe_dump(raw_case), encoding="utf-8")
                refs.append(
                    {
                        "id": raw_case["id"],
                        "version": "1",
                        "path": f"../cases/{scenario}",
                        "scenario": scenario,
                        "capabilities": [f"{scenario}_tag"],
                        "environment_variant": "default",
                        "applicable_evaluators": ["behavior_constraint@1"],
                    }
                )
            (root / "suites").mkdir()
            manifest = root / "suites/scenarios.yaml"
            manifest.write_text(
                yaml.safe_dump(
                    {
                        "schema_version": "m2.0",
                        "id": "scenario-probe",
                        "version": "1",
                        "description": "loader probe",
                        "cases": refs,
                    }
                ),
                encoding="utf-8",
            )
            suite = load_suite(manifest, allowed_root=root)
            self.assertEqual(
                {item.scenario for item in suite.spec.cases},
                {"normal", "constraint", "controlled_fault"},
            )
            self.assertEqual(len(suite.cases), 3)


class MeasurementTests(_BundleCase):
    def test_usage_metrics_have_units_and_never_use_business_verdict(self):
        criteria = UsageMetricsCriteria.model_validate_json(
            (CRITERIA / "usage_metrics_v1.json").read_bytes()
        )
        result = evaluate_usage_metrics(self.record, self.digest, criteria)
        self.assertEqual(result.execution_status, EvaluatorExecutionStatus.COMPLETED)
        self.assertIsNone(result.verdict)
        self.assertEqual(result.result_kind, EvaluationResultKind.MEASUREMENT)
        metrics = {metric.name: metric for metric in result.metrics}
        self.assertEqual(metrics["model_calls"].value, 10)
        self.assertEqual(metrics["model_calls"].unit, "calls")
        self.assertEqual(metrics["input_tokens_non_cached"].value, 4612)
        self.assertEqual(metrics["cache_read_tokens"].value, 35200)
        self.assertEqual(metrics["input_tokens_non_cached"].unit, "tokens")
        self.assertEqual(metrics["execution_elapsed_seconds"].unit, "seconds")
        self.assertEqual(metrics["recorded_cost_usd"].unit, "USD")

    def test_cost_formula_is_explicit_and_does_not_treat_recorded_value_as_invoice(self):
        criteria = CostAccountingCriteria.model_validate_json(
            (CRITERIA / "cost_estimate_v1.json").read_bytes()
        )
        result = evaluate_cost_estimate(self.record, self.digest, criteria)
        metrics = {metric.name: metric for metric in result.metrics}
        self.assertEqual(result.result_kind, EvaluationResultKind.MEASUREMENT)
        self.assertIsNone(result.verdict)
        self.assertAlmostEqual(metrics["input_cost_usd"].value, 0.0013836, places=12)
        self.assertAlmostEqual(metrics["cache_read_cost_usd"].value, 0.0002112, places=12)
        self.assertAlmostEqual(metrics["output_cost_usd"].value, 0.0036696, places=12)
        self.assertAlmostEqual(metrics["estimated_cost_usd"].value, 0.0052644, places=12)
        self.assertIn("not an invoice", metrics["estimated_cost_usd"].basis)
        self.assertEqual(metrics["estimated_cost_usd"].unit, "USD")

    def test_historical_m1_real_usage_is_recomputed_with_actual_cache_price(self):
        usage = Usage(
            model_calls=6,
            input_tokens=1801,
            cache_read_tokens=11136,
            output_tokens=831,
            reasoning_tokens=0,
            total_tokens=13768,
            cost_usd=0.0048783,
        )
        record = self.record.model_copy(update={"usage": usage})
        criteria = CostAccountingCriteria.model_validate_json(
            (CRITERIA / "cost_estimate_v1.json").read_bytes()
        )
        result = evaluate_cost_estimate(record, self.digest, criteria)
        metrics = {metric.name: metric for metric in result.metrics}
        self.assertAlmostEqual(metrics["estimated_cost_usd"].value, 0.001604316, places=12)
        self.assertNotAlmostEqual(
            metrics["estimated_cost_usd"].value, record.usage.cost_usd, places=6
        )

    def test_missing_usage_is_null_and_flagged_not_zero(self):
        record = self.record.model_copy(update={"usage": Usage()})
        cost = evaluate_cost_estimate(
            record,
            self.digest,
            CostAccountingCriteria.model_validate_json(
                (CRITERIA / "cost_estimate_v1.json").read_bytes()
            ),
        )
        values = {metric.name: metric.value for metric in cost.metrics}
        self.assertIsNone(values["estimated_cost_usd"])
        self.assertIn("usage.input_tokens", cost.missing_evidence)


class RegistryTests(_BundleCase):
    def test_new_evaluator_can_be_registered_and_run_without_runner_changes(self):
        class FlagCriteria(BaseModel):
            id: str
            version: str
            passes: bool

        class FlagEvaluator:
            spec = EvaluatorSpec(
                id="flag_check",
                version="1",
                title="Test-only independently registered check",
                dimension="test_flag",
                method=EvaluationMethod.RULE_BASED,
            )
            criteria_type = FlagCriteria

            def applicable(self, record, criteria):
                return True

            def evaluate(self, record, record_sha256, criteria, bundle):
                rid = new_result_id("flag_check")
                return completed_result(
                    result_id=rid,
                    record_id=record.record_id,
                    record_sha256=record_sha256,
                    evaluator_id="flag_check",
                    evaluator_version="1",
                    criteria_id=criteria.id,
                    criteria_version=criteria.version,
                    criteria_sha256=criteria_sha256(criteria),
                    dimension="test_flag",
                    method=EvaluationMethod.RULE_BASED,
                    verdict=Verdict.PASS if criteria.passes else Verdict.FAIL,
                    summary="test-only evaluator",
                    checks=[
                        EvaluationCheck(name="flag", status="pass" if criteria.passes else "fail")
                    ],
                )

        registry = EvaluatorRegistry()
        registry.register(FlagEvaluator())
        criteria = FlagCriteria(id="flag.criterion", version="1", passes=True)
        outcome = evaluate_record(
            self.record,
            self.digest,
            self.bundle,
            (EvaluationRequest("flag_check", "1", criteria),),
            registry,
            mode="initial",
        )
        self.assertEqual(len(outcome.results), 1)
        self.assertEqual(outcome.results[0].evaluator_id, "flag_check")
        self.assertEqual(outcome.results[0].verdict, Verdict.PASS)
        self.assertEqual(
            self.bundle.load_evaluation_run(outcome.run.evaluation_run_id)[0], outcome.run
        )
        with self.assertRaisesRegex(ValueError, "already registered"):
            registry.register(FlagEvaluator())
        with self.assertRaises(KeyError):
            registry.get("unknown", "1")

    def test_same_evaluator_id_can_have_an_independent_new_version(self):
        class UsageMetricsV2:
            spec = EvaluatorSpec(
                id="usage_metrics",
                version="2",
                title="versioned measurement probe",
                dimension="efficiency",
                method=EvaluationMethod.METRIC_EXTRACTION,
                result_kind=EvaluationResultKind.MEASUREMENT,
            )
            criteria_type = UsageMetricsCriteria

            def applicable(self, record, criteria):
                return True

            def evaluate(self, record, record_sha256, criteria, bundle):
                original = evaluate_usage_metrics(record, record_sha256, criteria)
                return original.model_copy(
                    update={"evaluator_version": "2", "evaluation_run_id": None}
                )

        self.registry.register(UsageMetricsV2())
        criteria = UsageMetricsCriteria(id="usage.criterion", version="1")
        outcome = evaluate_record(
            self.record,
            self.digest,
            self.bundle,
            (
                EvaluationRequest("usage_metrics", "1", criteria),
                EvaluationRequest("usage_metrics", "2", criteria),
            ),
            self.registry,
            mode="reevaluation",
            reason="version coexistence probe",
        )
        self.assertEqual(
            [(item.evaluator_id, item.evaluator_version) for item in outcome.results],
            [("usage_metrics", "1"), ("usage_metrics", "2")],
        )
        self.assertEqual(len({item.result_id for item in outcome.results}), 2)
        self.assertEqual({item.record_sha256 for item in outcome.results}, {self.digest})
        self.assertEqual(
            {item.criteria_sha256 for item in outcome.results}, {criteria_sha256(criteria)}
        )

    def test_not_applicable_is_a_completed_assessment_excluded_from_decisive_rate(self):
        criteria = ProcessCompletionCriteria(id="no.policy", version="1", expected_exit_status=None)
        outcome = evaluate_record(
            self.record,
            self.digest,
            self.bundle,
            (EvaluationRequest("process_completion", "1", criteria),),
            self.registry,
            mode="initial",
        )
        result = outcome.results[0]
        self.assertEqual(result.execution_status, EvaluatorExecutionStatus.COMPLETED)
        self.assertEqual(result.verdict, Verdict.NOT_APPLICABLE)
        aggregate = aggregate_evaluation_run(self.bundle, outcome.run.evaluation_run_id)
        self.assertEqual(aggregate["verdict_counts"]["NOT_APPLICABLE"], 1)
        self.assertEqual(aggregate["applicable_assessments"], 0)
        self.assertEqual(aggregate["decisive_judgments"], 0)
        self.assertIsNone(aggregate["rates"]["decisive_over_applicable"])

    def test_unexpected_evaluator_exception_is_error_and_other_result_survives(self):
        class BrokenEvaluator:
            spec = EvaluatorSpec(
                id="broken",
                version="1",
                title="failure probe",
                dimension="probe",
                method=EvaluationMethod.RULE_BASED,
            )
            criteria_type = UsageMetricsCriteria

            def applicable(self, record, criteria):
                return True

            def evaluate(self, record, record_sha256, criteria, bundle):
                raise RuntimeError("evaluator bug")

        registry = builtin_registry()
        registry.register(BrokenEvaluator())
        criteria = UsageMetricsCriteria(id="c", version="1")
        outcome = evaluate_record(
            self.record,
            self.digest,
            self.bundle,
            (
                EvaluationRequest("broken", "1", criteria),
                EvaluationRequest("usage_metrics", "1", criteria),
            ),
            registry,
            mode="initial",
        )
        self.assertEqual(outcome.results[0].execution_status, EvaluatorExecutionStatus.ERROR)
        self.assertIsNone(outcome.results[0].verdict)
        self.assertEqual(outcome.results[1].result_kind, EvaluationResultKind.MEASUREMENT)
        aggregate = aggregate_evaluation_run(self.bundle, outcome.run.evaluation_run_id)
        self.assertEqual(aggregate["evaluator_errors"], 1)
        self.assertEqual(aggregate["result_count"], 2)


class ReEvaluationTests(_BundleCase):
    def _initial_all(self):
        requests = self.registry.requests_for_case(self.case)
        return evaluate_record(
            self.record, self.digest, self.bundle, requests, self.registry, mode="initial"
        )

    def test_offline_reevaluation_keeps_old_values_and_does_not_call_runner(self):
        initial = self._initial_all()
        initial_map = {
            "record": (self.root / "execution-record.json").read_bytes(),
            "results": {
                path.name: path.read_bytes()
                for path in sorted((self.root / "evaluations").glob("*.json"))
            },
            "run": (self.root / initial.run_ref.path).read_bytes(),
        }
        with patch(
            "ai_eval_platform.runner.InspectRunner.run",
            side_effect=AssertionError("SUT must not run"),
        ):
            updated = reevaluate_record(
                self.bundle,
                self.case,
                self.registry,
                reason="M2 offline cost and efficiency metrics",
                evaluator_selector={"usage_metrics@1", "cost_estimate@1"},
            )
        self.assertEqual(updated.run.mode, "reevaluation")
        self.assertEqual(updated.run.record_sha256, self.digest)
        self.assertNotEqual(updated.run.evaluation_run_id, initial.run.evaluation_run_id)
        self.assertEqual(len(updated.results), 2)
        self.assertEqual(
            {item.result_kind for item in updated.results}, {EvaluationResultKind.MEASUREMENT}
        )
        for result in updated.results:
            self.assertEqual(result.record_sha256, self.digest)
            self.assertEqual(result.evaluation_run_id, updated.run.evaluation_run_id)
        self.assertEqual((self.root / "execution-record.json").read_bytes(), initial_map["record"])
        for name, raw in initial_map["results"].items():
            self.assertEqual((self.root / "evaluations" / name).read_bytes(), raw)
        self.assertEqual((self.root / initial.run_ref.path).read_bytes(), initial_map["run"])
        old_ids = {item.result_id for item in initial.results}
        self.assertTrue(old_ids.isdisjoint(item.result_id for item in updated.results))
        self.assertEqual(len(self.bundle.load_evaluation_run(initial.run.evaluation_run_id)[1]), 5)

        first_aggregate = aggregate_evaluation_run(self.bundle, initial.run.evaluation_run_id)
        second_aggregate = aggregate_evaluation_run(self.bundle, updated.run.evaluation_run_id)
        self.assertEqual(first_aggregate["record_sha256"], self.digest)
        self.assertEqual(second_aggregate["record_sha256"], self.digest)
        self.assertEqual(first_aggregate["assessments_total"], 3)
        self.assertEqual(first_aggregate["measurements_total"], 2)
        self.assertEqual(second_aggregate["assessments_total"], 0)
        self.assertEqual(second_aggregate["measurements_total"], 2)
        self.assertEqual(second_aggregate["verdict_counts"]["PASS"], 0)
        # Price basis is explicit and independent of the historical cost estimate.
        cost = next(item for item in updated.results if item.evaluator_id == "cost_estimate")
        values = {metric.name: metric.value for metric in cost.metrics}
        self.assertAlmostEqual(values["estimated_cost_usd"], 0.0052644, places=12)
        self.assertIn("not an invoice", cost.metrics[-1].basis)
        comparison = compare_evaluation_runs(
            self.bundle,
            initial.run.evaluation_run_id,
            self.bundle,
            updated.run.evaluation_run_id,
            left_label="initial",
            right_label="reevaluated",
        )
        self.assertFalse(comparison["comparable"])
        self.assertIn(
            "evaluator versions or criteria digests differ", comparison["comparability_warnings"]
        )
        self.assertIn("metric_values", comparison)

    def test_same_record_can_have_second_initial_evaluation_run(self):
        first = evaluate_record(
            self.record,
            self.digest,
            self.bundle,
            (self.registry.requests_for_case(self.case)[2],),
            self.registry,
            mode="initial",
        )
        second = evaluate_record(
            self.record,
            self.digest,
            self.bundle,
            (self.registry.requests_for_case(self.case)[2],),
            self.registry,
            mode="initial",
        )
        self.assertNotEqual(first.run.evaluation_run_id, second.run.evaluation_run_id)
        comparison = compare_evaluation_runs(
            self.bundle,
            first.run.evaluation_run_id,
            self.bundle,
            second.run.evaluation_run_id,
        )
        self.assertTrue(comparison["comparable"])
        self.assertEqual(comparison["comparability_warnings"], [])


class BackwardCompatibilityTests(unittest.TestCase):
    def test_fixture_execution_record_stays_m1_schema_when_read_by_m2(self):
        bundle = EvidenceBundle(FIXTURE)
        record, _ = bundle.load_record()
        self.assertEqual(record.schema_version, "m1.0")
        self.assertEqual(len(record.model_calls), 10)

    def test_m1_assessment_json_is_readable_without_new_fields(self):
        data = {
            "schema_version": "m1.0",
            "result_id": "old",
            "record_id": "r",
            "record_sha256": "a" * 64,
            "created_at": "2026-12-26T00:00:00Z",
            "evaluator_id": "task_success",
            "evaluator_version": "1",
            "criteria_id": "c",
            "criteria_version": "1",
            "criteria_sha256": "b" * 64,
            "dimension": "task_success",
            "execution_status": "completed",
            "verdict": "PASS",
            "summary": "old",
        }
        result = EvaluationResult.model_validate(data)
        self.assertEqual(result.schema_version, "m1.0")
        self.assertEqual(result.result_kind, EvaluationResultKind.ASSESSMENT)

    def test_measurement_cannot_carry_verdict_or_be_empty(self):
        with self.assertRaises(ValidationError):
            EvaluationResult(
                result_id="r",
                record_id="x",
                record_sha256="a" * 64,
                created_at="2026-12-26T00:00:00Z",
                evaluator_id="e",
                evaluator_version="1",
                criteria_id="c",
                criteria_version="1",
                criteria_sha256="b" * 64,
                dimension="cost",
                result_kind="measurement",
                execution_status="completed",
                verdict="PASS",
                summary="invalid",
                metrics=[MetricValue(name="x", value=1, unit="USD", basis="test")],
            )
        with self.assertRaises(ValidationError):
            EvaluationResult(
                result_id="r",
                record_id="x",
                record_sha256="a" * 64,
                created_at="2026-12-26T00:00:00Z",
                evaluator_id="e",
                evaluator_version="1",
                criteria_id="c",
                criteria_version="1",
                criteria_sha256="b" * 64,
                dimension="cost",
                result_kind="measurement",
                execution_status="completed",
                summary="invalid",
            )


class M2CliTests(unittest.TestCase):
    def test_cli_reevaluates_aggregates_compares_and_validates_suite(self):
        with tempfile.TemporaryDirectory(prefix="m2-cli-") as temp:
            bundle_dir = Path(temp) / "bundle"
            shutil.copytree(FIXTURE, bundle_dir)
            before = (bundle_dir / "execution-record.json").read_bytes()
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                code = main(
                    [
                        "reevaluate",
                        "--record",
                        str(bundle_dir),
                        "--case",
                        str(ROOT / "cases/csv_single_row"),
                        "--reason",
                        "M2 CLI offline verification",
                        "--evaluators",
                        "usage_metrics@1,cost_estimate@1",
                    ]
                )
            self.assertEqual(code, 0)
            reevaluated = json.loads(output.getvalue())
            self.assertEqual(reevaluated["mode"], "reevaluation")
            self.assertEqual(reevaluated["record_sha256"], EvidenceBundle(FIXTURE).load_record()[1])
            self.assertEqual(len(reevaluated["results"]), 2)
            self.assertEqual((bundle_dir / "execution-record.json").read_bytes(), before)
            run_id = reevaluated["evaluation_run_id"]

            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                code = main(["aggregate", "--record", str(bundle_dir), "--evaluation-run", run_id])
            self.assertEqual(code, 0)
            aggregate = json.loads(output.getvalue())
            self.assertEqual(aggregate["result_count"], 2)
            self.assertEqual(aggregate["measurements_total"], 2)
            self.assertEqual(aggregate["assessments_total"], 0)
            self.assertEqual(aggregate["evaluator_errors"], 0)
            self.assertIn("decisive_over_applicable", aggregate["rates"])
            self.assertTrue(
                any(item["name"] == "estimated_cost_usd" for item in aggregate["metrics"])
            )

            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                code = main(
                    [
                        "compare",
                        "--left-record",
                        str(bundle_dir),
                        "--left-evaluation-run",
                        run_id,
                        "--right-record",
                        str(bundle_dir),
                        "--right-evaluation-run",
                        run_id,
                    ]
                )
            self.assertEqual(code, 0)
            comparison = json.loads(output.getvalue())
            self.assertTrue(comparison["comparable"])
            self.assertEqual(comparison["left"]["record_sha256"], reevaluated["record_sha256"])

            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                code = main(["suite", "validate", "--manifest", str(ROOT / "suites/m2-core.yaml")])
            self.assertEqual(code, 0)
            validated = json.loads(output.getvalue())
            self.assertTrue(validated["valid"])
            self.assertEqual(validated["version"], "1")
            self.assertEqual(validated["cases"][0]["scenario"], "normal")


class IsolationCliTests(unittest.TestCase):
    def test_two_independent_local_executions_start_from_same_fresh_fixture(self):
        raw = yaml.safe_load((ROOT / "configs/m1-local.yaml").read_text("utf-8"))
        original = (ROOT / "cases/csv_single_row/public/csv_parser.py").read_bytes()
        original_digest = hashlib.sha256(original).hexdigest()
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src")
        with tempfile.TemporaryDirectory(prefix="m2-isolation-") as temp:
            raw["output_dir"] = str(Path(temp) / "runs")
            raw["case_dir"] = str(ROOT / "cases/csv_single_row")
            config = Path(temp) / "local.yaml"
            config.write_text(yaml.safe_dump(raw), encoding="utf-8")
            observed = []
            for _ in range(2):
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
                        str(config),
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
                self.assertEqual(digest, summary["record_sha256"])
                initial = record.environment_evidence.initial.files["csv_parser.py"]
                final = record.environment_evidence.final.files["csv_parser.py"]
                self.assertEqual(initial.sha256, original_digest)
                self.assertNotEqual(final.sha256, initial.sha256)
                self.assertEqual(
                    hashlib.sha256(bundle.read_ref(initial)).hexdigest(), original_digest
                )
                self.assertEqual(
                    bundle.read_ref(record.environment_evidence.initial.files["README.md"]),
                    (ROOT / "cases/csv_single_row/public/README.md").read_bytes(),
                )
                observed.append(
                    (record.record_id, str(Path(summary["run_dir"])), final.sha256, digest)
                )
            self.assertEqual(len({item[0] for item in observed}), 2)
            self.assertEqual(len({item[1] for item in observed}), 2)
            self.assertEqual(len({item[3] for item in observed}), 2)


if __name__ == "__main__":
    unittest.main()
