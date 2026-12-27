"""M3 PostgreSQL batch, concurrency, idempotency and recovery with local mock only."""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
import yaml

from ai_eval_platform.cli import build_model, main
from ai_eval_platform.environments import load_case
from ai_eval_platform.evaluation import builtin_registry
from ai_eval_platform.experiment import (
    ExperimentConfig,
    build_trial_plans,
    load_experiment_config,
)
from ai_eval_platform.postgres_store import PostgresExperimentStore
from ai_eval_platform.runner import InspectRunner
from ai_eval_platform.store import EvidenceBundle
from ai_eval_platform.suite import LoadedSuite, load_suite
from ai_eval_platform.worker import ExperimentWorker

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class PostgresM3Case(unittest.TestCase):
    """One disposable local PostgreSQL container; each test truncates state."""

    @classmethod
    def setUpClass(cls):
        cls.container_name = f"ai-eval-m3-test-{uuid4().hex[:10]}"
        cls.port = _free_port()
        cls.database_url = f"postgresql://ai_eval:ai_eval_test@127.0.0.1:{cls.port}/ai_eval_test"
        started = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-d",
                "--name",
                cls.container_name,
                "-e",
                "POSTGRES_USER=ai_eval",
                "-e",
                "POSTGRES_PASSWORD=ai_eval_test",
                "-e",
                "POSTGRES_DB=ai_eval_test",
                "-p",
                f"127.0.0.1:{cls.port}:5432",
                "postgres:16-alpine",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        if started.returncode != 0:
            raise RuntimeError(f"cannot start PostgreSQL test container: {started.stderr}")
        deadline = time.monotonic() + 45
        while True:
            try:
                with psycopg.connect(cls.database_url, connect_timeout=1) as conn:
                    conn.execute("SELECT 1")
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        cls.store = PostgresExperimentStore(cls.database_url)
        cls.store.apply_schema()
        cls.previous_env = os.environ.get("AI_EVAL_DATABASE_URL")
        os.environ["AI_EVAL_DATABASE_URL"] = cls.database_url
        cls.child_env = os.environ.copy()
        cls.child_env["PYTHONPATH"] = str(ROOT / "src")
        cls.child_env["AI_EVAL_DATABASE_URL"] = cls.database_url

    @classmethod
    def tearDownClass(cls):
        subprocess.run(
            ["docker", "rm", "-f", cls.container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if cls.previous_env is None:
            os.environ.pop("AI_EVAL_DATABASE_URL", None)
        else:
            os.environ["AI_EVAL_DATABASE_URL"] = cls.previous_env

    def setUp(self):
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                "TRUNCATE evaluation_jobs, attempts, trials, experiment_runs RESTART IDENTITY CASCADE"
            )
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="m3-test-")))

    def make_config(
        self,
        *,
        suite: str = "suites/m3-offline-batch.yaml",
        repeats: int = 1,
        concurrency: int = 2,
        lease_seconds: float = 5,
        max_attempts: int = 2,
        max_evaluation_attempts: int = 2,
        delay: float = 0.2,
    ) -> tuple[ExperimentConfig, Path]:
        raw = yaml.safe_load((ROOT / "configs/m3-offline-batch.yaml").read_text("utf-8"))
        raw.update(
            {
                "suite_manifest": str(ROOT / suite),
                "output_dir": str(self.temp / "runs"),
                "repeats": repeats,
                "concurrency": concurrency,
                "lease_seconds": lease_seconds,
                "max_attempts": max_attempts,
                "max_evaluation_attempts": max_evaluation_attempts,
                "local_mock_delay_seconds": delay,
            }
        )
        path = self.temp / "experiment.yaml"
        path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        return load_experiment_config(path), path

    def create(self, config: ExperimentConfig) -> tuple[str, LoadedSuite]:
        suite = load_suite(Path(config.suite_manifest))
        created = self.store.create_experiment(config, suite, builtin_registry())
        return created["run_id"], suite

    def run_worker_process(
        self, path: Path, run_id: str, worker_id: str
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-m",
                "ai_eval_platform",
                "worker",
                "--config",
                str(path),
                "--run-id",
                run_id,
                "--worker-id",
                worker_id,
            ],
            cwd=str(ROOT),
            env=self.child_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=240,
            check=False,
        )


