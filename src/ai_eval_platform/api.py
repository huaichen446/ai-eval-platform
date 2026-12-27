"""Trusted-local FastAPI surface over the existing PostgreSQL/Worker framework.

User input cannot supply filesystem paths, commands, model URLs or arbitrary
provider configuration. Experiments are selected only from an operator-owned
allowlist of pinned profiles; the separate Worker daemon executes them.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import yaml
from fastapi import Depends, FastAPI, Header, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field

from .environments import load_executable_case
from .evaluation import builtin_registry, reevaluate_record
from .experiment import ExperimentConfig, load_experiment_config
from .postgres_store import PostgresExperimentStore
from .reporting import build_experiment_report
from .store import EvidenceBundle
from .suite import load_suite

API_VERSION = "1.0.0"
ROOT = Path.cwd()
DEFAULT_PROFILES = ROOT / "configs/m5-api-profiles.yaml"


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*$")


class ReevaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=500)
    evaluators: list[str] | None = Field(default=None, max_length=32)


class ProfileEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config: str


class ProfileManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "m5.0"
    profiles: dict[str, ProfileEntry]


def _load_profiles(path: Path) -> tuple[dict[str, ExperimentConfig], dict]:
    manifest = ProfileManifest.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    configs: dict[str, ExperimentConfig] = {}
    public: dict[str, dict] = {}
    for name, entry in manifest.profiles.items():
        config_path = (path.parent / entry.config).resolve()
        config = load_experiment_config(config_path)
        suite = load_suite(Path(config.suite_manifest))
        configs[name] = config
        public[name] = {
            "profile": name,
            "experiment_id": config.id,
            "experiment_version": config.version,
            "suite_id": suite.spec.id,
            "suite_version": suite.spec.version,
            "model_provider": config.model.provider,
            "model": config.model.model,
            "trials": sum(
                len(ref.factor_levels) if suite.spec.environment_factor is not None else 1
                for ref in suite.spec.cases
            )
            * (len(suite.spec.model_factor.levels) if suite.spec.model_factor is not None else 1)
            * config.repeats,
            "model_factor_levels": (
                [level.id for level in suite.spec.model_factor.levels]
                if suite.spec.model_factor is not None
                else []
            ),
            "workers": config.concurrency,
            "repeats": config.repeats,
            "max_attempts": config.max_attempts,
            "limits": config.limits.model_dump(mode="json"),
            "total_max_model_calls": config.total_max_model_calls,
            "total_max_cost_usd": config.total_max_cost_usd,
        }
    return configs, public


def _allowed_evidence(bundle: EvidenceBundle, record) -> dict[str, tuple[bytes, str]]:
    allowed: dict[str, tuple[bytes, str]] = {}
    raw_record = (bundle.root / "execution-record.json").read_bytes()
    allowed["execution-record.json"] = (raw_record, "application/json")
    refs = [item.ref for item in record.raw_evidence]
    refs.extend(record.environment_evidence.initial.files.values())
    refs.extend(record.environment_evidence.final.files.values())
    for ref in refs:
        allowed[ref.path] = (bundle.read_ref(ref), ref.media_type)
    return allowed


def _add_evaluation_paths(
    allowed: dict[str, tuple[bytes, str]], bundle: EvidenceBundle, evaluator_run_ids: list[str]
) -> None:
    for run_id in sorted(set(evaluator_run_ids)):
        path = Path("evaluations/runs") / f"{run_id}.json"
        try:
            data = (bundle.root / path).read_bytes()
        except FileNotFoundError:
            continue
        allowed[path.as_posix()] = (data, "application/json")
        _run, results = bundle.load_evaluation_run(run_id)
        for result in results:
            report_path = Path("evaluations") / f"{result.result_id}.json"
            try:
                result_data = (bundle.root / report_path).read_bytes()
            except FileNotFoundError:
                continue
            allowed[report_path.as_posix()] = (result_data, "application/json")


def create_app(
    *,
    database_url: str | None = None,
    profiles_path: Path | None = None,
    api_token: str | None = None,
) -> FastAPI:
    database_url = database_url or os.environ.get("AI_EVAL_DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("AI_EVAL_DATABASE_URL is required for the API")
    profiles_path = profiles_path or Path(os.environ.get("AI_EVAL_API_PROFILES", DEFAULT_PROFILES))
    api_token = api_token if api_token is not None else os.environ.get("AI_EVAL_API_TOKEN")
    profile_configs, profile_public = _load_profiles(profiles_path)
    store = PostgresExperimentStore(database_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store.apply_schema()
        yield

    app = FastAPI(
        title="AI Eval Platform local trusted API",
        version=API_VERSION,
        description=(
            "Local trusted-only API over PostgreSQL/Worker. Profiles are operator allowlisted; "
            "no arbitrary commands, paths, model endpoints or credentials are accepted."
        ),
        lifespan=lifespan,
    )
    app.state.store = store
    app.state.profile_configs = profile_configs

    def authorize(authorization: Annotated[str | None, Header()] = None) -> None:
        if api_token:
            expected = f"Bearer {api_token}"
            if authorization is None or not hmac.compare_digest(authorization, expected):
                raise HTTPException(status_code=401, detail="invalid or missing API bearer token")

    auth = [Depends(authorize)]

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok" if store.ping() else "unavailable", "version": API_VERSION}

    @app.get("/api/v1/profiles", dependencies=auth)
    def profiles() -> dict:
        return {"profiles": list(profile_public.values())}

    @app.post("/api/v1/experiments", status_code=status.HTTP_202_ACCEPTED, dependencies=auth)
    def submit(
        body: Submission,
        response: Response,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> dict:
        if idempotency_key is not None and (not idempotency_key or len(idempotency_key) > 128):
            raise HTTPException(status_code=422, detail="invalid Idempotency-Key")
        if body.profile not in profile_configs:
            raise HTTPException(status_code=404, detail="unknown experiment profile")
        if idempotency_key:
            existing = store.get_run_by_submission_key(idempotency_key)
            if existing:
                response.status_code = status.HTTP_200_OK
                return {
                    "run_id": existing["run_id"],
                    "status": existing["status"],
                    "profile": body.profile,
                    "idempotent_replay": True,
                }
        config = profile_configs[body.profile]
        suite = load_suite(Path(config.suite_manifest))
        created = store.create_experiment(
            config,
            suite,
            builtin_registry(),
            submission_key=idempotency_key,
        )
        return {
            "run_id": created["run_id"],
            "status": "queued",
            "profile": body.profile,
            "trials_total": created["trials_total"],
            "trials_excluded": created["trials_excluded"],
            "links": {
                "status": f"/api/v1/experiments/{created['run_id']}",
                "evidence": f"/api/v1/experiments/{created['run_id']}/evidence",
                "report": f"/api/v1/experiments/{created['run_id']}/report",
            },
        }

    def _run_or_404(run_id: str) -> dict:
        try:
            return store.get_run(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="unknown experiment run") from exc

    @app.get("/api/v1/experiments", dependencies=auth)
    def list_runs(limit: int = 50) -> dict:
        bounded = min(max(limit, 1), 200)
        rows = store.list_experiment_runs(bounded)
        return {
            "runs": [
                {
                    "run_id": row["run_id"],
                    "experiment_id": row["experiment_id"],
                    "experiment_version": row["experiment_version"],
                    "status": row["status"],
                    "created_at": row["created_at"].isoformat(),
                    "started_at": row["started_at"].isoformat() if row["started_at"] else None,
                    "finished_at": row["finished_at"].isoformat() if row["finished_at"] else None,
                }
                for row in rows
            ]
        }

    @app.get("/api/v1/experiments/{run_id}", dependencies=auth)
    def experiment_status(run_id: str) -> dict:
        _run_or_404(run_id)
        return store.experiment_summary(run_id)

    @app.post("/api/v1/experiments/{run_id}/cancel", dependencies=auth)
    def cancel_experiment(run_id: str) -> dict:
        run = _run_or_404(run_id)
        if run["status"] in ("completed", "completed_with_errors", "cancelled"):
            raise HTTPException(status_code=409, detail="run is already terminal")
        store.cancel_run(run_id)
        return store.experiment_summary(run_id)

    @app.get("/api/v1/experiments/{run_id}/report", dependencies=auth)
    def experiment_report(run_id: str) -> dict:
        _run_or_404(run_id)
        return build_experiment_report(store, run_id)

    @app.get("/api/v1/experiments/{run_id}/evidence", dependencies=auth)
    def evidence_index(run_id: str) -> dict:
        _run_or_404(run_id)
        attempts = store.list_attempts(run_id)
        jobs = store.list_jobs(run_id)
        reevaluations = store.list_api_reevaluations(run_id)
        evidence = []
        for attempt in attempts:
            if attempt["status"] != "recorded" or not attempt["record_sha256"]:
                continue
            bundle = EvidenceBundle(Path(attempt["bundle_dir"]))
            record, _digest = bundle.load_record(attempt["record_sha256"])
            for path, (data, media_type) in _allowed_evidence(bundle, record).items():
                evidence.append(
                    {
                        "attempt_id": attempt["attempt_id"],
                        "path": f"attempts/{attempt['attempt_id']}/{path}",
                        "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "media_type": media_type,
                    }
                )
            run_ids = [
                item["evaluation_run_id"]
                for item in jobs
                if item["attempt_id"] == attempt["attempt_id"] and item["result_id"]
            ]
            run_ids.extend(
                item["evaluation_run_id"]
                for item in reevaluations
                if item["attempt_id"] == attempt["attempt_id"]
            )
            allowed = {}
            _add_evaluation_paths(allowed, bundle, run_ids)
            for path, (data, media_type) in allowed.items():
                evidence.append(
                    {
                        "attempt_id": attempt["attempt_id"],
                        "path": f"attempts/{attempt['attempt_id']}/{path}",
                        "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "media_type": media_type,
                    }
                )
        return {"run_id": run_id, "artifacts": evidence}

    @app.get("/api/v1/experiments/{run_id}/evidence/{artifact_path:path}", dependencies=auth)
    def evidence_read(run_id: str, artifact_path: str) -> Response:
        _run_or_404(run_id)
        parts = artifact_path.split("/", 2)
        if len(parts) != 3 or parts[0] != "attempts":
            raise HTTPException(status_code=404, detail="artifact is not in this run's allowlist")
        _prefix, attempt_id, relative_path = parts
        if any(part in ("", ".", "..") for part in relative_path.split("/")):
            raise HTTPException(status_code=404, detail="artifact is not in this run's allowlist")
        attempts = store.list_attempts(run_id)
        jobs = store.list_jobs(run_id)
        reevaluations = store.list_api_reevaluations(run_id)
        for attempt in attempts:
            if attempt["attempt_id"] != attempt_id:
                continue
            if attempt["status"] != "recorded" or not attempt["record_sha256"]:
                continue
            bundle = EvidenceBundle(Path(attempt["bundle_dir"]))
            record, _digest = bundle.load_record(attempt["record_sha256"])
            allowed = _allowed_evidence(bundle, record)
            run_ids = [
                item["evaluation_run_id"]
                for item in jobs
                if item["attempt_id"] == attempt["attempt_id"] and item["result_id"]
            ]
            run_ids.extend(
                item["evaluation_run_id"]
                for item in reevaluations
                if item["attempt_id"] == attempt["attempt_id"]
            )
            _add_evaluation_paths(allowed, bundle, run_ids)
            if relative_path in allowed:
                data, media_type = allowed[relative_path]
                return Response(content=data, media_type=media_type)
        raise HTTPException(status_code=404, detail="artifact is not in this run's allowlist")

    @app.post("/api/v1/experiments/{run_id}/evaluations", dependencies=auth)
    def reevaluate(run_id: str, body: ReevaluationRequest) -> dict:
        run = _run_or_404(run_id)
        if run["status"] not in ("completed", "completed_with_errors"):
            raise HTTPException(status_code=409, detail="re-evaluation requires a terminal run")
        registry = builtin_registry()
        selector = set(body.evaluators) if body.evaluators is not None else None
        if selector is not None:
            if not selector:
                raise HTTPException(status_code=422, detail="evaluators must not be empty")
            for key in selector:
                if key.count("@") != 1:
                    raise HTTPException(
                        status_code=422, detail=f"invalid evaluator selector: {key}"
                    )
                eid, version = key.split("@", 1)
                try:
                    registry.get(eid, version)
                except KeyError as exc:
                    raise HTTPException(
                        status_code=422, detail=f"unknown evaluator: {key}"
                    ) from exc
        trials = {item["trial_id"]: item for item in store.list_trials(run_id)}
        latest: dict[str, dict] = {}
        for attempt in store.list_attempts(run_id):
            if attempt["status"] == "recorded":
                latest[attempt["trial_id"]] = attempt
        if not latest:
            raise HTTPException(
                status_code=409, detail="run has no recorded attempt to re-evaluate"
            )
        results = []
        for trial_id, attempt in latest.items():
            case = load_executable_case(Path(trials[trial_id]["case_dir"]))
            bound = {
                f"{item.evaluator_id}@{item.evaluator_version}"
                for item in registry.requests_for_case(case)
            }
            if selector is not None and not selector <= bound:
                raise HTTPException(
                    status_code=422, detail="one or more evaluators are not bound to this case"
                )
            bundle = EvidenceBundle(Path(attempt["bundle_dir"]))
            outcome = reevaluate_record(
                bundle,
                case,
                registry,
                reason=body.reason,
                evaluator_selector=selector,
            )
            applied = [f"{item.evaluator_id}@{item.evaluator_version}" for item in outcome.results]
            record = store.record_api_reevaluation(
                run_id=run_id,
                attempt_id=attempt["attempt_id"],
                evaluation_run_id=outcome.run.evaluation_run_id,
                evaluators=applied,
                reason=body.reason,
            )
            results.append(
                {
                    "reevaluation_id": record["reevaluation_id"],
                    "trial_id": trial_id,
                    "attempt_id": attempt["attempt_id"],
                    "evaluation_run_id": outcome.run.evaluation_run_id,
                    "evaluators": applied,
                    "results": [
                        {
                            "result_id": item.result_id,
                            "evaluator_id": item.evaluator_id,
                            "result_kind": item.result_kind.value,
                            "execution_status": item.execution_status.value,
                            "verdict": item.verdict.value if item.verdict else None,
                        }
                        for item in outcome.results
                    ],
                }
            )
        return {"run_id": run_id, "reevaluations": results}

    return app
