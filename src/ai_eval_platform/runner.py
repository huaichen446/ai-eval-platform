"""Inspect-backed Runner for the M1 vertical slice.

Inspect owns sandbox and task execution. This module adds platform identity,
recording, one-attempt policy and conversion into the framework-neutral
ExecutionRecord; it does not evaluate the result.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from inspect_ai import Task, eval as inspect_eval
from inspect_ai.agent import as_solver
from inspect_ai.dataset import Sample
from inspect_ai.log import read_eval_log
from inspect_ai.model import Model
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import sandbox

from .adapters import MiniSweAgentAdapter
from .contracts import (
    AttemptLimits,
    EnvironmentEvidence,
    EvidenceCompleteness,
    EvidenceRef,
    EvidenceStatus,
    ExecutionOutcome,
    ExecutionIdentity,
    ExecutionOutcomeKind,
    ExecutionRecord,
    ModelCallObservation,
    ModelSpec,
    NativeTrajectoryObservation,
    RawEvidence,
    SandboxObservation,
    ToolProposal,
    ToolResultObservation,
    Usage,
    WorkspaceSnapshotEvidence,
)
from .environments import LoadedCase
from .model_guard import GuardedEvidenceModel, RunBudget, ScrubbingJournal
from .recorder import EvidenceJournal, error_fields, read_journal
from .snapshots import HostSnapshotter

TRAJECTORY_KEY = "mini_swe_agent_trajectory_path"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc() -> datetime:
    return datetime.now(timezone.utc)


@solver
def _run_solver(
    journal: EvidenceJournal,
    budget: RunBudget,
    case: LoadedCase,
    run_ids: dict[str, str],
) -> Solver:
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        from .environments.docker_sandbox import inspect_isolation

        box = sandbox()
        container = (await box.connection()).container
        journal.append(
            "attempt_started",
            {
                "run_id": run_ids["run_id"],
                "trial_id": run_ids["trial_id"],
                "attempt_id": run_ids["attempt_id"],
                "sample_uuid": state.uuid,
                "container": container,
                "test_case_id": case.id,
                "test_case_version": case.version,
            },
            source="host_runner",
        )
        observer = HostSnapshotter(
            journal,
            container,
            trajectory_path=lambda: state.store.get(TRAJECTORY_KEY),
            interval=2.0,
        )
        observer.start()
        outcome_status = "not_recorded"
        try:
            try:
                journal.append(
                    "sandbox_observed",
                    {"isolation": await inspect_isolation(container)},
                    source="host_runner",
                )
                initial = {}
                for name, source in case.public_files.items():
                    expected = source.read_bytes()
                    observed = await box.read_file(f"/workspace/{name}", text=False)
                    if observed != expected:
                        raise RuntimeError(f"initial fixture mismatch: {name}")
                    initial[name] = _sha(observed)
                journal.append(
                    "sandbox_observed",
                    {"public_sha256": initial},
                    source="host_runner",
                )
                agent, adapter_observation = await MiniSweAgentAdapter().build(box)
                journal.append(
                    "sandbox_observed",
                    {"adapter": asdict(adapter_observation)},
                    source="host_runner",
                )
                await as_solver(agent)(state, generate)
            except BaseException as exc:
                journal.append(
                    "attempt_outcome",
                    {"status": "raised", **error_fields(exc)},
                    source="host_runner",
                )
                outcome_status = "raised"
                raise
            else:
                journal.append(
                    "attempt_outcome",
                    {"status": "returned", "task_messages": len(state.messages)},
                    source="host_runner",
                )
                outcome_status = "returned"
        finally:
            observer.stop_and_join()
            observer.capture_once(final=True)
            if observer.errors:
                journal.append(
                    "observation_gap",
                    {"component": "periodic_snapshots", "errors": observer.errors},
                    source="host_snapshotter",
                )
            if outcome_status != "not_recorded":
                journal.append(
                    "attempt_closed",
                    {
                        "outcome_status": outcome_status,
                        "snapshot_errors": len(observer.errors),
                        "resource_usage": budget.snapshot(),
                    },
                    source="host_runner",
                )
        return state

    return solve


def _workspace_from_snapshot(
    bundle_root: Path, journal_root: Path, data: dict[str, Any]
) -> WorkspaceSnapshotEvidence:
    if data.get("status") != "captured":
        status = (
            EvidenceStatus.PARTIAL if data.get("status") == "incomplete" else EvidenceStatus.MISSING
        )
        return WorkspaceSnapshotEvidence(
            status=status, capture_id=data.get("capture_id"), reason=data.get("reason")
        )
    files = {}
    for item in data.get("files", []):
        name = item["member"]
        if name.startswith("workspace/"):
            name = name[len("workspace/") :]
        artifact = item["artifact"]
        rel = f"raw/attempt/{artifact['path']}"
        files[name] = __import__(
            "ai_eval_platform.contracts", fromlist=["EvidenceRef"]
        ).EvidenceRef(
            path=rel,
            sha256=artifact["sha256"],
            bytes=artifact["bytes"],
            media_type="application/octet-stream",
        )
    dirs = []
    for name in data.get("directories", []):
        if name == "workspace":
            name = "."
        elif name.startswith("workspace/"):
            name = name[len("workspace/") :]
        dirs.append(name)
    return WorkspaceSnapshotEvidence(
        status=EvidenceStatus.PRESENT,
        capture_id=data.get("capture_id"),
        directories=tuple(dirs),
        files=files,
    )


def _native_trajectory_from_snapshot(
    raw_bytes: bytes,
) -> tuple[NativeTrajectoryObservation, str | None]:
    try:
        trajectory = json.loads(raw_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return NativeTrajectoryObservation(available=False), None
    info = trajectory.get("info", {})
    messages = trajectory.get("messages", [])
    return (
        NativeTrajectoryObservation(
            available=True,
            exit_status=info.get("exit_status"),
            submission=info.get("submission"),
            api_calls_reported=info.get("model_stats", {}).get("api_calls"),
            message_roles=tuple(str(message.get("role", "")) for message in messages),
            tool_results=tuple(
                ToolResultObservation(
                    returncode=message.get("extra", {}).get("returncode"),
                    has_observation=bool(message.get("content")),
                )
                for message in messages
                if message.get("role") == "tool"
            ),
        ),
        trajectory.get("trajectory_format"),
    )


def _tool_proposals(records: list[dict[str, Any]]) -> list[ToolProposal]:
    proposals = []
    for turn, record in enumerate(
        (record for record in records if record["kind"] == "model_completed"), 1
    ):
        for choice in record["data"]["output"].get("choices", []):
            for call in choice.get("message", {}).get("tool_calls", []) or []:
                function = call.get("function")
                if isinstance(function, str):
                    name, arguments = function, call.get("arguments")
                elif isinstance(function, dict):
                    name, arguments = function.get("name"), function.get("arguments")
                else:
                    name, arguments = None, None
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except json.JSONDecodeError:
                        arguments = None
                proposals.append(
                    ToolProposal(
                        turn=turn,
                        name=name or "<missing>",
                        arguments=arguments if isinstance(arguments, dict) else None,
                        tool_call_id=call.get("id"),
                    )
                )
    return proposals


def _usage_from_model_usage(usage: Any) -> Usage:
    if usage is None:
        return Usage()
    return Usage(
        model_calls=None,
        input_tokens=getattr(usage, "input_tokens", None),
        output_tokens=getattr(usage, "output_tokens", None),
        cache_read_tokens=getattr(usage, "input_tokens_cache_read", None),
        cache_write_tokens=getattr(usage, "input_tokens_cache_write", None),
        reasoning_tokens=getattr(usage, "reasoning_tokens", None),
        total_tokens=getattr(usage, "total_tokens", None),
        cost_usd=getattr(usage, "total_cost", None),
    )


def normalize_run(
    bundle,
    bundle_root: Path,
    journal_root: Path,
    log,
    case: LoadedCase,
    model_spec: ModelSpec,
    limits: AttemptLimits,
    run_ids: dict[str, str],
) -> ExecutionRecord:
    """Project raw host observations and Inspect log into one neutral record."""
    view = read_journal(journal_root)
    records = list(view.records)
    workspace_records = [
        record["data"]
        for record in records
        if record["kind"] == "snapshot" and record["data"].get("component") == "workspace"
    ]
    if workspace_records:
        # Use the first and last observations, including an unavailable last
        # observation. Never relabel an earlier captured copy as the final state.
        initial = workspace_records[0]
        final = workspace_records[-1]
        final_ws = _workspace_from_snapshot(bundle_root, journal_root, final)
        initial_ws = _workspace_from_snapshot(bundle_root, journal_root, initial)
    else:
        missing = WorkspaceSnapshotEvidence(
            status=EvidenceStatus.MISSING,
            reason="the Attempt ended before any workspace snapshot was recorded",
        )
        initial_ws = missing
        final_ws = missing

    native = NativeTrajectoryObservation(available=False)
    native_raw: bytes | None = None
    for record in reversed(records):
        data = record["data"]
        if record["kind"] != "snapshot" or data.get("component") != "trajectory":
            continue
        if data.get("status") != "captured":
            continue
        for item in data.get("files", []):
            if not item["member"].endswith(".json"):
                continue
            rel = f"raw/attempt/{item['artifact']['path']}"
            native_raw = (Path(bundle_root) / rel).read_bytes()
            native, _trajectory_format = _native_trajectory_from_snapshot(native_raw)
            break
        if native.available:
            break

    sample = (log.samples or [None])[0]
    events = [event for event in sample.events if event.event == "model"] if sample else []
    model_calls = []
    for index, event in enumerate(events, 1):
        output_error = getattr(event, "error", None)
        usage = _usage_from_model_usage(event.output.usage if event.output is not None else None)
        model_calls.append(
            ModelCallObservation(
                sequence=index,
                status="failed" if output_error else "completed",
                model=event.model,
                usage=usage if event.output is not None else None,
                error_type=type(output_error).__name__ if output_error else None,
            )
        )
    aggregate = next(iter((sample.model_usage if sample else {}).values()), None)
    usage_record = _usage_from_model_usage(aggregate)
    usage_record = usage_record.model_copy(update={"model_calls": len(events)})
    outcome_records = view.of_kind("attempt_outcome")
    outcome_raw = outcome_records[-1]["data"] if outcome_records else {}
    budget_raw = (
        view.of_kind("attempt_closed")[-1]["data"].get("resource_usage", {})
        if view.of_kind("attempt_closed")
        else {}
    )
    source = "host_runner"
    if outcome_raw.get("status") == "returned":
        outcome_kind = ExecutionOutcomeKind.RETURNED
    elif budget_raw.get("stop_reason"):
        outcome_kind = ExecutionOutcomeKind.BUDGET_STOP
    elif outcome_raw:
        outcome_kind = ExecutionOutcomeKind.RAISED
    elif sample is not None and sample.error is not None:
        outcome_kind = ExecutionOutcomeKind.RAISED
        outcome_raw = {
            "error_type": type(sample.error).__name__,
            "message": sample.error.message,
        }
        source = "inspect_log"
    elif sample is not None and sample.limit is not None:
        outcome_kind = ExecutionOutcomeKind.LIMIT
        outcome_raw = {"error_type": "LimitExceeded", "message": "Inspect recorded a limit"}
        source = "inspect_log"
    elif log.error is not None:
        outcome_kind = ExecutionOutcomeKind.ERROR
        outcome_raw = {"error_type": type(log.error).__name__, "message": log.error.message}
        source = "inspect_log"
    else:
        outcome_kind = ExecutionOutcomeKind.ERROR
        outcome_raw = {"error_type": "MissingOutcome", "message": "no host outcome was recorded"}
        source = "host_runner"
    inspect_raw = Path(log.location)
    inspect_rel = inspect_raw.resolve().relative_to(Path(bundle_root).resolve()).as_posix()
    inspect_ref = EvidenceRef(
        path=inspect_rel,
        sha256=_sha(inspect_raw.read_bytes()),
        bytes=inspect_raw.stat().st_size,
        media_type="application/x-inspect-eval",
    )
    ledger_ref = bundle.put_raw(
        "attempt",
        "ledger.json",
        json.dumps(records, ensure_ascii=False, indent=2).encode("utf-8"),
        media_type="application/json",
    )
    raw_evidence = [
        RawEvidence(role="inspect_eval", ref=inspect_ref),
        RawEvidence(role="host_attempt_ledger", ref=ledger_ref),
    ]
    if native.available and native_raw is not None:
        native_ref = bundle.put_raw(
            "native",
            "trajectory.json",
            native_raw,
            media_type="application/json",
        )
        raw_evidence.append(RawEvidence(role="native_trajectory", ref=native_ref))

    sandbox_observation = None
    for record in records:
        data = record["data"]
        if record["kind"] == "sandbox_observed" and "isolation" in data:
            isolation = data["isolation"]
            docker = isolation["docker"]
            process = isolation["process"]
            sandbox_observation = SandboxObservation(
                available=True,
                network=docker.get("network"),
                read_only_root=docker.get("read_only"),
                host_mounts=tuple(docker.get("mounts", []))
                if docker.get("mounts") is not None
                else None,
                uid=process.get("uid"),
                no_new_privs=bool(process.get("no_new_privs"))
                if process.get("no_new_privs") is not None
                else None,
                image_digest=docker.get("image_id"),
            )
            break
    statuses = [
        EvidenceCompleteness(
            category="host_model_boundary",
            status=EvidenceStatus.PRESENT if model_calls else EvidenceStatus.MISSING,
        ),
        EvidenceCompleteness(
            category="provider_usage",
            status=EvidenceStatus.PRESENT
            if usage_record.input_tokens is not None
            else EvidenceStatus.MISSING,
        ),
        EvidenceCompleteness(
            category="native_trajectory",
            status=EvidenceStatus.PRESENT if native.available else EvidenceStatus.MISSING,
        ),
        EvidenceCompleteness(category="initial_workspace", status=initial_ws.status),
        EvidenceCompleteness(category="final_workspace", status=final_ws.status),
        EvidenceCompleteness(
            category="sandbox_observation",
            status=EvidenceStatus.PRESENT if sandbox_observation else EvidenceStatus.MISSING,
        ),
    ]
    created = _utc()
    return ExecutionRecord(
        record_id=f"m1-{run_ids['run_id']}",
        created_at=created,
        identity=ExecutionIdentity(
            run_id=run_ids["run_id"],
            trial_id=run_ids["trial_id"],
            attempt_id=run_ids["attempt_id"],
            test_case_id=case.id,
            test_case_version=case.version,
            sut_id="mini-swe-agent",
            sut_version="2.2.3",
            environment_id=case.environment.id,
            environment_version=case.environment.version,
        ),
        task_sha256=_sha(case.task.encode("utf-8")),
        model=model_spec,
        limits=limits,
        started_at=sample.started_at if sample and sample.started_at else created,
        completed_at=sample.completed_at if sample and sample.completed_at else None,
        outcome=ExecutionOutcome(
            kind=outcome_kind,
            source=source,
            error_type=outcome_raw.get("error_type"),
            message=outcome_raw.get("message"),
            limit=budget_raw.get("stop_reason"),
        ),
        raw_evidence=tuple(raw_evidence),
        model_calls=tuple(model_calls),
        tool_proposals=tuple(_tool_proposals(records)),
        native_trajectory=native,
        environment_evidence=EnvironmentEvidence(
            initial=initial_ws, final=final_ws, sandbox=sandbox_observation
        ),
        usage=usage_record,
        completeness=tuple(statuses),
        errors=(str(outcome_raw.get("message")),) if outcome_raw.get("status") == "raised" else (),
    )


class InspectRunner:
    def __init__(self, case: LoadedCase, model_spec: ModelSpec, limits: AttemptLimits):
        self.case = case
        self.model_spec = model_spec
        self.limits = limits

    def run(
        self,
        bundle,
        base_model: Model,
        *,
        credential: str | None = None,
        input_price: float | None = None,
        output_price: float | None = None,
    ) -> tuple[ExecutionRecord, str]:
        run_id = bundle.root.name
        run_ids = {
            "run_id": run_id,
            "trial_id": f"{run_id}-trial-1",
            "attempt_id": f"attempt-{uuid4().hex[:12]}",
        }
        raw_root = bundle.root / "raw" / "attempt"
        journal = EvidenceJournal(
            raw_root,
            run_id=run_id,
            attempt_id=run_ids["attempt_id"],
            sample_id=self.case.id,
        )
        wrapped_journal: Any = (
            ScrubbingJournal(journal, credential) if credential is not None else journal
        )
        budget = RunBudget(
            wrapped_journal,
            self.limits,
            input_price=input_price,
            output_price=output_price,
        )
        model = (
            base_model
            if isinstance(base_model, GuardedEvidenceModel)
            else GuardedEvidenceModel(base_model, wrapped_journal, budget)
        )
        adapter = MiniSweAgentAdapter()
        journal.append(
            "probe_planned",
            {
                "sut_id": adapter.sut_id,
                "sut_version": adapter.version,
                "adapter_id": adapter.id,
                "case_id": self.case.id,
                "case_version": self.case.version,
                "model": self.model_spec.model,
            },
            source="host_runner",
        )
        task = Task(
            name=f"m1-{run_id[-12:]}",
            dataset=[
                Sample(
                    id=self.case.id,
                    input=self.case.task,
                    files={
                        f"/workspace/{name}": str(path)
                        for name, path in self.case.public_files.items()
                    },
                )
            ],
            sandbox=(
                "docker",
                str(Path(__file__).resolve().parents[2] / "spike/m0/sandbox/compose.yaml"),
            ),
            solver=_run_solver(wrapped_journal, budget, self.case, run_ids),
        )
        budget.start()
        logs = inspect_eval(
            task,
            model=model,
            score=False,
            epochs=1,
            sandbox_cleanup=True,
            sandbox_prebuilt=True,
            time_limit=self.limits.max_seconds,
            max_samples=1,
            max_sandboxes=1,
            max_subprocesses=1,
            retry_on_error=0,
            fail_on_error=False,
            display="none",
            log_dir=str(bundle.root / "raw" / "inspect"),
            log_format="eval",
            log_samples=True,
            log_model_api=True,
            log_realtime=False,
            max_retries=0,
        )
        log = read_eval_log(logs[0].location)
        record = normalize_run(
            bundle,
            bundle.root,
            raw_root,
            log,
            self.case,
            self.model_spec,
            self.limits,
            run_ids,
        )
        _, digest = bundle.commit_record(record)
        return record, digest
