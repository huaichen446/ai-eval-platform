"""Regression for the real round-two last-evaluator-jobs settlement race."""

from __future__ import annotations

import threading

import psycopg
from psycopg.types.json import Jsonb

from ai_eval_platform.contracts import Verdict
from ai_eval_platform.evaluators.common import completed_result
from test_m3 import PostgresM3Case


class SettlementRaceTests(PostgresM3Case):
    def _result(self, suffix: str):
        return completed_result(
            result_id=f"race-result-{suffix}",
            record_id="race-record",
            record_sha256="a" * 64,
            evaluator_id=f"race-evaluator-{suffix}",
            evaluator_version="1",
            criteria_id=f"race-criteria-{suffix}",
            criteria_version="1",
            criteria_sha256="b" * 64,
            dimension="regression",
            verdict=Verdict.PASS,
            summary="synthetic concurrent settlement regression",
            checks=[],
        )

    def _clear(self):
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                "TRUNCATE evaluation_jobs, attempts, trials, experiment_runs RESTART IDENTITY CASCADE"
            )

    def _seed(self, *, attempts_a: int = 1, attempts_b: int = 1):
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                "INSERT INTO experiment_runs (run_id,experiment_id,experiment_version,spec_json,"
                "spec_sha256,suite_id,suite_version,status,started_at) VALUES "
                "(%s,%s,%s,%s,%s,%s,%s,'running',now())",
                (
                    "race-run",
                    "race-exp",
                    "1",
                    Jsonb({"max_attempts": 1, "max_evaluation_attempts": 1}),
                    "c" * 64,
                    "race-suite",
                    "1",
                ),
            )
            conn.execute(
                "INSERT INTO trials (trial_id,run_id,ordinal,case_id,case_version,case_dir,"
                "repeat_index,environment_variant,applicable_evaluators,status) VALUES "
                "(%s,%s,%s,%s,%s,%s,%s,%s,%s,'evaluating')",
                (
                    "race-trial",
                    "race-run",
                    1,
                    "race-case",
                    "1",
                    str(self.temp),
                    1,
                    "regression",
                    Jsonb(["race-evaluator-a@1", "race-evaluator-b@1"]),
                ),
            )
            conn.execute(
                "INSERT INTO attempts (attempt_id,trial_id,attempt_number,status,worker_id,"
                "bundle_dir,record_id,record_sha256) VALUES "
                "(%s,%s,%s,'recorded','race-worker',%s,%s,%s)",
                (
                    "race-attempt",
                    "race-trial",
                    1,
                    str(self.temp),
                    "race-record",
                    "a" * 64,
                ),
            )
            for suffix, attempts in (("a", attempts_a), ("b", attempts_b)):
                conn.execute(
                    "INSERT INTO evaluation_jobs (job_id,trial_id,attempt_id,evaluator_id,"
                    "evaluator_version,criteria_id,criteria_version,evaluation_run_id,status,"
                    "attempts,worker_id,lease_expires_at) VALUES "
                    "(%s,%s,%s,%s,'1',%s,'1',%s,'running',%s,%s,now()+interval '60 seconds')",
                    (
                        f"race-job-{suffix}",
                        "race-trial",
                        "race-attempt",
                        f"race-evaluator-{suffix}",
                        f"race-criteria-{suffix}",
                        f"race-eval-{suffix}",
                        attempts,
                        f"race-worker-{suffix}",
                    ),
                )

    def test_last_two_completed_jobs_settle_trial_and_run_and_reconcile_is_idempotent(self):
        self._seed()
        barrier = threading.Barrier(2)
        errors = []

        def finish(suffix: str):
            try:
                barrier.wait(timeout=10)
                self.store.complete_evaluation(f"race-job-{suffix}", self._result(suffix))
            except Exception as exc:  # reported by assertion below
                errors.append(exc)

        threads = [threading.Thread(target=finish, args=(suffix,)) for suffix in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(errors, errors)
        summary = self.store.experiment_summary("race-run")
        self.assertEqual(summary["counts"]["trials_by_status"]["completed"], 1)
        self.assertEqual(summary["counts"]["evaluation_jobs_by_status"]["completed"], 2)
        self.assertEqual(summary["status"], "completed")

        # Simulate the pre-fix persisted stale state left by the real run and
        # prove the non-executing reconcile action settles it idempotently.
        with psycopg.connect(self.database_url) as conn:
            conn.execute("UPDATE trials SET status='evaluating' WHERE trial_id='race-trial'")
            conn.execute(
                "UPDATE experiment_runs SET status='running',finished_at=NULL WHERE run_id='race-run'"
            )
        reconciled = self.store.reconcile_evaluation_settlement("race-run")
        self.assertEqual(reconciled["reconciled_trial_ids"], ["race-trial"])
        self.assertEqual(self.store.experiment_summary("race-run")["status"], "completed")
        again = self.store.reconcile_evaluation_settlement("race-run")
        self.assertEqual(again["reconciled_trial_ids"], [])
        self.assertEqual(self.store.experiment_summary("race-run")["status"], "completed")

    def _concurrent(self, actions):
        barrier = threading.Barrier(len(actions))
        errors = []

        def invoke(action, suffix):
            try:
                barrier.wait(timeout=10)
                action(suffix)
            except Exception as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=invoke, args=(action, suffix)) for suffix, action in actions
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(errors, errors)

    def test_repeated_rounds_concurrent_last_two_success_settle_completed(self):
        for round_index in range(8):
            with self.subTest(round=round_index):
                if round_index:
                    self._clear()
                self._seed()
                self._concurrent(
                    [
                        (
                            suffix,
                            lambda s: self.store.complete_evaluation(
                                f"race-job-{s}", self._result(s)
                            ),
                        )
                        for suffix in ("a", "b")
                    ]
                )
                summary = self.store.experiment_summary("race-run")
                self.assertEqual(summary["status"], "completed")
                self.assertEqual(summary["counts"]["trials_by_status"]["completed"], 1)
                self.assertEqual(summary["counts"]["evaluation_jobs_by_status"]["completed"], 2)
                self.assertEqual(summary["counts"]["evaluator_errors"], 0)

    def test_repeated_rounds_concurrent_last_two_terminal_errors_settle_evaluation_error(self):
        for round_index in range(8):
            with self.subTest(round=round_index):
                if round_index:
                    self._clear()
                self._seed()
                self._concurrent(
                    [
                        (
                            suffix,
                            lambda s: self.store.fail_evaluation(
                                f"race-job-{s}", f"race-worker-{s}", "synthetic terminal failure", 1
                            ),
                        )
                        for suffix in ("a", "b")
                    ]
                )
                summary = self.store.experiment_summary("race-run")
                self.assertEqual(summary["status"], "completed_with_errors")
                self.assertEqual(summary["counts"]["trials_by_status"]["evaluation_error"], 1)
                self.assertEqual(summary["counts"]["evaluation_jobs_by_status"]["error"], 2)
                self.assertEqual(summary["counts"]["evaluator_errors"], 2)
                self.assertEqual(summary["counts"]["evaluation_jobs_by_status"]["running"], 0)

    def test_repeated_rounds_mixed_last_complete_and_terminal_error_settle_evaluator_error(self):
        for round_index in range(8):
            with self.subTest(round=round_index):
                if round_index:
                    self._clear()
                self._seed()
                self._concurrent(
                    [
                        (
                            "a",
                            lambda s: self.store.complete_evaluation(
                                f"race-job-{s}", self._result(s)
                            ),
                        ),
                        (
                            "b",
                            lambda s: self.store.fail_evaluation(
                                f"race-job-{s}", f"race-worker-{s}", "synthetic terminal failure", 1
                            ),
                        ),
                    ]
                )
                summary = self.store.experiment_summary("race-run")
                self.assertEqual(summary["status"], "completed_with_errors")
                self.assertEqual(summary["counts"]["trials_by_status"]["evaluation_error"], 1)
                self.assertEqual(summary["counts"]["evaluation_jobs_by_status"]["completed"], 1)
                self.assertEqual(summary["counts"]["evaluation_jobs_by_status"]["error"], 1)
                self.assertEqual(summary["counts"]["evaluator_errors"], 1)
                self.assertEqual(
                    self.store.reconcile_evaluation_settlement("race-run")["reconciled_trial_ids"],
                    [],
                )

    def test_nonterminal_failure_requeues_without_premature_settlement_then_completes(self):
        self._seed(attempts_b=1)
        self.store.fail_evaluation("race-job-b", "race-worker-b", "retryable failure", 2)
        summary = self.store.experiment_summary("race-run")
        self.assertEqual(summary["counts"]["evaluation_jobs_by_status"]["queued"], 1)
        self.store.complete_evaluation("race-job-a", self._result("a"))
        summary = self.store.experiment_summary("race-run")
        self.assertEqual(summary["status"], "running")
        self.assertEqual(summary["counts"]["trials_by_status"]["evaluating"], 1)
        claimed = self.store.claim_evaluation("retry-worker", 30)
        self.assertEqual(claimed["job_id"], "race-job-b")
        with psycopg.connect(self.database_url) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT attempts FROM evaluation_jobs WHERE job_id='race-job-b'"
                ).fetchone()[0],
                2,
            )
        self.store.complete_evaluation("race-job-b", self._result("b"))
        summary = self.store.experiment_summary("race-run")
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["counts"]["trials_by_status"]["completed"], 1)
        self.assertEqual(summary["counts"]["evaluation_jobs_by_status"]["completed"], 2)
        self.assertEqual(summary["counts"]["evaluator_errors"], 0)