class BatchTests(PostgresM3Case):
    def test_three_case_batch_runs_with_two_workers_and_persists_all_results(self):
        config, path = self.make_config(repeats=1, concurrency=2, delay=0.3)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = main(["experiment", "run", "--config", str(path), "--workers", "2"])
        self.assertEqual(code, 0, output.getvalue())
        result = json.loads(output.getvalue())
        run_id = result["run_id"]
        self.assertEqual(result["trials_total"], 3)
        self.assertEqual(result["spec_sha256"], config.sha256())
        self.assertEqual(result["summary"]["status"], "completed")
        self.assertEqual([item["exit_code"] for item in result["workers"]], [0, 0])
        counts = result["summary"]["counts"]
        self.assertEqual(counts["trials_total"], 3)
        self.assertEqual(counts["trials_by_status"]["completed"], 3)
        self.assertEqual(counts["attempts_total"], 3)
        self.assertEqual(counts["attempts_by_status"]["recorded"], 3)
        self.assertEqual(counts["execution_outcomes"], {"returned": 3})
        self.assertEqual(counts["evaluation_jobs_total"], 15)
        self.assertEqual(counts["evaluation_jobs_by_status"]["completed"], 15)
        self.assertEqual(counts["evaluator_errors"], 0)
        self.assertEqual(counts["assessments_total"], 9)
        self.assertEqual(counts["measurements_total"], 6)
        self.assertEqual(counts["applicable_assessments"], 9)
        self.assertEqual(counts["decisive_judgments"], 9)
        self.assertEqual(counts["verdict_counts"]["PASS"], 9)
        attempts = result["summary"]["attempts"]
        self.assertEqual(len({item["worker_id"] for item in attempts}), 2)
        intervals = [
            (
                datetime.fromisoformat(item["started_at"]),
                datetime.fromisoformat(item["finished_at"]),
                item["worker_id"],
            )
            for item in attempts
        ]
        overlaps = any(
            left[2] != right[2] and left[0] < right[1] and right[0] < left[1]
            for i, left in enumerate(intervals)
            for right in intervals[i + 1 :]
        )
        self.assertTrue(overlaps, "expected two actual workers to overlap in time")
        trials = self.store.list_trials(run_id)
        self.assertEqual(
            {item["case_id"] for item in trials},
            {"csv_single_row", "csv_quoted_fields", "csv_unquoted_regressions"},
        )
        record_hashes = set()
        for attempt in self.store.list_attempts(run_id):
            bundle = EvidenceBundle(Path(attempt["bundle_dir"]))
            record, digest = bundle.load_record(attempt["record_sha256"])
            self.assertEqual(digest, attempt["record_sha256"])
            self.assertEqual(record.model.provider, "inspect-mock")
            self.assertEqual(record.native_trajectory.exit_status, "Submitted")
            self.assertEqual(record.limits.max_model_calls, 2)
            self.assertEqual(record.limits.concurrency, 1)
            self.assertEqual(record.limits.automatic_retries, 0)
            self.assertEqual(record.outcome.kind.value, "returned")
            record_hashes.add(digest)
        self.assertEqual(len(record_hashes), 3)
        status_out = io.StringIO()
        with contextlib.redirect_stdout(status_out), contextlib.redirect_stderr(io.StringIO()):
            code = main(["experiment", "status", "--config", str(path), "--run-id", run_id])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(status_out.getvalue())["status"], "completed")
        persisted = self.store.get_run(run_id)
        self.assertEqual(persisted["spec_sha256"], config.sha256())
        self.assertEqual(persisted["spec_json"], config.snapshot())

        # Persisted evaluator failure: retry only that evaluation job; never
        # create another Attempt or invoke the Agent again.
        failed = next(
            item for item in self.store.list_jobs(run_id) if item["evaluator_id"] == "task_success"
        )
        old_evaluation_run = failed["evaluation_run_id"]
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                "UPDATE evaluation_jobs SET status='error', result_execution_status='error', "
                "verdict=NULL, error='injected persisted evaluator error' WHERE job_id=%s",
                (failed["job_id"],),
            )
            conn.execute(
                "UPDATE trials SET status='evaluation_error' WHERE trial_id=%s",
                (failed["trial_id"],),
            )
            conn.execute(
                "UPDATE experiment_runs SET status='completed_with_errors', finished_at=now() "
                "WHERE run_id=%s",
                (run_id,),
            )
        retry_out = io.StringIO()
        with contextlib.redirect_stdout(retry_out), contextlib.redirect_stderr(io.StringIO()):
            code = main(
                ["experiment", "retry-evaluations", "--config", str(path), "--run-id", run_id]
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(retry_out.getvalue())["retried_jobs"], 1)
        replacement = self.run_worker_process(path, run_id, "evaluation-retry-worker")
        self.assertEqual(replacement.returncode, 0, replacement.stderr)
        final = self.store.experiment_summary(run_id)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["counts"]["attempts_total"], 3)
        self.assertEqual(final["counts"]["evaluation_jobs_total"], 15)
        self.assertEqual(final["counts"]["evaluation_jobs_by_status"]["completed"], 15)
        new_jobs = self.store.list_jobs(run_id)
        replacement_job = next(item for item in new_jobs if item["job_id"] == failed["job_id"])
        self.assertNotEqual(replacement_job["evaluation_run_id"], old_evaluation_run)
        self.assertEqual(len(replacement_job["history"]), 1)
        self.assertEqual(replacement_job["history"][0]["evaluation_run_id"], old_evaluation_run)
        self.assertEqual(replacement_job["status"], "completed")
        self.assertEqual(final["counts"]["verdict_counts"]["PASS"], 9)

    def test_plan_excludes_invalid_evaluator_combination_and_cancel_queues_nothing(self):
        config, _path = self.make_config(repeats=1, concurrency=1)
        original = load_suite(Path(config.suite_manifest))
        bad_ref = original.spec.cases[0].model_copy(
            update={"applicable_evaluators": ("task_success@99",)}
        )
        bad_spec = original.spec.model_copy(update={"cases": (bad_ref, *original.spec.cases[1:])})
        bad_suite = LoadedSuite(spec=bad_spec, cases=original.cases)
        plans = build_trial_plans(config, bad_suite)
        self.assertEqual(len(plans), 3)
        self.assertEqual(plans[0].status, "excluded")
        self.assertIn("evaluator not registered: task_success@99", plans[0].exclude_reason)
        self.assertEqual([item.status for item in plans[1:]], ["queued", "queued"])
        created = self.store.create_experiment(config, bad_suite, builtin_registry())
        summary = self.store.experiment_summary(created["run_id"])
        self.assertEqual(summary["counts"]["trials_total"], 3)
        self.assertEqual(summary["counts"]["trials_planned"], 2)
        self.assertEqual(summary["counts"]["trials_excluded"], 1)
        self.assertEqual(len(summary["excluded"]), 1)
        self.store.cancel_run(created["run_id"])
        after = self.store.experiment_summary(created["run_id"])
        self.assertEqual(after["status"], "cancelled")
        self.assertEqual(after["counts"]["trials_by_status"]["cancelled"], 2)
        self.assertEqual(after["counts"]["attempts_total"], 0)


