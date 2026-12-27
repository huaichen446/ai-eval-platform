"""Focused preflight checks for the single authorized real M3 Experiment."""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_eval_platform.experiment import ExperimentConfig, build_trial_plans, load_experiment_config
from ai_eval_platform.suite import load_suite
from ai_eval_platform.worker import preflight_experiment

ROOT = Path(__file__).resolve().parents[1]
REAL_CONFIG = ROOT / "configs/m3-real-batch.yaml"


class RealBatchEnvelopeTests(unittest.TestCase):
    def setUp(self):
        self.config = load_experiment_config(REAL_CONFIG)
        self.suite = load_suite(ROOT / self.config.suite_manifest)
        self.plans = build_trial_plans(self.config, self.suite)

    def test_exact_authorized_boundaries_and_worker_check_are_read_only(self):
        self.assertEqual(len(self.plans), 3)
        self.assertEqual(
            [(item.case_id, item.repeat_index, item.status) for item in self.plans],
            [
                ("csv_single_row", 1, "queued"),
                ("csv_quoted_fields", 1, "queued"),
                ("csv_unquoted_regressions", 1, "queued"),
            ],
        )
        envelope = self.config.execution_envelope(self.plans)
        self.assertTrue(envelope["enforced"])
        self.assertEqual(envelope["worst_case_execution_attempts"], 3)
        self.assertEqual(envelope["per_attempt_max_model_calls"], 10)
        self.assertEqual(envelope["per_attempt_max_seconds"], 300)
        self.assertEqual(envelope["per_attempt_max_cost_usd"], 0.5)
        self.assertEqual(envelope["per_attempt_automatic_retries"], 0)
        self.assertEqual(envelope["worst_case_model_calls"], 30)
        self.assertEqual(envelope["total_max_model_calls"], 30)
        self.assertEqual(envelope["worst_case_cost_usd"], 1.5)
        self.assertEqual(envelope["total_max_cost_usd"], 1.5)
        self.assertEqual(envelope["worker_concurrency"], 2)
        self.assertEqual(self.config.repeats, 1)
        self.assertEqual(self.config.max_attempts, 1)
        output_exists_before = (ROOT / self.config.output_dir).exists()
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "not-a-real-test-credential"}):
            report = preflight_experiment(REAL_CONFIG, workers=2)
        self.assertTrue(report["valid"])
        self.assertTrue(report["dry_run"])
        self.assertTrue(report["real_provider"])
        self.assertTrue(report["credential_env_present"])
        self.assertEqual(report["workers_requested"], 2)
        self.assertEqual(report["envelope"], envelope)
        self.assertEqual((ROOT / self.config.output_dir).exists(), output_exists_before)

    def test_tighter_total_or_more_attempts_are_rejected_before_plan_persisted(self):
        payload = self.config.model_dump(mode="json")
        for field, value, pattern in (
            ("total_max_model_calls", 29, "model-call envelope exceeded"),
            ("total_max_cost_usd", 1.49, "cost envelope exceeded"),
            ("max_attempts", 2, "model-call envelope exceeded"),
        ):
            changed = ExperimentConfig.model_validate({**payload, field: value})
            plans = build_trial_plans(changed, self.suite)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, pattern):
                changed.execution_envelope(plans)
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "not-a-real-test-credential"}):
            with self.assertRaisesRegex(ValueError, "worker count 3"):
                preflight_experiment(REAL_CONFIG, workers=3)

    def test_real_provider_cannot_omit_run_wide_envelope(self):
        payload = self.config.model_dump(mode="json")
        payload.pop("total_max_model_calls")
        with self.assertRaisesRegex(ValueError, "explicit total_max_model_calls"):
            ExperimentConfig.model_validate(payload)


if __name__ == "__main__":
    unittest.main()
