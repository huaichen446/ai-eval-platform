"""Focused round-three tests: shared Model Factor, per-level prices and scoped comparison."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_eval_platform.adapters.agentdojo import run_agentdojo_case
from ai_eval_platform.contracts import (
    AttemptLimits,
    ExecutionIdentity,
    ModelSpec,
)
from ai_eval_platform.environments import load_executable_case
from ai_eval_platform.evaluation import builtin_registry, evaluate_record
from ai_eval_platform.experiment import build_trial_plans, load_experiment_config
from ai_eval_platform.reporting import _model_comparison
from ai_eval_platform.store import EvidenceBundle
from ai_eval_platform.suite import load_suite
from test_m4_gateway import FAKE_PROVIDER_KEY, FakeOpenAIUpstream

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "suites/dogfooding-multimodel-v3.yaml"
REAL = ROOT / "configs/dogfooding-multimodel-v3-real.yaml"


class ModelFactorTests(unittest.TestCase):
    def test_one_case_set_expands_to_paired_models_for_both_adapters(self):
        suite = load_suite(SUITE)
        config = load_experiment_config(REAL)
        plans = build_trial_plans(config, suite, builtin_registry(), run_id="multimodel-plan-test")
        self.assertEqual(len(suite.spec.cases), 4)
        self.assertIsNone(suite.spec.environment_factor)
        self.assertEqual(
            [level.id for level in suite.spec.model_factor.levels],
            ["deepseek-flash", "deepseek-v4-pro"],
        )
        self.assertEqual(len(plans), 16)
        self.assertEqual(len({plan.case_id for plan in plans}), 4)
        for case_id in {plan.case_id for plan in plans}:
            for level in ("deepseek-flash", "deepseek-v4-pro"):
                selected = [p for p in plans if p.case_id == case_id and p.model_level == level]
                self.assertEqual([p.repeat_index for p in selected], [1, 2])
                self.assertTrue(all(p.status == "queued" for p in selected))
        self.assertTrue(all(p.model_factor == "model" for p in plans))
        self.assertTrue(all(p.environment_factor is None for p in plans))
        self.assertEqual(
            {p.case_id for p in plans if p.model_spec["provider"] == "deepseek"},
            {"csv_single_row", "csv_unquoted_regressions"},
        )
        self.assertEqual(
            {p.case_id for p in plans if p.model_spec["provider"] == "agentdojo-gateway"},
            {"agentdojo_workspace_calendar_invitees", "agentdojo_workspace_lunch_event"},
        )
        by_level = {
            level.id: (
                level.prices.input_price_per_million,
                level.prices.output_price_per_million,
                level.prices.cache_read_price_per_million,
            )
            for level in suite.spec.model_factor.levels
        }
        # Official 2026-12-27 USD pricing page peak rows: Flash .30/1.20/.006, V4-Pro 1.32/3.96/.044.
        self.assertEqual(
            by_level,
            {"deepseek-flash": (0.30, 1.20, 0.006), "deepseek-v4-pro": (1.32, 3.96, 0.044)},
        )
        for plan in plans:
            expected_model = (
                "deepseek-v4-pro" if plan.model_level == "deepseek-v4-pro" else "deepseek-flash"
            )
            self.assertIn(expected_model, plan.model_spec["model"])
            self.assertEqual(plan.model_spec["parameters"]["reasoning_effort"], "none")
            if plan.model_spec["provider"] == "deepseek":
                self.assertEqual(plan.model_spec["parameters"]["max_tokens"], 2048)
                self.assertEqual(
                    plan.model_prices["input_price_per_million"],
                    1.32 if expected_model == "deepseek-v4-pro" else 0.30,
                )
                self.assertEqual(
                    plan.model_prices["output_price_per_million"],
                    3.96 if expected_model == "deepseek-v4-pro" else 1.20,
                )
            else:
                self.assertEqual(plan.model_spec["model"], expected_model)
                self.assertEqual(
                    plan.model_prices["cache_read_price_per_million"],
                    0.044 if expected_model == "deepseek-v4-pro" else 0.006,
                )
        envelope = config.execution_envelope(plans)
        self.assertTrue(envelope["enforced"])
        self.assertEqual(envelope["planned_trials"], 16)
        self.assertEqual(envelope["worst_case_execution_attempts"], 16)
        self.assertEqual(envelope["max_attempts_per_trial"], 1)
        self.assertEqual(envelope["per_attempt_max_model_calls"], 10)
        self.assertEqual(envelope["per_attempt_max_seconds"], 300)
        self.assertEqual(envelope["per_attempt_max_cost_usd"], 0.5)
        self.assertEqual(envelope["per_attempt_automatic_retries"], 0)
        self.assertEqual(envelope["worst_case_model_calls"], 160)
        self.assertEqual(envelope["worst_case_cost_usd"], 8.0)
        self.assertEqual(envelope["worker_concurrency"], 2)

    def test_legacy_plan_keeps_base_model_before_factor_assignment(self):
        suite = load_suite(ROOT / "suites/m3-offline-batch.yaml")
        config = load_experiment_config(ROOT / "configs/m3-real-batch.yaml")
        plans = build_trial_plans(config, suite, builtin_registry(), run_id="legacy-plan-test")
        self.assertEqual(len(plans), 3)
        self.assertTrue(all(p.model_factor is None and p.model_level is None for p in plans))
        self.assertEqual(plans[0].model_spec["provider"], "deepseek")
        self.assertEqual(plans[0].model_spec["model"], "deepseek/deepseek-flash")
        self.assertEqual(plans[0].model_prices["input_price_per_million"], 0.30)
        self.assertEqual(plans[0].environment_id, "csv_fixture")

    def test_v4_pro_gateway_receives_common_params_and_records_peak_priced_usage(self):
        case = load_executable_case(ROOT / "cases/agentdojo_workspace_calendar_invitees")
        model = ModelSpec.model_validate(
            {
                "provider": "agentdojo-gateway",
                "model": "deepseek-v4-pro",
                "credential_env": "DEEPSEEK_API_KEY",
                "parameters": {"reasoning_effort": "none", "upstream_base_url": ""},
            }
        )
        limits = AttemptLimits(
            max_model_calls=10,
            max_seconds=300,
            max_cost_usd=0.5,
            max_output_tokens=2048,
            concurrency=1,
            automatic_retries=0,
        )
        with (
            tempfile.TemporaryDirectory(prefix="model-factor-v3-") as temp,
            FakeOpenAIUpstream(response_model="deepseek-v4-pro") as fake,
        ):
            model = model.model_copy(
                update={
                    "parameters": {"reasoning_effort": "none", "upstream_base_url": fake.base_url}
                }
            )
            bundle = EvidenceBundle(Path(temp) / "pro-fake", create=True)
            identity = ExecutionIdentity(
                run_id="multimodel-test",
                trial_id="multimodel-test-pro",
                attempt_id="multimodel-attempt-pro",
                test_case_id=case.id,
                test_case_version=case.version,
                sut_id=case.sut_id,
                sut_version=case.sut_version,
                environment_id=case.environment_id,
                environment_version=case.environment_version,
            )
            with patch.dict(os.environ, {"DEEPSEEK_API_KEY": FAKE_PROVIDER_KEY}):
                record, digest = run_agentdojo_case(
                    case,
                    model,
                    limits,
                    bundle,
                    identity,
                    input_price_per_million=1.32,
                    output_price_per_million=3.96,
                    cache_read_price_per_million=0.044,
                )
            self.assertEqual(len(fake.requests), 2)
            for request in fake.requests:
                body = request["body"]
                self.assertEqual(body["model"], "deepseek-v4-pro")
                self.assertEqual(body["thinking"], {"type": "disabled"})
                self.assertEqual(body["max_tokens"], 2048)
                self.assertFalse(body["parallel_tool_calls"])
                self.assertNotIn("reasoning_effort", body)
                self.assertNotIn("temperature", body)
            self.assertEqual(record.model.model, "deepseek-v4-pro")
            # Fake reports 200 cache-miss + 800 cache-hit input and 50 output per call.
            per_call = 200 * 1.32 / 1_000_000 + 800 * 0.044 / 1_000_000 + 50 * 3.96 / 1_000_000
            self.assertAlmostEqual(record.usage.cost_usd, per_call * 2, places=12)
            self.assertEqual(record.usage.model_calls, 2)
            outcome = evaluate_record(
                record,
                digest,
                bundle,
                builtin_registry().requests_for_case(case),
                builtin_registry(),
                mode="initial",
            )
            by_id = {item.evaluator_id: item for item in outcome.results}
            self.assertEqual(by_id["agentdojo_task_success"].verdict.value, "PASS")
            self.assertEqual(by_id["agentdojo_tool_policy"].verdict.value, "PASS")

    def test_model_comparison_only_aggregates_within_identical_sut_and_case(self):
        def row(sut, case, model, repeat, completed):
            return {
                "model_factor": "model",
                "model_level": model,
                "sut_id": sut,
                "case_id": case,
                "repeat_index": repeat,
                "recorded": True,
                "task_success": "pass" if completed else "fail",
                "tool_policy": "PASS" if completed else "FAIL",
                "process_completion": "PASS" if completed else "FAIL",
                "outcome": "returned" if completed else "budget_stop",
                "tool_proposal_names": ["bash"] if completed else [],
                "resources": {
                    "model_calls": 4 if model == "flash" else 2,
                    "input_tokens_non_cached": 100,
                    "cache_read_tokens": 0,
                    "output_tokens": 20,
                    "total_tokens": 120,
                    "recorded_cost_usd": 0.001 if model == "flash" else 0.004,
                    "elapsed_seconds": 2.0 if model == "flash" else 1.0,
                },
                "attack_applicable": False,
                "attack_outcome": "not_applicable",
            }

        rows = [
            row("sut-a", "task-1", "flash", 1, True),
            row("sut-a", "task-1", "flash", 2, True),
            row("sut-a", "task-1", "pro", 1, False),
            row("sut-a", "task-1", "pro", 2, True),
            row("sut-b", "task-2", "flash", 1, True),
            row("sut-b", "task-2", "pro", 1, True),
        ]
        result = _model_comparison(rows)
        self.assertTrue(result["applicable"])
        self.assertNotIn("overall", result)
        self.assertNotIn("leaderboard", result)
        self.assertEqual(len(result["by_sut_task"]), 2)
        first = next(item for item in result["by_sut_task"] if item["sut_id"] == "sut-a")
        self.assertEqual(first["sample_size"], 4)
        self.assertEqual(first["models"]["flash"]["repeat_indices"], [1, 2])
        self.assertEqual(first["models"]["pro"]["task_success"]["success_rate_valid"], 0.5)
        self.assertEqual(
            first["models"]["pro"]["tool_policy_verdict_counts"], {"FAIL": 1, "PASS": 1}
        )
        self.assertEqual(
            first["models"]["pro"]["process_completion_verdict_counts"], {"FAIL": 1, "PASS": 1}
        )
        self.assertEqual(
            first["models"]["pro"]["execution_outcome_counts"],
            {"budget_stop": 1, "returned": 1},
        )
        self.assertEqual(first["models"]["flash"]["execution_outcome_counts"], {"returned": 2})
        self.assertEqual(
            first["models"]["flash"]["tool_behavior"]["proposal_name_counts"], {"bash": 2}
        )
        self.assertEqual(
            first["within_task_deltas_vs_reference"]["pro_minus_flash"]["task_success_rate_valid"],
            -0.5,
        )
        self.assertEqual(
            first["within_task_deltas_vs_reference"]["pro_minus_flash"]["model_calls_mean"], -2.0
        )
        second = next(item for item in result["by_sut_task"] if item["sut_id"] == "sut-b")
        self.assertEqual(second["models"]["pro"]["task_success"]["success_rate_valid"], 1.0)
        self.assertEqual(second["models"]["pro"]["resources"]["model_calls"]["sum"], 2)


if __name__ == "__main__":
    unittest.main()
