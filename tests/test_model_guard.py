"""Offline checks for the M1 model-call guard and credential scrubbing."""

import tempfile
import unittest
from pathlib import Path

from inspect_ai.model import ModelOutput, get_model

from ai_eval_platform.contracts import AttemptLimits
from ai_eval_platform.model_guard import (
    BudgetExceeded,
    GuardedEvidenceModel,
    RunBudget,
    ScrubbingJournal,
)
from ai_eval_platform.recorder import EvidenceJournal, read_journal


class GuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_call_limit_and_scrubbing_on_mock_model(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="m1-guard-test-")))
        inner = EvidenceJournal(temp / "attempt", run_id="r", attempt_id="a", sample_id="s")
        secret = "sk-" + "fixtureonly" * 3
        journal = ScrubbingJournal(inner, secret)
        limits = AttemptLimits(
            max_model_calls=1, max_seconds=50, max_output_tokens=256, max_cost_usd=None
        )
        budget = RunBudget(journal, limits)
        base = get_model(
            "mockllm/model",
            memoize=False,
            custom_outputs=lambda *_args: ModelOutput.from_content("mockllm/model", "hello"),
        )
        model = GuardedEvidenceModel(base, journal, budget)
        budget.start()
        await model.generate("first")
        with self.assertRaisesRegex(BudgetExceeded, "model_call_limit"):
            await model.generate("second")
        view = read_journal(inner.root)
        self.assertEqual(len(view.of_kind("model_completed")), 1)
        self.assertEqual(
            view.of_kind("resource_usage")[-1]["data"]["resource_usage"]["stop_reason"],
            "model_call_limit",
        )

    def test_credential_shaped_text_is_scrubbed(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="m1-scrub-test-")))
        inner = EvidenceJournal(temp / "attempt", run_id="r", attempt_id="a", sample_id="s")
        secret = "sk-" + "fixtureonly" * 3
        journal = ScrubbingJournal(inner, secret)
        journal.append("model_failed", {"message": f"bad {secret}"}, source="test")
        text = (inner.root / "records/00000000.json").read_text(encoding="utf-8")
        self.assertNotIn(secret, text)
        self.assertIn("[REDACTED]", text)

    def test_wall_time_and_cost_reservation_refuse_before_a_call(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="m1-budget-test-")))
        inner = EvidenceJournal(temp / "attempt", run_id="r", attempt_id="a", sample_id="s")
        journal = ScrubbingJournal(inner, "sk-" + "fixtureonly" * 3)
        limits = AttemptLimits(
            max_model_calls=2,
            max_seconds=5,
            max_cost_usd=0.5,
            max_output_tokens=100,
        )
        budget = RunBudget(journal, limits, input_price=1.0, output_price=1.0)
        budget.start()
        budget.started -= 6
        with self.assertRaisesRegex(BudgetExceeded, "wall_time_limit"):
            budget.before_request("input", (), {})
        budget.start()
        budget.reserved_upper_usd = 0.5
        with self.assertRaisesRegex(BudgetExceeded, "cost_reservation_limit"):
            budget.before_request("input", (), {})
        self.assertEqual(budget.calls_started, 0)


if __name__ == "__main__":
    unittest.main()
