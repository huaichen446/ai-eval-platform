"""PostgreSQL task state for M3 experiments, trials, attempts and evaluation jobs."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .contracts import EvaluationResult, EvaluatorExecutionStatus, Verdict
from .experiment import ExperimentConfig, build_trial_plans, make_run_id
from .suite import LoadedSuite


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS experiment_runs (
    run_id text PRIMARY KEY,
    experiment_id text NOT NULL,
    experiment_version text NOT NULL,
    spec_json jsonb NOT NULL,
    spec_sha256 text NOT NULL,
    suite_id text NOT NULL,
    suite_version text NOT NULL,
    status text NOT NULL,
    cancel_requested boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz
);
CREATE TABLE IF NOT EXISTS trials (
    trial_id text PRIMARY KEY,
    run_id text NOT NULL REFERENCES experiment_runs(run_id),
    ordinal integer NOT NULL,
    case_id text NOT NULL,
    case_version text NOT NULL,
    case_dir text NOT NULL,
    repeat_index integer NOT NULL,
    environment_variant text NOT NULL,
    applicable_evaluators jsonb NOT NULL,
    environment_factor text,
    environment_level text,
    experiment_group text,
    environment_id text,
    environment_version text,
    environment_parameters jsonb NOT NULL DEFAULT '{}'::jsonb,
    model_factor text,
    model_level text,
    model_spec jsonb,
    model_prices jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL,
    exclude_reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(run_id, ordinal),
    UNIQUE(run_id, case_id, case_version, repeat_index, environment_variant, model_level)
);
CREATE INDEX IF NOT EXISTS trials_claim_idx ON trials(run_id, status, ordinal);
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id text PRIMARY KEY,
    trial_id text NOT NULL REFERENCES trials(trial_id),
    attempt_number integer NOT NULL,
    status text NOT NULL,
    worker_id text,
    lease_expires_at timestamptz,
    started_at timestamptz NOT NULL DEFAULT now(),
    heartbeat_at timestamptz,
    finished_at timestamptz,
    bundle_dir text NOT NULL,
    record_id text,
    record_sha256 text,
    execution_outcome text,
    error text,
    UNIQUE(trial_id, attempt_number)
);
CREATE INDEX IF NOT EXISTS attempts_lease_idx ON attempts(status, lease_expires_at);
CREATE TABLE IF NOT EXISTS evaluation_jobs (
    job_id text PRIMARY KEY,
    trial_id text NOT NULL REFERENCES trials(trial_id),
    attempt_id text NOT NULL REFERENCES attempts(attempt_id),
    evaluator_id text NOT NULL,
    evaluator_version text NOT NULL,
    criteria_id text NOT NULL,
    criteria_version text NOT NULL,
    evaluation_run_id text NOT NULL UNIQUE,
    status text NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    worker_id text,
    lease_expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    result_id text,
    verdict text,
    result_kind text,
    result_execution_status text,
    error text,
    history jsonb NOT NULL DEFAULT '[]'::jsonb,
    UNIQUE(attempt_id, evaluator_id, evaluator_version)
);
CREATE INDEX IF NOT EXISTS evaluation_jobs_claim_idx ON evaluation_jobs(status, created_at);
ALTER TABLE experiment_runs ADD COLUMN IF NOT EXISTS submission_key text;
ALTER TABLE trials ADD COLUMN IF NOT EXISTS environment_factor text;
ALTER TABLE trials ADD COLUMN IF NOT EXISTS environment_level text;
ALTER TABLE trials ADD COLUMN IF NOT EXISTS experiment_group text;
ALTER TABLE trials ADD COLUMN IF NOT EXISTS environment_id text;
ALTER TABLE trials ADD COLUMN IF NOT EXISTS environment_version text;
ALTER TABLE trials ADD COLUMN IF NOT EXISTS environment_parameters jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE trials ADD COLUMN IF NOT EXISTS model_factor text;
ALTER TABLE trials ADD COLUMN IF NOT EXISTS model_level text;
ALTER TABLE trials ADD COLUMN IF NOT EXISTS model_spec jsonb;
ALTER TABLE trials ADD COLUMN IF NOT EXISTS model_prices jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE trials DROP CONSTRAINT IF EXISTS trials_run_id_case_id_case_version_repeat_index_environment_key;
CREATE UNIQUE INDEX IF NOT EXISTS trials_model_assignment_unique_idx
    ON trials(run_id, case_id, case_version, repeat_index, environment_variant, model_level);
CREATE UNIQUE INDEX IF NOT EXISTS experiment_runs_submission_key_idx
    ON experiment_runs(submission_key) WHERE submission_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS api_reevaluations (
    reevaluation_id text PRIMARY KEY,
    run_id text NOT NULL REFERENCES experiment_runs(run_id),
    attempt_id text NOT NULL REFERENCES attempts(attempt_id),
    evaluation_run_id text NOT NULL,
    evaluators jsonb NOT NULL,
    reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
"""


