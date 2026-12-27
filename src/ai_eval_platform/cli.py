"""Single supported M1 operation: run one offline or authorized real Attempt."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from inspect_ai.model import GenerateConfig, ModelCost, get_model, set_model_cost

from .config import RunConfig, load_run_config
from .contracts import EvaluatorExecutionStatus
from .environments import load_case, load_executable_case
from .evaluation import (
    aggregate_evaluation_run,
    builtin_registry,
    compare_evaluation_runs,
    evaluate_record,
    reevaluate_record,
)
from .local_mock import outputs as mock_outputs
from .model_guard import GuardedEvidenceModel
from .experiment import load_experiment_config
from .postgres_store import PostgresExperimentStore
from .runner import InspectRunner
from .store import EvidenceBundle
from .suite import load_suite


def build_model(config: RunConfig):
    spec = config.model
    if spec.provider == "inspect-mock" and spec.model == "mockllm/model":
        model = get_model(
            "mockllm/model",
            memoize=False,
            custom_outputs=mock_outputs(
                config.local_mock_script or "", config.local_mock_delay_seconds
            ),
        )
        return model, None, None, None
    if spec.provider != "deepseek":
        raise RuntimeError(f"unsupported provider in this slice: {spec.provider}")
    credential = os.environ.get(spec.credential_env or "")
    if not credential:
        raise RuntimeError(
            f"missing credential environment variable {spec.credential_env}; no model call was made"
        )
    if (
        config.input_price_per_million is None
        or config.output_price_per_million is None
        or config.limits.max_output_tokens is None
    ):
        raise RuntimeError(
            "real DeepSeek configuration requires explicit prices and max_output_tokens"
        )
    route = spec.model
    if not route.startswith("deepseek/"):
        raise RuntimeError("DeepSeek model route must start with deepseek/")
    price = ModelCost(
        input=config.input_price_per_million,
        output=config.output_price_per_million,
        input_cache_write=config.input_price_per_million,
        # This config deliberately has no discounted cache price: treat cached
        # input as a cache miss for an upper-bound estimate.
        input_cache_read=config.input_price_per_million,
    )
    set_model_cost(route, price)
    max_tokens = config.limits.max_output_tokens
    base = get_model(
        route,
        memoize=False,
        config=GenerateConfig(
            max_tokens=max_tokens,
            max_retries=0,
            reasoning_effort=spec.parameters.get("reasoning_effort", "none"),
            timeout=240,
        ),
        max_retries=0,
        client_timeout=240,
    )
    if base.api.client.max_retries != 0 or str(base) != route:
        raise RuntimeError("provider did not accept the configured no-retry model")
    return base, credential, config.input_price_per_million, config.output_price_per_million


def run(config: RunConfig) -> tuple[dict, int]:
    case = load_case(Path(config.case_dir))
    if case.environment.id != "csv_fixture":
        raise RuntimeError("this M1 slice supports only the csv_fixture environment")
    model, credential, input_price, output_price = build_model(config)
    output_root = Path(config.output_dir) / (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:8]
    )
    bundle = EvidenceBundle(output_root, create=True)
    runner = InspectRunner(case, config.model, config.limits)
    if credential is not None and not isinstance(model, GuardedEvidenceModel):
        # Runner wraps the provider model itself; this branch only documents
        # that no plain provider call is made outside the guarded runner.
        pass
    record, digest = runner.run(
        bundle,
        model,
        credential=credential,
        input_price=input_price,
        output_price=output_price,
    )
    registry = builtin_registry()
    requests = registry.requests_for_case(case)
    # Evaluation receives only immutable record data and the read-only store.
    loaded, loaded_digest = bundle.load_record(digest)
    assert loaded.record_id == record.record_id and loaded_digest == digest
    evaluation = evaluate_record(
        loaded,
        digest,
        bundle,
        requests,
        registry,
        mode="initial",
    )
    summary = {
        "run_dir": str(output_root),
        "record_id": record.record_id,
        "record_sha256": digest,
        "model": record.model.model,
        "model_calls": len(record.model_calls),
        "execution_outcome": record.outcome.kind.value,
        "evaluation_run_id": evaluation.run.evaluation_run_id,
        "evaluations": [
            {
                "evaluator_id": result.evaluator_id,
                "execution_status": result.execution_status.value,
                "verdict": result.verdict.value if result.verdict else None,
                "result_kind": result.result_kind.value,
                "summary": result.summary,
                "result_path": f"evaluations/{result.result_id}.json",
            }
            for result in evaluation.results
        ],
    }
    exit_code = (
        2
        if any(
            result.execution_status is EvaluatorExecutionStatus.ERROR
            for result in evaluation.results
        )
        else 0
    )
    return summary, exit_code


def reevaluate(
    record_dir: Path, case_dir: Path, reason: str, evaluator_selector: set[str] | None = None
) -> dict:
    bundle = EvidenceBundle(record_dir)
    case = load_executable_case(case_dir)
    outcome = reevaluate_record(
        bundle,
        case,
        builtin_registry(),
        reason=reason,
        evaluator_selector=evaluator_selector,
    )
    return {
        "record_dir": str(record_dir),
        "record_id": outcome.run.record_id,
        "record_sha256": outcome.run.record_sha256,
        "evaluation_run_id": outcome.run.evaluation_run_id,
        "mode": outcome.run.mode,
        "results": [
            {
                "result_id": result.result_id,
                "evaluator_id": result.evaluator_id,
                "evaluator_version": result.evaluator_version,
                "result_kind": result.result_kind.value,
                "execution_status": result.execution_status.value,
                "verdict": result.verdict.value if result.verdict else None,
                "summary": result.summary,
            }
            for result in outcome.results
        ],
    }


def main(argv: list[str] | None = None) -> int:
    # Inspect installs its own Rich console/output handling during execution.
    # Keep the caller's streams so the final machine-readable summary is not
    # swallowed by that framework setup.
    output_stream = sys.stdout
    error_stream = sys.stderr
    parser = argparse.ArgumentParser(prog="ai-eval")
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run", help="execute and evaluate one Attempt")
    run_parser.add_argument("--config", type=Path, required=True)
    reeval_parser = commands.add_parser(
        "reevaluate", help="evaluate a saved record without running SUT"
    )
    reeval_parser.add_argument("--record", dest="record_dir", type=Path, required=True)
    reeval_parser.add_argument("--case", dest="case_dir", type=Path, required=True)
    reeval_parser.add_argument("--reason", required=True)
    reeval_parser.add_argument("--evaluators", help="comma-separated evaluator@version selector")
    suite_parser = commands.add_parser("suite", help="inspect versioned Test Suite manifests")
    suite_commands = suite_parser.add_subparsers(dest="suite_command", required=True)
    suite_validate = suite_commands.add_parser(
        "validate", help="validate case references and metadata"
    )
    suite_validate.add_argument("--manifest", type=Path, required=True)
    aggregate_parser = commands.add_parser(
        "aggregate", help="aggregate one immutable EvaluationRun"
    )
    aggregate_parser.add_argument("--record", dest="record_dir", type=Path, required=True)
    aggregate_parser.add_argument("--evaluation-run", required=True)
    compare_parser = commands.add_parser("compare", help="display two EvaluationRuns side by side")
    for side in ("left", "right"):
        compare_parser.add_argument(f"--{side}-record", type=Path, required=True)
        compare_parser.add_argument(f"--{side}-evaluation-run", required=True)
    experiment_parser = commands.add_parser(
        "experiment", help="durable PostgreSQL-backed batch experiments"
    )
    experiment_commands = experiment_parser.add_subparsers(dest="experiment_command", required=True)
    experiment_run = experiment_commands.add_parser(
        "run", help="plan and run an experiment with workers"
    )
    experiment_run.add_argument("--config", type=Path, required=True)
    experiment_run.add_argument("--workers", type=int)
    for name in ("status", "retry-evaluations", "reconcile", "cancel"):
        sub = experiment_commands.add_parser(name)
        sub.add_argument("--config", type=Path, required=True)
        sub.add_argument("--run-id", required=True)
    experiment_preflight = experiment_commands.add_parser(
        "preflight", help="read-only exact boundary check; no Run or model call"
    )
    experiment_preflight.add_argument("--config", type=Path, required=True)
    experiment_preflight.add_argument("--workers", type=int)
    worker_parser = commands.add_parser("worker", help="process durable execution/evaluation jobs")
    worker_parser.add_argument("--config", type=Path, required=True)
    worker_parser.add_argument("--run-id", required=True)
    worker_parser.add_argument("--worker-id", required=True)
    worker_parser.add_argument("--max-jobs", type=int)
    worker_daemon = commands.add_parser(
        "worker-daemon", help="local supervisor polling PostgreSQL for queued Experiments"
    )
    worker_daemon.add_argument("--database-url-env", default="AI_EVAL_DATABASE_URL")
    worker_daemon.add_argument("--poll-seconds", type=float, default=1.0)
    api_parser = commands.add_parser("api", help="run the trusted-local FastAPI service")
    api_parser.add_argument("--host", default="127.0.0.1")
    api_parser.add_argument("--port", type=int, default=8000)
    api_parser.add_argument("--profiles", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            # Inspect's service-level log line goes to the current stdout during
            # execution. Keep stdout as one JSON document for callers by routing
            # framework diagnostics to stderr.
            with contextlib.redirect_stdout(error_stream), contextlib.redirect_stderr(error_stream):
                config = load_run_config(args.config)
                summary, code = run(config)
        elif args.command == "api":
            import uvicorn

            from .api import create_app

            app = create_app(profiles_path=args.profiles)
            uvicorn.run(app, host=args.host, port=args.port, log_level="info")
            return 0
        elif args.command == "worker-daemon":
            from .worker import serve_worker_daemon

            database_url = os.environ.get(args.database_url_env)
            if not database_url:
                raise RuntimeError(
                    f"missing PostgreSQL URL environment variable {args.database_url_env}"
                )
            serve_worker_daemon(database_url, poll_seconds=args.poll_seconds)
            return 0
        elif args.command == "reevaluate":
            selector = set(args.evaluators.split(",")) if args.evaluators else None
            summary, code = reevaluate(args.record_dir, args.case_dir, args.reason, selector), 0
        elif args.command == "suite":
            suite = load_suite(args.manifest)
            summary, code = (
                {
                    "schema_version": suite.spec.schema_version,
                    "id": suite.spec.id,
                    "version": suite.spec.version,
                    "valid": True,
                    "cases": [
                        {
                            "id": ref.id,
                            "version": ref.version,
                            "scenario": ref.scenario,
                            "capabilities": list(ref.capabilities),
                            "environment_variant": ref.environment_variant,
                            "applicable_evaluators": list(ref.applicable_evaluators),
                        }
                        for ref in suite.spec.cases
                    ],
                },
                0,
            )
        elif args.command == "aggregate":
            summary, code = (
                aggregate_evaluation_run(EvidenceBundle(args.record_dir), args.evaluation_run),
                0,
            )
        elif args.command == "compare":
            summary, code = (
                compare_evaluation_runs(
                    EvidenceBundle(args.left_record),
                    args.left_evaluation_run,
                    EvidenceBundle(args.right_record),
                    args.right_evaluation_run,
                    left_label="left",
                    right_label="right",
                ),
                0,
            )
        elif args.command == "worker":
            from .worker import ExperimentWorker

            config = load_experiment_config(args.config)
            store = PostgresExperimentStore(config.database_url())
            worker = ExperimentWorker(store, args.worker_id)
            handled = worker.work_until_done(args.run_id, max_jobs=args.max_jobs)
            summary, code = (
                {
                    "schema_version": "m3.0",
                    "worker_id": args.worker_id,
                    "run_id": args.run_id,
                    "handled_jobs": handled,
                    "run_status": store.get_run(args.run_id)["status"],
                },
                0,
            )
        else:
            from .worker import preflight_experiment, run_experiment_workers

            config = load_experiment_config(args.config)
            if args.experiment_command == "preflight":
                summary = preflight_experiment(args.config, workers=args.workers)
                store = PostgresExperimentStore(config.database_url())
                summary["database_reachable"] = store.ping()
                summary["database_runs_created"] = False
                print(json.dumps(summary, ensure_ascii=False, indent=2), file=output_stream)
                return 0
            database_url = config.database_url()
            if args.experiment_command == "run":
                summary = run_experiment_workers(database_url, args.config, workers=args.workers)
                code = (
                    0
                    if all(item["exit_code"] == 0 for item in summary["workers"])
                    and summary["summary"]["status"]
                    in ("completed", "completed_with_errors", "cancelled")
                    else 2
                )
            else:
                store = PostgresExperimentStore(database_url)
                if args.experiment_command == "status":
                    summary, code = store.experiment_summary(args.run_id), 0
                elif args.experiment_command == "retry-evaluations":
                    retried = store.retry_evaluation_errors(args.run_id)
                    summary = {
                        "retried_jobs": retried,
                        "summary": store.experiment_summary(args.run_id),
                    }
                    code = 0
                elif args.experiment_command == "reconcile":
                    reconciled = store.reconcile_evaluation_settlement(args.run_id)
                    summary = {
                        **reconciled,
                        "summary": store.experiment_summary(args.run_id),
                    }
                    code = 0
                else:
                    store.cancel_run(args.run_id)
                    summary, code = store.experiment_summary(args.run_id), 0
    except Exception as exc:
        print(f"ai-eval: {type(exc).__name__}: {exc}", file=error_stream)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2), file=output_stream)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
