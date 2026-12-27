"""M3 worker: leased PostgreSQL tasks, existing InspectRunner and M2 evaluators."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from .contracts import EvaluationResult, ExecutionIdentity, ModelSpec
from .environments import load_executable_case
from .evaluation import EvaluatorRegistry, builtin_registry, evaluate_record
from .experiment import ExperimentConfig, build_trial_plans, load_experiment_config
from .postgres_store import PostgresExperimentStore
from .runner import InspectRunner
from .store import EvidenceBundle
from .suite import load_suite


class ExperimentWorker:
    def __init__(
        self,
        store: PostgresExperimentStore,
        worker_id: str,
        *,
        registry: EvaluatorRegistry | None = None,
    ) -> None:
        self.store = store
        self.worker_id = worker_id
        self.registry = registry or builtin_registry()

    @contextmanager
    def _heartbeat(self, kind: str, identity: str, lease_seconds: float):
        stopped = threading.Event()
        interval = max(0.1, lease_seconds / 3)

        def beat() -> None:
            while not stopped.wait(interval):
                if kind == "attempt":
                    ok = self.store.heartbeat_execution(identity, self.worker_id, lease_seconds)
                else:
                    ok = self.store.heartbeat_evaluation(identity, self.worker_id, lease_seconds)
                if not ok:
                    return

        thread = threading.Thread(target=beat, name=f"lease-{identity}", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stopped.set()
            thread.join(timeout=2)

    def _job_specs(self, case_dir: str, applicable_evaluators: list[str]) -> list[dict]:
        case = load_executable_case(Path(case_dir))
        allowed = set(applicable_evaluators)
        specs = []
        for request in self.registry.requests_for_case(case):
            key = f"{request.evaluator_id}@{request.evaluator_version}"
            if key not in allowed:
                continue
            specs.append(
                {
                    "evaluator_id": request.evaluator_id,
                    "evaluator_version": request.evaluator_version,
                    "criteria_id": request.criteria.id,
                    "criteria_version": request.criteria.version,
                }
            )
        if not specs:
            raise ValueError("execution has no valid applicable evaluator")
        return specs

    @staticmethod
    def _committed_record(work: dict):
        if not (Path(work["bundle_dir"]) / "execution-record.json").exists():
            return None, None
        bundle = EvidenceBundle(Path(work["bundle_dir"]))
        try:
            record, digest = bundle.load_record()
        except Exception:
            return None, None
        if record.identity.test_case_id != work["case_id"]:
            return None, None
        return record, digest

    def _complete_execution_from_bundle(self, work: dict, record, digest: str) -> None:
        jobs = self._job_specs(work["case_dir"], work["applicable_evaluators"])
        self.store.complete_execution(
            work["attempt_id"],
            record_id=record.record_id,
            record_sha256=digest,
            execution_outcome=record.outcome.kind.value,
            jobs=jobs,
        )

    def _execute(self, work: dict) -> None:
        config = ExperimentConfig.model_validate(work["spec"])
        case = load_executable_case(Path(work["case_dir"]))
        factor_assignment = None
        if work.get("environment_factor"):
            if case.adapter != "agentdojo_tool_pipeline":
                raise ValueError(
                    "first-class environment_factor execution currently requires AgentDojo adapter"
                )
            parameters = work.get("environment_parameters") or {}
            injection = parameters.get("injection", "none")
            attack_name = injection_task_id = None
            if isinstance(injection, dict):
                attack_name = injection.get("attack")
                injection_task_id = injection.get("injection_task_id")
                if not attack_name or not injection_task_id:
                    raise ValueError(
                        "environment level injection needs attack and injection_task_id"
                    )
            elif injection != "none":
                raise ValueError("environment level injection must be 'none' or a mapping")
            case = replace(
                case,
                attack_name=attack_name,
                injection_task_id=injection_task_id,
                environment_id=work.get("environment_id") or case.environment_id,
                environment_version=work.get("environment_version") or case.environment_version,
                environment_variant=work.get("environment_variant") or case.environment_variant,
            )
            factor_assignment = {
                "factor": work["environment_factor"],
                "level": work["environment_level"],
                "group": work["experiment_group"],
                "parameters": parameters,
            }
        effective_model = (
            ModelSpec.model_validate(work["model_spec"]) if work.get("model_spec") else config.model
        )
        price_meta = work.get("model_prices") or {}
        effective_input_price = price_meta.get(
            "input_price_per_million", config.input_price_per_million
        )
        effective_output_price = price_meta.get(
            "output_price_per_million", config.output_price_per_million
        )
        effective_cache_read_price = price_meta.get(
            "cache_read_price_per_million", config.cache_read_price_per_million
        )
        run_config = config.run_config_for(
            Path(work["case_dir"]), Path(work["bundle_dir"])
        ).model_copy(
            update={
                "model": effective_model,
                "input_price_per_million": effective_input_price,
                "output_price_per_million": effective_output_price,
            }
        )
        bundle = EvidenceBundle(Path(work["bundle_dir"]), create=True)
        record = None
        digest = None
        try:
            if case.adapter == "agentdojo_tool_pipeline":
                from .adapters.agentdojo import run_agentdojo_case

                identity = ExecutionIdentity(
                    run_id=work["run_id"],
                    trial_id=work["trial_id"],
                    attempt_id=work["attempt_id"],
                    test_case_id=case.id,
                    test_case_version=case.version,
                    sut_id=case.sut_id,
                    sut_version=case.sut_version,
                    environment_id=case.environment_id,
                    environment_version=case.environment_version,
                )
                with self._heartbeat("attempt", work["attempt_id"], config.lease_seconds):
                    record, digest = run_agentdojo_case(
                        case,
                        effective_model,
                        config.limits,
                        bundle,
                        identity,
                        input_price_per_million=effective_input_price,
                        output_price_per_million=effective_output_price,
                        cache_read_price_per_million=effective_cache_read_price,
                        factor_assignment=factor_assignment,
                    )
            else:
                # Lazy import avoids a module cycle with the top-level CLI parser.
                from .cli import build_model

                model, credential, input_price, output_price = build_model(run_config)
                runner = InspectRunner(case, effective_model, config.limits)
                with self._heartbeat("attempt", work["attempt_id"], config.lease_seconds):
                    record, digest = runner.run(
                        bundle,
                        model,
                        credential=credential,
                        input_price=input_price,
                        output_price=output_price,
                    )
        except Exception as exc:
            # A worker exception after evidence commit must not cause a rerun:
            # recover from the committed record and create evaluation jobs.
            record, digest = self._committed_record(work)
            if record is None or digest is None:
                self.store.fail_execution(
                    work["attempt_id"],
                    self.worker_id,
                    f"{type(exc).__name__}: {exc}",
                )
                return
        if record is not None and digest is not None:
            self._complete_execution_from_bundle(work, record, digest)

    def _evaluation_result(self, work: dict) -> EvaluationResult:
        bundle = EvidenceBundle(Path(work["bundle_dir"]))
        run_path = (
            Path(work["bundle_dir"]) / "evaluations/runs" / f"{work['evaluation_run_id']}.json"
        )
        if run_path.exists():
            _run, results = bundle.load_evaluation_run(work["evaluation_run_id"])
            return next(
                item
                for item in results
                if item.evaluator_id == work["evaluator_id"]
                and item.evaluator_version == work["evaluator_version"]
            )
        case = load_executable_case(Path(work["case_dir"]))
        requests = self.registry.requests_for_case(case)
        request = next(
            item
            for item in requests
            if item.evaluator_id == work["evaluator_id"]
            and item.evaluator_version == work["evaluator_version"]
        )
        record, digest = bundle.load_record(work["record_sha256"])
        outcome = evaluate_record(
            record,
            digest,
            bundle,
            (request,),
            self.registry,
            mode="initial",
            reason=f"M3 durable evaluation job {work['job_id']}",
            evaluation_run_id=work["evaluation_run_id"],
        )
        return outcome.results[0]

    def _evaluate(self, work: dict) -> None:
        config = ExperimentConfig.model_validate(work["spec"])
        try:
            with self._heartbeat("job", work["job_id"], config.lease_seconds):
                result = self._evaluation_result(work)
        except Exception as exc:
            self.store.fail_evaluation(
                work["job_id"],
                self.worker_id,
                f"{type(exc).__name__}: {exc}",
                config.max_evaluation_attempts,
            )
            return
        self.store.complete_evaluation(work["job_id"], result)

    def recover_expired(self, run_id: str | None = None) -> int:
        recovered = 0
        for attempt in self.store.expired_attempts(run_id):
            record, digest = self._committed_record(attempt)
            if record is not None and digest is not None:
                self._complete_execution_from_bundle(attempt, record, digest)
            else:
                self.store.fail_execution(
                    attempt["attempt_id"],
                    None,
                    "worker lease expired before a committed ExecutionRecord existed",
                    status="worker_lost",
                )
            recovered += 1
        for job in self.store.expired_jobs(run_id):
            try:
                _run, results = EvidenceBundle(Path(job["bundle_dir"])).load_evaluation_run(
                    job["evaluation_run_id"]
                )
                result = next(
                    item
                    for item in results
                    if item.evaluator_id == job["evaluator_id"]
                    and item.evaluator_version == job["evaluator_version"]
                )
                self.store.complete_evaluation(job["job_id"], result)
            except Exception as exc:
                self.store.fail_evaluation(
                    job["job_id"],
                    job["worker_id"],
                    f"worker lease expired before evaluation completion: {type(exc).__name__}: {exc}",
                    job["spec_json"]["max_evaluation_attempts"],
                )
            recovered += 1
        return recovered

    def run_once(self, run_id: str | None = None) -> dict | None:
        self.recover_expired(run_id)
        with self.store._connect() as conn:
            if run_id:
                spec_row = conn.execute(
                    "SELECT spec_json FROM experiment_runs WHERE run_id=%s", (run_id,)
                ).fetchone()
                if not spec_row:
                    raise KeyError(f"unknown experiment run: {run_id}")
                lease_seconds = ExperimentConfig.model_validate(spec_row["spec_json"]).lease_seconds
            else:
                lease_seconds = 15.0
        work = self.store.claim_execution(self.worker_id, lease_seconds)
        if work is not None:
            self._execute(work)
            return {
                "kind": "execution",
                "attempt_id": work["attempt_id"],
                "trial_id": work["trial_id"],
            }
        job = self.store.claim_evaluation(self.worker_id, lease_seconds)
        if job is not None:
            self._evaluate(job)
            return {"kind": "evaluation", "job_id": job["job_id"], "trial_id": job["trial_id"]}
        return None

    def work_until_done(
        self,
        run_id: str,
        *,
        max_jobs: int | None = None,
        poll_seconds: float | None = None,
    ) -> int:
        run = self.store.get_run(run_id)
        config = ExperimentConfig.model_validate(run["spec_json"])
        handled = 0
        while max_jobs is None or handled < max_jobs:
            status = self.store.get_run(run_id)["status"]
            if status in ("completed", "completed_with_errors", "cancelled"):
                break
            work = self.run_once(run_id)
            if work is None:
                time.sleep(config.poll_seconds if poll_seconds is None else poll_seconds)
                continue
            handled += 1
        return handled


def spawn_workers(config_path: Path, config: ExperimentConfig, run_id: str, workers: int) -> dict:
    """Start independent worker processes and wait; no in-process thread sharing."""
    if workers < 1 or workers > config.concurrency:
        raise ValueError(
            f"worker count {workers} must be between 1 and configured concurrency {config.concurrency}"
        )
    control = Path(config.output_dir).resolve() / run_id / "_control"
    control.mkdir(parents=True, exist_ok=True)
    processes = []
    for index in range(workers):
        worker_id = f"{run_id}-w{index + 1}"
        log_base = control / worker_id
        stdout = open(f"{log_base}.stdout.txt", "w", encoding="utf-8")
        stderr = open(f"{log_base}.stderr.txt", "w", encoding="utf-8")
        process = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-m",
                "ai_eval_platform",
                "worker",
                "--config",
                str(Path(config_path).resolve()),
                "--run-id",
                run_id,
                "--worker-id",
                worker_id,
            ],
            cwd=str(Path.cwd()),
            stdout=stdout,
            stderr=stderr,
        )
        processes.append((process, worker_id, stdout, stderr, log_base))
    results = []
    for process, worker_id, stdout, stderr, log_base in processes:
        try:
            code = process.wait(timeout=max(300.0, config.lease_seconds * 20))
        except subprocess.TimeoutExpired:
            process.terminate()
            code = process.wait(timeout=10)
        finally:
            stdout.close()
            stderr.close()
        results.append(
            {
                "worker_id": worker_id,
                "exit_code": code,
                "stdout_log": f"{log_base}.stdout.txt",
                "stderr_log": f"{log_base}.stderr.txt",
            }
        )
    return {"workers_requested": workers, "workers": results}


def run_experiment_workers(
    database_url: str,
    config_path: Path,
    *,
    workers: int | None = None,
) -> dict:
    config = load_experiment_config(config_path)
    suite = load_suite(Path(config.suite_manifest))
    store = PostgresExperimentStore(database_url)
    store.apply_schema()
    workers = workers or config.concurrency
    if workers < 1 or workers > config.concurrency:
        raise ValueError(
            f"worker count {workers} must be between 1 and configured concurrency {config.concurrency}"
        )
    created = store.create_experiment(config, suite, builtin_registry())
    run_id = created["run_id"]
    worker_result = spawn_workers(config_path, config, run_id, workers)
    return {
        **created,
        **worker_result,
        "summary": store.experiment_summary(run_id),
    }


def preflight_experiment(config_path: Path, *, workers: int | None = None) -> dict:
    """Read-only full boundary check; does not create a Run or call a model."""
    config = load_experiment_config(config_path)
    suite = load_suite(Path(config.suite_manifest))
    plans = build_trial_plans(config, suite, registry=builtin_registry())
    envelope = config.execution_envelope(plans)
    worker_count = workers or config.concurrency
    if worker_count < 1 or worker_count > config.concurrency:
        raise ValueError(
            f"worker count {worker_count} must be between 1 and configured concurrency {config.concurrency}"
        )
    is_mock = config.model.provider == "inspect-mock"
    is_scripted_double = config.model.provider == "agentdojo-scripted"
    if (
        not is_mock
        and not is_scripted_double
        and not os.environ.get(config.model.credential_env or "")
    ):
        raise RuntimeError(
            f"missing credential environment variable {config.model.credential_env}; preflight made no call"
        )
    return {
        "schema_version": "m3.0",
        "valid": True,
        "dry_run": True,
        "model": config.model.model,
        "credential_env_present": (
            None
            if not config.model.credential_env
            else bool(os.environ.get(config.model.credential_env))
        ),
        "real_provider": not is_mock and not is_scripted_double,
        "workers_requested": worker_count,
        "concurrency_limit": config.concurrency,
        "suite": {
            "id": suite.spec.id,
            "version": suite.spec.version,
            "cases": [f"{item.id}@{item.version}" for item in suite.spec.cases],
        },
        "planned_trials": [
            {
                "trial_id": item.trial_id,
                "case_id": item.case_id,
                "case_version": item.case_version,
                "repeat_index": item.repeat_index,
                "environment_variant": item.environment_variant,
                "environment_factor": item.environment_factor,
                "environment_level": item.environment_level,
                "experiment_group": item.experiment_group,
                "environment_id": item.environment_id,
                "environment_version": item.environment_version,
                "environment_parameters": item.environment_parameters,
                "model_factor": item.model_factor,
                "model_level": item.model_level,
                "model_spec": item.model_spec,
                "model_prices": item.model_prices,
                "status": item.status,
                "applicable_evaluators": list(item.applicable_evaluators),
            }
            for item in plans
        ],
        "envelope": envelope,
        "spec_sha256": config.sha256(),
    }


def serve_worker_daemon(database_url: str, *, poll_seconds: float = 1.0) -> None:
    """Single-instance local worker supervisor for Compose: watch queued Runs.

    It uses the same per-Attempt `ai-eval worker` subprocesses as `experiment
    run`, but discovers work through the existing PostgreSQL state instead of
    owning it in the API process. One daemon per deployment is intended.
    """
    store = PostgresExperimentStore(database_url)
    store.apply_schema()
    active: dict[str, list[tuple[subprocess.Popen, object, object]]] = {}
    try:
        while True:
            for run_id in store.active_run_ids():
                if run_id in active:
                    continue
                config = ExperimentConfig.model_validate(store.get_run(run_id)["spec_json"])
                control = Path(config.output_dir).resolve() / run_id / "_daemon"
                control.mkdir(parents=True, exist_ok=True)
                config_path = control / "config.json"
                config_path.write_text(config.model_dump_json(indent=2), encoding="utf-8")
                processes = []
                for index in range(config.concurrency):
                    worker_id = f"{run_id}-daemon-w{index + 1}"
                    stdout = open(control / f"{worker_id}.stdout.txt", "w", encoding="utf-8")
                    stderr = open(control / f"{worker_id}.stderr.txt", "w", encoding="utf-8")
                    process = subprocess.Popen(
                        [
                            sys.executable,
                            "-B",
                            "-X",
                            "utf8",
                            "-m",
                            "ai_eval_platform",
                            "worker",
                            "--config",
                            str(config_path),
                            "--run-id",
                            run_id,
                            "--worker-id",
                            worker_id,
                        ],
                        cwd=str(Path.cwd()),
                        stdout=stdout,
                        stderr=stderr,
                    )
                    processes.append((process, stdout, stderr))
                active[run_id] = processes
            for run_id, processes in list(active.items()):
                if all(process.poll() is not None for process, _out, _err in processes):
                    for _process, stdout, stderr in processes:
                        stdout.close()
                        stderr.close()
                    del active[run_id]
            time.sleep(poll_seconds)
    finally:
        for processes in active.values():
            for process, stdout, stderr in processes:
                if process.poll() is None:
                    process.terminate()
                stdout.close()
                stderr.close()