class PostgresExperimentStore:
    """Short PostgreSQL transactions; workers communicate only through rows."""

    def __init__(self, database_url: str):
        if not database_url:
            raise ValueError("database URL is required")
        self.database_url = database_url

    def _connect(self):
        return psycopg.connect(self.database_url, row_factory=dict_row, connect_timeout=5)

    def apply_schema(self) -> None:
        with psycopg.connect(self.database_url) as conn:
            conn.execute(SCHEMA_SQL)

    def ping(self) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 AS ok").fetchone()["ok"] == 1

    @staticmethod
    def _refresh_run(conn, run_id: str) -> None:
        run = conn.execute(
            "SELECT status, cancel_requested FROM experiment_runs WHERE run_id=%s FOR UPDATE",
            (run_id,),
        ).fetchone()
        if not run or run["status"] in ("completed", "completed_with_errors", "cancelled"):
            return
        trials = conn.execute(
            "SELECT status, COUNT(*) AS n FROM trials WHERE run_id=%s GROUP BY status", (run_id,)
        ).fetchall()
        counts = {row["status"]: row["n"] for row in trials}
        active = sum(counts.get(name, 0) for name in ("queued", "executing", "evaluating"))
        attempts = conn.execute(
            "SELECT COUNT(*) AS n FROM attempts a JOIN trials t ON t.trial_id=a.trial_id "
            "WHERE t.run_id=%s",
            (run_id,),
        ).fetchone()["n"]
        jobs_errors = conn.execute(
            "SELECT COUNT(*) AS n FROM evaluation_jobs j JOIN trials t ON t.trial_id=j.trial_id "
            "WHERE t.run_id=%s AND j.status='error'",
            (run_id,),
        ).fetchone()["n"]
        if active:
            if run["cancel_requested"]:
                status = "cancelling"
            elif attempts:
                status = "running"
            else:
                status = "queued"
        elif run["cancel_requested"]:
            status = "cancelled"
        elif counts.get("exhausted", 0) or counts.get("evaluation_error", 0) or jobs_errors:
            status = "completed_with_errors"
        else:
            status = "completed"
        conn.execute(
            "UPDATE experiment_runs SET status=%s, "
            "started_at=CASE WHEN %s='running' THEN COALESCE(started_at, now()) ELSE started_at END, "
            "finished_at=CASE WHEN %s IN ('completed','completed_with_errors','cancelled') THEN now() END "
            "WHERE run_id=%s",
            (status, status, status, run_id),
        )
        if status == "running" and attempts:
            conn.execute(
                "UPDATE experiment_runs SET started_at=COALESCE(started_at, now()) WHERE run_id=%s",
                (run_id,),
            )

    def create_experiment(
        self,
        config: ExperimentConfig,
        suite: LoadedSuite,
        registry=None,
        *,
        run_id: str | None = None,
        submission_key: str | None = None,
    ) -> dict:
        run_id = run_id or make_run_id()
        plans = build_trial_plans(config, suite, registry=registry, run_id=run_id)
        config.execution_envelope(plans)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO experiment_runs "
                "(run_id, experiment_id, experiment_version, spec_json, spec_sha256, "
                "suite_id, suite_version, status, submission_key) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,'queued',%s)",
                (
                    run_id,
                    config.id,
                    config.version,
                    Jsonb(config.snapshot()),
                    config.sha256(),
                    suite.spec.id,
                    suite.spec.version,
                    submission_key,
                ),
            )
            for plan in plans:
                conn.execute(
                    "INSERT INTO trials (trial_id, run_id, ordinal, case_id, case_version, "
                    "case_dir, repeat_index, environment_variant, applicable_evaluators, "
                    "status, exclude_reason, environment_factor, environment_level, experiment_group, "
                    "environment_id, environment_version, environment_parameters, "
                    "model_factor, model_level, model_spec, model_prices) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        plan.trial_id,
                        run_id,
                        plan.ordinal,
                        plan.case_id,
                        plan.case_version,
                        plan.case_dir,
                        plan.repeat_index,
                        plan.environment_variant,
                        Jsonb(list(plan.applicable_evaluators)),
                        plan.status,
                        plan.exclude_reason,
                        plan.environment_factor,
                        plan.environment_level,
                        plan.experiment_group,
                        plan.environment_id,
                        plan.environment_version,
                        Jsonb(plan.environment_parameters),
                        plan.model_factor,
                        plan.model_level,
                        Jsonb(plan.model_spec) if plan.model_spec is not None else None,
                        Jsonb(plan.model_prices),
                    ),
                )
            self._refresh_run(conn, run_id)
        return {
            "run_id": run_id,
            "experiment_id": config.id,
            "experiment_version": config.version,
            "spec_sha256": config.sha256(),
            "trials_total": len(plans),
            "trials_queued": sum(item.status == "queued" for item in plans),
            "trials_excluded": sum(item.status == "excluded" for item in plans),
        }

    def get_run(self, run_id: str) -> dict:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM experiment_runs WHERE run_id=%s", (run_id,)
            ).fetchone()
        if not row:
            raise KeyError(f"unknown experiment run: {run_id}")
        return row

    def get_run_by_submission_key(self, key: str) -> dict | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM experiment_runs WHERE submission_key=%s", (key,)
            ).fetchone()

    def list_experiment_runs(self, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT run_id, experiment_id, experiment_version, spec_sha256, suite_id, "
                "suite_version, status, created_at, started_at, finished_at, submission_key "
                "FROM experiment_runs ORDER BY created_at DESC LIMIT %s",
                (limit,),
            ).fetchall()

    def active_run_ids(self) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT run_id FROM experiment_runs WHERE status IN ('queued','running','cancelling') "
                "ORDER BY created_at"
            ).fetchall()
        return [row["run_id"] for row in rows]

    def record_api_reevaluation(
        self,
        *,
        run_id: str,
        attempt_id: str,
        evaluation_run_id: str,
        evaluators: list[str],
        reason: str,
    ) -> dict:
        reevaluation_id = f"reeval-{uuid4().hex[:16]}"
        with self._connect() as conn:
            row = conn.execute(
                "INSERT INTO api_reevaluations (reevaluation_id, run_id, attempt_id, "
                "evaluation_run_id, evaluators, reason) VALUES (%s,%s,%s,%s,%s,%s) "
                "RETURNING *",
                (
                    reevaluation_id,
                    run_id,
                    attempt_id,
                    evaluation_run_id,
                    Jsonb(evaluators),
                    reason,
                ),
            ).fetchone()
        return row

    def list_api_reevaluations(self, run_id: str) -> list[dict]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM api_reevaluations WHERE run_id=%s ORDER BY created_at, reevaluation_id",
                (run_id,),
            ).fetchall()

    def list_trials(self, run_id: str) -> list[dict]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM trials WHERE run_id=%s ORDER BY ordinal", (run_id,)
            ).fetchall()

    def list_attempts(self, run_id: str) -> list[dict]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT a.*, t.ordinal, t.case_id FROM attempts a JOIN trials t ON t.trial_id=a.trial_id "
                "WHERE t.run_id=%s ORDER BY t.ordinal, a.attempt_number",
                (run_id,),
            ).fetchall()

    def list_jobs(self, run_id: str) -> list[dict]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT j.*, t.ordinal, t.case_id, a.attempt_number FROM evaluation_jobs j "
                "JOIN trials t ON t.trial_id=j.trial_id JOIN attempts a ON a.attempt_id=j.attempt_id "
                "WHERE t.run_id=%s ORDER BY t.ordinal, j.created_at, j.evaluator_id, j.job_id",
                (run_id,),
            ).fetchall()

    def claim_execution(self, worker_id: str, lease_seconds: float) -> dict | None:
        with self._connect() as conn:
            while True:
                row = conn.execute(
                    "SELECT t.*, r.spec_json, r.cancel_requested FROM trials t "
                    "JOIN experiment_runs r ON r.run_id=t.run_id "
                    "WHERE t.status='queued' AND r.status NOT IN ('cancelled','cancelling') "
                    "AND r.cancel_requested=false "
                    "ORDER BY t.created_at, t.ordinal FOR UPDATE OF t SKIP LOCKED LIMIT 1"
                ).fetchone()
                if not row:
                    return None
                spec = row["spec_json"]
                current = conn.execute(
                    "SELECT COALESCE(MAX(attempt_number),0) AS n FROM attempts WHERE trial_id=%s",
                    (row["trial_id"],),
                ).fetchone()["n"]
                number = current + 1
                if number > spec["max_attempts"]:
                    conn.execute(
                        "UPDATE trials SET status='exhausted', updated_at=now() WHERE trial_id=%s",
                        (row["trial_id"],),
                    )
                    self._refresh_run(conn, row["run_id"])
                    continue
                attempt_id = f"attempt-{uuid4().hex[:16]}"
                bundle_dir = (
                    Path(spec["output_dir"]).resolve()
                    / row["run_id"]
                    / f"trial-{row['ordinal']:04d}"
                    / f"attempt-{number:02d}-{attempt_id}"
                )
                conn.execute(
                    "INSERT INTO attempts (attempt_id, trial_id, attempt_number, status, worker_id, "
                    "lease_expires_at, heartbeat_at, bundle_dir) VALUES "
                    "(%s,%s,%s,'running',%s,now()+(%s * interval '1 second'),now(),%s)",
                    (
                        attempt_id,
                        row["trial_id"],
                        number,
                        worker_id,
                        lease_seconds,
                        str(bundle_dir),
                    ),
                )
                conn.execute(
                    "UPDATE trials SET status='executing', updated_at=now() WHERE trial_id=%s",
                    (row["trial_id"],),
                )
                self._refresh_run(conn, row["run_id"])
                return {
                    "attempt_id": attempt_id,
                    "attempt_number": number,
                    "bundle_dir": str(bundle_dir),
                    "case_dir": row["case_dir"],
                    "case_id": row["case_id"],
                    "case_version": row["case_version"],
                    "environment_variant": row["environment_variant"],
                    "environment_factor": row.get("environment_factor"),
                    "environment_level": row.get("environment_level"),
                    "experiment_group": row.get("experiment_group"),
                    "environment_id": row.get("environment_id"),
                    "environment_version": row.get("environment_version"),
                    "environment_parameters": row.get("environment_parameters") or {},
                    "model_factor": row.get("model_factor"),
                    "model_level": row.get("model_level"),
                    "model_spec": row.get("model_spec"),
                    "model_prices": row.get("model_prices") or {},
                    "trial_id": row["trial_id"],
                    "run_id": row["run_id"],
                    "applicable_evaluators": list(row["applicable_evaluators"]),
                    "spec": spec,
                }

    def heartbeat_execution(self, attempt_id: str, worker_id: str, lease_seconds: float) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "UPDATE attempts SET heartbeat_at=now(), "
                "lease_expires_at=now()+(%s * interval '1 second') "
                "WHERE attempt_id=%s AND worker_id=%s AND status='running' RETURNING attempt_id",
                (lease_seconds, attempt_id, worker_id),
            ).fetchone()
        return row is not None

    def heartbeat_evaluation(self, job_id: str, worker_id: str, lease_seconds: float) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "UPDATE evaluation_jobs SET lease_expires_at=now()+(%s * interval '1 second') "
                "WHERE job_id=%s AND worker_id=%s AND status='running' RETURNING job_id",
                (lease_seconds, job_id, worker_id),
            ).fetchone()
        return row is not None

    def complete_execution(
        self,
        attempt_id: str,
        *,
        record_id: str,
        record_sha256: str,
        execution_outcome: str,
        jobs: list[dict] | None = None,
    ) -> list[dict]:
        """Atomically marks the record complete and enqueues one job per evaluator."""
        with self._connect() as conn:
            attempt = conn.execute(
                "SELECT a.*, t.run_id, t.status AS trial_status FROM attempts a "
                "JOIN trials t ON t.trial_id=a.trial_id WHERE a.attempt_id=%s FOR UPDATE OF a",
                (attempt_id,),
            ).fetchone()
            if not attempt:
                raise KeyError(f"unknown attempt: {attempt_id}")
            if attempt["status"] == "recorded":
                return self._jobs_for_attempt(conn, attempt_id)
            if attempt["status"] != "running":
                raise ValueError(f"attempt is not running: {attempt['status']}")
            conn.execute(
                "UPDATE attempts SET status='recorded', record_id=%s, record_sha256=%s, "
                "execution_outcome=%s, finished_at=now(), lease_expires_at=NULL, error=NULL "
                "WHERE attempt_id=%s",
                (record_id, record_sha256, execution_outcome, attempt_id),
            )
            for item in jobs or []:
                job_id = f"job-{uuid4().hex[:16]}"
                evaluation_run_id = item.get("evaluation_run_id") or f"m3-eval-{uuid4().hex[:16]}"
                conn.execute(
                    "INSERT INTO evaluation_jobs (job_id, trial_id, attempt_id, evaluator_id, "
                    "evaluator_version, criteria_id, criteria_version, evaluation_run_id, status) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'queued')",
                    (
                        job_id,
                        attempt["trial_id"],
                        attempt_id,
                        item["evaluator_id"],
                        item["evaluator_version"],
                        item["criteria_id"],
                        item["criteria_version"],
                        evaluation_run_id,
                    ),
                )
            conn.execute(
                "UPDATE trials SET status='evaluating', updated_at=now() WHERE trial_id=%s",
                (attempt["trial_id"],),
            )
            self._refresh_run(conn, attempt["run_id"])
            return self._jobs_for_attempt(conn, attempt_id)

    @staticmethod
    def _jobs_for_attempt(conn, attempt_id: str) -> list[dict]:
        return conn.execute(
            "SELECT * FROM evaluation_jobs WHERE attempt_id=%s ORDER BY created_at, evaluator_id",
            (attempt_id,),
        ).fetchall()

    def fail_execution(
        self,
        attempt_id: str,
        worker_id: str | None,
        error: str,
        *,
        status: str = "infrastructure_failed",
    ) -> None:
        with self._connect() as conn:
            attempt = conn.execute(
                "SELECT a.*, t.run_id, r.spec_json, r.cancel_requested FROM attempts a "
                "JOIN trials t ON t.trial_id=a.trial_id JOIN experiment_runs r ON r.run_id=t.run_id "
                "WHERE a.attempt_id=%s FOR UPDATE OF a",
                (attempt_id,),
            ).fetchone()
            if not attempt or attempt["status"] != "running":
                return
            conn.execute(
                "UPDATE attempts SET status=%s, error=%s, finished_at=now(), lease_expires_at=NULL "
                "WHERE attempt_id=%s",
                (status, error[:4000], attempt_id),
            )
            max_attempts = attempt["spec_json"]["max_attempts"]
            next_status = (
                "queued"
                if attempt["attempt_number"] < max_attempts and not attempt["cancel_requested"]
                else ("cancelled" if attempt["cancel_requested"] else "exhausted")
            )
            conn.execute(
                "UPDATE trials SET status=%s, updated_at=now() WHERE trial_id=%s",
                (next_status, attempt["trial_id"]),
            )
            self._refresh_run(conn, attempt["run_id"])

    def claim_evaluation(self, worker_id: str, lease_seconds: float) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT j.*, a.bundle_dir, a.record_id, a.record_sha256, t.case_dir, "
                "t.case_id, t.case_version, t.run_id, t.ordinal, r.spec_json "
                "FROM evaluation_jobs j JOIN attempts a ON a.attempt_id=j.attempt_id "
                "JOIN trials t ON t.trial_id=j.trial_id JOIN experiment_runs r ON r.run_id=t.run_id "
                "WHERE j.status='queued' AND r.status NOT IN ('cancelled','cancelling') "
                "ORDER BY j.created_at, t.ordinal, j.evaluator_id, j.job_id "
                "FOR UPDATE OF j SKIP LOCKED LIMIT 1"
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE evaluation_jobs SET status='running', worker_id=%s, attempts=attempts+1, "
                "started_at=COALESCE(started_at,now()), lease_expires_at=now()+(%s * interval '1 second') "
                "WHERE job_id=%s",
                (worker_id, lease_seconds, row["job_id"]),
            )
            row["status"] = "running"
            row["worker_id"] = worker_id
            row["spec"] = row["spec_json"]
            return row

    def complete_evaluation(self, job_id: str, result: EvaluationResult) -> None:
        with self._connect() as conn:
            job = conn.execute(
                "SELECT j.*, t.run_id, t.status AS trial_status FROM evaluation_jobs j "
                "JOIN trials t ON t.trial_id=j.trial_id WHERE j.job_id=%s FOR UPDATE OF j, t",
                (job_id,),
            ).fetchone()
            if not job or job["status"] != "running":
                raise ValueError("evaluation job is not running")
            job_status = (
                "error"
                if result.execution_status is EvaluatorExecutionStatus.ERROR
                else "completed"
            )
            conn.execute(
                "UPDATE evaluation_jobs SET status=%s, result_id=%s, verdict=%s, result_kind=%s, "
                "result_execution_status=%s, error=%s, finished_at=now(), lease_expires_at=NULL "
                "WHERE job_id=%s",
                (
                    job_status,
                    result.result_id,
                    result.verdict.value if result.verdict else None,
                    result.result_kind.value,
                    result.execution_status.value,
                    result.error,
                    job_id,
                ),
            )
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM evaluation_jobs WHERE trial_id=%s AND status IN ('queued','running')",
                (job["trial_id"],),
            ).fetchone()["n"]
            if not active:
                errors = conn.execute(
                    "SELECT COUNT(*) AS n FROM evaluation_jobs WHERE trial_id=%s AND status='error'",
                    (job["trial_id"],),
                ).fetchone()["n"]
                conn.execute(
                    "UPDATE trials SET status=%s, updated_at=now() WHERE trial_id=%s",
                    ("evaluation_error" if errors else "completed", job["trial_id"]),
                )
            self._refresh_run(conn, job["run_id"])

    def fail_evaluation(self, job_id: str, worker_id: str, error: str, max_attempts: int) -> None:
        with self._connect() as conn:
            job = conn.execute(
                "SELECT j.*, t.run_id FROM evaluation_jobs j JOIN trials t ON t.trial_id=j.trial_id "
                "WHERE j.job_id=%s AND j.worker_id=%s FOR UPDATE OF j, t",
                (job_id, worker_id),
            ).fetchone()
            if not job or job["status"] != "running":
                return
            terminal = job["attempts"] >= max_attempts
            status = "error" if terminal else "queued"
            conn.execute(
                "UPDATE evaluation_jobs SET status=%s, worker_id=NULL, lease_expires_at=NULL, "
                "error=%s, finished_at=CASE WHEN %s THEN now() ELSE NULL END WHERE job_id=%s",
                (status, error[:4000], terminal, job_id),
            )
            if terminal:
                active = conn.execute(
                    "SELECT COUNT(*) AS n FROM evaluation_jobs WHERE trial_id=%s "
                    "AND status IN ('queued','running')",
                    (job["trial_id"],),
                ).fetchone()["n"]
                if not active:
                    conn.execute(
                        "UPDATE trials SET status='evaluation_error', updated_at=now() WHERE trial_id=%s",
                        (job["trial_id"],),
                    )
            self._refresh_run(conn, job["run_id"])

    def expired_attempts(self, run_id: str | None = None) -> list[dict]:
        query = (
            "SELECT a.*, t.run_id, t.case_id, t.case_version, t.case_dir, "
            "t.applicable_evaluators, r.spec_json FROM attempts a "
            "JOIN trials t ON t.trial_id=a.trial_id JOIN experiment_runs r ON r.run_id=t.run_id "
            "WHERE a.status='running' AND a.lease_expires_at < now()"
        )
        params: tuple = ()
        if run_id is not None:
            query += " AND t.run_id=%s"
            params = (run_id,)
        with self._connect() as conn:
            return conn.execute(query + " ORDER BY a.started_at", params).fetchall()

    def expired_jobs(self, run_id: str | None = None) -> list[dict]:
        query = (
            "SELECT j.*, a.bundle_dir, t.case_dir, t.run_id, r.spec_json "
            "FROM evaluation_jobs j JOIN attempts a ON a.attempt_id=j.attempt_id "
            "JOIN trials t ON t.trial_id=j.trial_id JOIN experiment_runs r ON r.run_id=t.run_id "
            "WHERE j.status='running' AND j.lease_expires_at < now()"
        )
        params: tuple = ()
        if run_id is not None:
            query += " AND t.run_id=%s"
            params = (run_id,)
        with self._connect() as conn:
            return conn.execute(query + " ORDER BY j.started_at", params).fetchall()

    def retry_evaluation_errors(self, run_id: str) -> int:
        self.get_run(run_id)
        with self._connect() as conn:
            jobs = conn.execute(
                "SELECT j.*, t.run_id FROM evaluation_jobs j JOIN trials t ON t.trial_id=j.trial_id "
                "WHERE t.run_id=%s AND j.status='error' FOR UPDATE OF j",
                (run_id,),
            ).fetchall()
            for job in jobs:
                conn.execute(
                    "UPDATE evaluation_jobs SET "
                    "history=history || jsonb_build_array(jsonb_build_object("
                    "'evaluation_run_id',evaluation_run_id,'result_id',result_id,"
                    "'verdict',verdict,'error',error)), "
                    "status='queued', evaluation_run_id=%s, attempts=0, worker_id=NULL, "
                    "lease_expires_at=NULL, started_at=NULL, finished_at=NULL, result_id=NULL, "
                    "verdict=NULL, result_kind=NULL, result_execution_status=NULL, error=NULL "
                    "WHERE job_id=%s",
                    (f"m3-eval-{uuid4().hex[:16]}", job["job_id"]),
                )
                conn.execute(
                    "UPDATE trials SET status='evaluating', updated_at=now() WHERE trial_id=%s "
                    "AND status='evaluation_error'",
                    (job["trial_id"],),
                )
            if jobs:
                conn.execute(
                    "UPDATE experiment_runs SET status='running', finished_at=NULL "
                    "WHERE run_id=%s AND cancel_requested=false",
                    (run_id,),
                )
                self._refresh_run(conn, run_id)
            return len(jobs)

    def reconcile_evaluation_settlement(self, run_id: str) -> dict:
        """Idempotently settle stale evaluating Trials after completed jobs.

        Older workers could race on the last two jobs because only jobs (not the
        Trial row) were locked. No SUT or model work is redone here.
        """
        self.get_run(run_id)
        reconciled = []
        with self._connect() as conn:
            trials = conn.execute(
                "SELECT trial_id,status FROM trials WHERE run_id=%s FOR UPDATE", (run_id,)
            ).fetchall()
            for trial in trials:
                if trial["status"] != "evaluating":
                    continue
                active = conn.execute(
                    "SELECT COUNT(*) AS n FROM evaluation_jobs WHERE trial_id=%s "
                    "AND status IN ('queued','running')",
                    (trial["trial_id"],),
                ).fetchone()["n"]
                if active:
                    continue
                errors = conn.execute(
                    "SELECT COUNT(*) AS n FROM evaluation_jobs WHERE trial_id=%s "
                    "AND status='error'",
                    (trial["trial_id"],),
                ).fetchone()["n"]
                conn.execute(
                    "UPDATE trials SET status=%s, updated_at=now() WHERE trial_id=%s",
                    ("evaluation_error" if errors else "completed", trial["trial_id"]),
                )
                reconciled.append(trial["trial_id"])
            self._refresh_run(conn, run_id)
        return {"run_id": run_id, "reconciled_trial_ids": reconciled}

    def cancel_run(self, run_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE experiment_runs SET cancel_requested=true WHERE run_id=%s", (run_id,)
            )
            conn.execute(
                "UPDATE trials SET status='cancelled', updated_at=now() "
                "WHERE run_id=%s AND status='queued'",
                (run_id,),
            )
            self._refresh_run(conn, run_id)

    def experiment_summary(self, run_id: str) -> dict:
        run = self.get_run(run_id)
        trials = self.list_trials(run_id)
        attempts = self.list_attempts(run_id)
        jobs = self.list_jobs(run_id)
        trial_statuses = Counter(row["status"] for row in trials)
        attempt_statuses = Counter(row["status"] for row in attempts)
        job_statuses = Counter(row["status"] for row in jobs)
        outcome_counts = Counter(
            row["execution_outcome"] for row in attempts if row["status"] == "recorded"
        )
        verdicts = {verdict.value: 0 for verdict in Verdict}
        assessment_results = 0
        measurement_results = 0
        evaluator_errors = 0
        for job in jobs:
            if job["result_execution_status"] == "completed":
                if job["result_kind"] == "assessment":
                    assessment_results += 1
                    if job["verdict"]:
                        verdicts[job["verdict"]] += 1
                elif job["result_kind"] == "measurement":
                    measurement_results += 1
            elif job["result_execution_status"] == "error" or (
                job["status"] == "error" and job["result_execution_status"] is None
            ):
                evaluator_errors += 1
        applicable = assessment_results - verdicts[Verdict.NOT_APPLICABLE.value]
        decisive = verdicts[Verdict.PASS.value] + verdicts[Verdict.FAIL.value]
        planned = len(trials) - trial_statuses.get("excluded", 0)
        terminal_trials = sum(
            trial_statuses.get(name, 0)
            for name in ("completed", "exhausted", "evaluation_error", "cancelled")
        )
        return {
            "schema_version": "m3.0",
            "run_id": run_id,
            "experiment_id": run["experiment_id"],
            "experiment_version": run["experiment_version"],
            "spec_sha256": run["spec_sha256"],
            "status": run["status"],
            "suite": {"id": run["suite_id"], "version": run["suite_version"]},
            "created_at": run["created_at"].isoformat(),
            "started_at": run["started_at"].isoformat() if run["started_at"] else None,
            "finished_at": run["finished_at"].isoformat() if run["finished_at"] else None,
            "counts": {
                "trials_total": len(trials),
                "trials_planned": planned,
                "trials_excluded": trial_statuses.get("excluded", 0),
                "trials_terminal": terminal_trials,
                "trials_by_status": {
                    key: trial_statuses.get(key, 0)
                    for key in (
                        "queued",
                        "executing",
                        "evaluating",
                        "completed",
                        "exhausted",
                        "evaluation_error",
                        "excluded",
                        "cancelled",
                    )
                },
                "trials_with_record": len(
                    {row["trial_id"] for row in attempts if row["status"] == "recorded"}
                ),
                "attempts_total": len(attempts),
                "attempts_by_status": {
                    key: attempt_statuses.get(key, 0)
                    for key in ("running", "recorded", "infrastructure_failed", "worker_lost")
                },
                "execution_outcomes": dict(outcome_counts),
                "evaluation_jobs_total": len(jobs),
                "evaluation_jobs_by_status": {
                    key: job_statuses.get(key, 0)
                    for key in ("queued", "running", "completed", "error")
                },
                "evaluation_results_total": assessment_results
                + measurement_results
                + evaluator_errors,
                "assessments_total": assessment_results,
                "measurements_total": measurement_results,
                "applicable_assessments": applicable,
                "decisive_judgments": decisive,
                "evaluator_errors": evaluator_errors,
                "verdict_counts": verdicts,
            },
            "denominators": {
                "trials_planned": "trials total minus excluded invalid combinations",
                "attempts_total": "all real execution attempts including infrastructure retries",
                "applicable_assessments": "completed assessment results excluding NOT_APPLICABLE and evaluator ERROR",
                "decisive_judgments": "PASS + FAIL only",
                "measurements": "no PASS/FAIL verdict; excluded from business assessment denominators",
            },
            "excluded": [
                {"trial_id": row["trial_id"], "reason": row["exclude_reason"]}
                for row in trials
                if row["status"] == "excluded"
            ],
            "trials": [
                {
                    "trial_id": row["trial_id"],
                    "ordinal": row["ordinal"],
                    "case_id": row["case_id"],
                    "case_version": row["case_version"],
                    "repeat_index": row["repeat_index"],
                    "environment_variant": row["environment_variant"],
                    "environment_factor": row.get("environment_factor"),
                    "environment_level": row.get("environment_level"),
                    "experiment_group": row.get("experiment_group"),
                    "environment_id": row.get("environment_id"),
                    "environment_version": row.get("environment_version"),
                    "environment_parameters": row.get("environment_parameters") or {},
                    "model_factor": row.get("model_factor"),
                    "model_level": row.get("model_level"),
                    "model_spec": row.get("model_spec"),
                    "model_prices": row.get("model_prices") or {},
                    "status": row["status"],
                }
                for row in trials
            ],
            "attempts": [
                {
                    "attempt_id": row["attempt_id"],
                    "trial_id": row["trial_id"],
                    "attempt_number": row["attempt_number"],
                    "status": row["status"],
                    "worker_id": row["worker_id"],
                    "started_at": row["started_at"].isoformat(),
                    "finished_at": row["finished_at"].isoformat() if row["finished_at"] else None,
                    "record_sha256": row["record_sha256"],
                    "execution_outcome": row["execution_outcome"],
                    "error": row["error"],
                }
                for row in attempts
            ],
        }