class RecoveryTests(PostgresM3Case):
    def test_worker_process_crash_expired_lease_creates_new_attempt_without_losing_failure(self):
        config, path = self.make_config(
            suite="suites/m2-core.yaml", repeats=1, concurrency=1, lease_seconds=1, delay=0.0
        )
        run_id, _suite = self.create(config)
        crash_code = (
            "import os,sys; "
            "from ai_eval_platform.postgres_store import PostgresExperimentStore; "
            "s=PostgresExperimentStore(sys.argv[1]); "
            "w=s.claim_execution(sys.argv[2],1.0); "
            "assert w is not None; "
            "os._exit(23)"
        )
        crashed = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-c",
                crash_code,
                self.database_url,
                "crashed-worker",
            ],
            cwd=str(ROOT),
            env=self.child_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(crashed.returncode, 23, crashed.stderr)
        first = self.store.list_attempts(run_id)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["status"], "running")
        self.assertEqual(first[0]["worker_id"], "crashed-worker")
        self.assertFalse((Path(first[0]["bundle_dir"]) / "execution-record.json").exists())
        time.sleep(1.2)
        recovered = self.run_worker_process(path, run_id, "replacement-worker")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        summary = self.store.experiment_summary(run_id)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["counts"]["attempts_total"], 2)
        attempts = self.store.list_attempts(run_id)
        self.assertEqual([item["attempt_number"] for item in attempts], [1, 2])
        self.assertEqual(attempts[0]["status"], "worker_lost")
        self.assertEqual(attempts[0]["worker_id"], "crashed-worker")
        self.assertIn("lease expired", attempts[0]["error"])
        self.assertEqual(attempts[1]["status"], "recorded")
        self.assertEqual(attempts[1]["worker_id"], "replacement-worker")
        self.assertEqual(summary["counts"]["trials_by_status"]["completed"], 1)
        self.assertEqual(summary["counts"]["trials_with_record"], 1)
        self.assertEqual(summary["counts"]["evaluation_jobs_total"], 5)
        self.assertEqual(summary["counts"]["evaluation_jobs_by_status"]["completed"], 5)

    def test_committed_record_after_scheduling_interrupt_is_salvaged_without_rerun(self):
        config, _path = self.make_config(
            suite="suites/m2-core.yaml", repeats=1, concurrency=1, lease_seconds=5, delay=0.0
        )
        run_id, _suite = self.create(config)
        work = self.store.claim_execution("precommit-worker", config.lease_seconds)
        self.assertIsNotNone(work)
        case = load_case(Path(work["case_dir"]))
        run_config = config.run_config_for(Path(work["case_dir"]), Path(work["bundle_dir"]))
        model, credential, input_price, output_price = build_model(run_config)
        bundle = EvidenceBundle(Path(work["bundle_dir"]), create=True)
        record, digest = InspectRunner(case, config.model, config.limits).run(
            bundle,
            model,
            credential=credential,
            input_price=input_price,
            output_price=output_price,
        )
        self.assertEqual(record.outcome.kind.value, "returned")
        with psycopg.connect(self.database_url) as conn:
            conn.execute(
                "UPDATE attempts SET lease_expires_at=now()-interval '1 second' WHERE attempt_id=%s",
                (work["attempt_id"],),
            )
        worker = ExperimentWorker(self.store, "recovery-worker")
        processed = worker.run_once(run_id)
        self.assertEqual(processed["kind"], "evaluation")
        attempts = self.store.list_attempts(run_id)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["attempt_id"], work["attempt_id"])
        self.assertEqual(attempts[0]["status"], "recorded")
        self.assertEqual(attempts[0]["record_sha256"], digest)
        self.assertEqual(attempts[0]["worker_id"], "precommit-worker")
        jobs = self.store.list_jobs(run_id)
        self.assertEqual(len(jobs), 5)
        self.assertEqual(sum(item["status"] == "completed" for item in jobs), 1)
        self.assertEqual(sum(item["status"] == "queued" for item in jobs), 4)
        worker.work_until_done(run_id)
        final = self.store.experiment_summary(run_id)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["counts"]["attempts_total"], 1)
        self.assertEqual(final["counts"]["attempts_by_status"]["recorded"], 1)
        self.assertEqual(final["counts"]["evaluation_jobs_by_status"]["completed"], 5)

    def test_evaluator_exception_is_retried_without_rerunning_execution(self):
        config, _path = self.make_config(
            suite="suites/m2-core.yaml",
            repeats=1,
            concurrency=1,
            lease_seconds=5,
            max_evaluation_attempts=2,
            delay=0.0,
        )
        run_id, _suite = self.create(config)
        worker = ExperimentWorker(self.store, "eval-worker")
        processed = worker.run_once(run_id)
        self.assertEqual(processed["kind"], "execution")
        attempt_before = self.store.list_attempts(run_id)[0]
        self.assertEqual(attempt_before["status"], "recorded")
        digest = attempt_before["record_sha256"]
        # Redelivery of the same completion never creates extra jobs or attempts.
        duplicate_jobs = self.store.complete_execution(
            attempt_before["attempt_id"],
            record_id=attempt_before["record_id"],
            record_sha256=digest,
            execution_outcome=attempt_before["execution_outcome"],
            jobs=[],
        )
        self.assertEqual(len(duplicate_jobs), 5)
        self.assertEqual(len(self.store.list_attempts(run_id)), 1)
        self.assertEqual(len(self.store.list_jobs(run_id)), 5)
        with patch(
            "ai_eval_platform.worker.evaluate_record",
            side_effect=RuntimeError("injected evaluator worker exception"),
        ):
            failed = worker.run_once(run_id)
        self.assertEqual(failed["kind"], "evaluation")
        jobs = self.store.list_jobs(run_id)
        failed_jobs = [
            item for item in jobs if item["attempts"] == 1 and item["status"] == "queued"
        ]
        self.assertEqual(len(failed_jobs), 1)
        self.assertIn("injected evaluator worker exception", failed_jobs[0]["error"])
        self.assertEqual(len(self.store.list_attempts(run_id)), 1)
        worker.work_until_done(run_id)
        summary = self.store.experiment_summary(run_id)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["counts"]["attempts_total"], 1)
        self.assertEqual(summary["counts"]["attempts_by_status"]["recorded"], 1)
        self.assertEqual(self.store.list_attempts(run_id)[0]["record_sha256"], digest)
        jobs = self.store.list_jobs(run_id)
        self.assertEqual(sum(item["status"] == "completed" for item in jobs), 5)
        retried = next(item for item in jobs if item["attempts"] == 2)
        self.assertEqual(retried["status"], "completed")
        self.assertEqual(sum(item["attempts"] == 1 for item in jobs), 4)
        self.assertEqual(summary["counts"]["assessments_total"], 3)
        self.assertEqual(summary["counts"]["measurements_total"], 2)
        self.assertEqual(summary["counts"]["verdict_counts"]["PASS"], 3)
        self.assertEqual(summary["counts"]["evaluator_errors"], 0)
        self.assertIsNone(worker.run_once(run_id))


if __name__ == "__main__":
    unittest.main()
