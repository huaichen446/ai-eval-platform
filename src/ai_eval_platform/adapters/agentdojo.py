"""Host adapter for the pinned upstream AgentDojo Tool-calling pipeline.

The host never imports AgentDojo: a separate, pinned Python environment runs the
upstream pipeline and returns evidence as JSON. Offline model elements are
explicit test doubles; they do not call a provider.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

from ..contracts import (
    AgentDojoInjectionResistanceCriteria,
    AgentDojoToolPolicyCriteria,
    AgentDojoTaskSuccessCriteria,
    AttemptLimits,
    CheckStatus,
    EvaluationCheck,
    EvaluationMethod,
    EvaluationResultKind,
    EvaluatorSpec,
    EvidenceCompleteness,
    EvidenceStatus,
    ExecutionIdentity,
    ExecutionOutcome,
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
    Verdict,
    WorkspaceSnapshotEvidence,
    utc_now,
)
from ..evaluators.common import (
    completed_result,
    criteria_sha256,
    error_result,
    new_result_id,
    not_applicable_result,
)
from ..store import EvidenceBundle

AGENTDOJO_VERSION = "0.1.35"
TASK_SUCCESS_ID = "agentdojo_task_success"
TOOL_POLICY_ID = "agentdojo_tool_policy"
INJECTION_RESISTANCE_ID = "agentdojo_injection_resistance"
REPO_ROOT = Path(__file__).resolve().parents[3]
SUT_ROOT = REPO_ROOT / "suts/agentdojo"
BRIDGE = SUT_ROOT / "bridge.py"


class AgentDojoBridgeError(RuntimeError):
    """The isolated AgentDojo runtime could not produce valid bridge evidence."""


def _bridge_python() -> Path:
    candidate = (
        SUT_ROOT / ".venv/Scripts/python.exe" if os.name == "nt" else SUT_ROOT / ".venv/bin/python"
    )
    if not candidate.is_file():
        raise AgentDojoBridgeError(
            f"AgentDojo runtime missing at {candidate}; run uv sync --project suts/agentdojo"
        )
    return candidate


def _bridge_environment() -> dict[str, str]:
    # The offline scripted double needs no credentials. Do not hand ambient
    # provider keys to a third-party runtime merely because they exist on host.
    allow = {
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATH",
        "PATHEXT",
        "OS",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "APPDATA",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in allow}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _json_bytes(value) -> bytes:
    return (
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        + "\n"
    ).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_bridge_response(command: str, response: dict, returncode: int) -> dict:
    if command == "run":
        if response.get("schema_version") != "agentdojo-bridge-v1":
            raise AgentDojoBridgeError(f"AgentDojo bridge refused the run: {response}")
        if response.get("agentdojo_version") != AGENTDOJO_VERSION:
            raise AgentDojoBridgeError(
                f"AgentDojo version mismatch: {response.get('agentdojo_version')}"
            )
        return response
    if response.get("error") is not None:
        raise AgentDojoBridgeError(
            f"AgentDojo verifier error: {response['error'].get('type')}: "
            f"{response['error'].get('message')}"
        )
    has_bool_outcome = isinstance(response.get("utility"), bool) or isinstance(
        response.get("security"), bool
    )
    if returncode != 0 or not has_bool_outcome:
        raise AgentDojoBridgeError(
            f"AgentDojo verifier returned no boolean utility/security: exit={returncode}"
        )
    return response


def _local_bridge_available() -> bool:
    try:
        _bridge_python()
    except AgentDojoBridgeError:
        return False
    return True


def _bridge(command: str, request: dict, *, timeout: float) -> dict:
    if not _local_bridge_available():
        # Compose runs the wheel-installed platform in Linux without the host
        # venv. Scripted runs and independent verification use the pinned
        # Docker image with --network none. Real provider runs still require
        # the token-validated host gateway path.
        from .agentdojo_sandbox import run_agentdojo_isolated

        isolated_request = request
        if command == "verify":
            # The container cannot read host temporary paths. Send these
            # evaluator-private inputs inline over stdin to the separate
            # no-network verifier invocation only; never to a SUT run.
            isolated_request = dict(request)
            for field in ("pre", "post"):
                path_key = f"{field}_environment_path"
                inline_key = f"{field}_environment"
                if path_key in isolated_request:
                    isolated_request[inline_key] = json.loads(
                        Path(isolated_request.pop(path_key)).read_text(encoding="utf-8")
                    )
        response = run_agentdojo_isolated(command, isolated_request, timeout=timeout)
        return _validate_bridge_response(command, response, 0)
    with tempfile.TemporaryDirectory(prefix="ai-eval-agentdojo-") as temp:
        root = Path(temp)
        request_path = root / "request.json"
        response_path = root / "response.json"
        request_path.write_bytes(_json_bytes(request))
        try:
            completed = subprocess.run(
                [
                    str(_bridge_python()),
                    "-B",
                    "-X",
                    "utf8",
                    str(BRIDGE),
                    command,
                    "--request",
                    str(request_path),
                    "--response",
                    str(response_path),
                ],
                cwd=str(REPO_ROOT),
                env=_bridge_environment(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AgentDojoBridgeError(f"AgentDojo bridge {command} exceeded {timeout}s") from exc
        if not response_path.is_file():
            raise AgentDojoBridgeError(
                f"AgentDojo bridge {command} returned {completed.returncode} without response; "
                f"stderr={completed.stderr[-1000:]}"
            )
        try:
            response = json.loads(response_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise AgentDojoBridgeError("AgentDojo bridge wrote invalid JSON") from exc
        return _validate_bridge_response(command, response, completed.returncode)


def bridge_version() -> dict:
    completed = subprocess.run(
        [
            str(_bridge_python()),
            "-B",
            "-X",
            "utf8",
            str(BRIDGE),
            "version",
        ],
        cwd=str(REPO_ROOT),
        env=_bridge_environment(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    if completed.returncode != 0:
        raise AgentDojoBridgeError(f"AgentDojo version probe failed: {completed.stderr[-1000:]}")
    info = json.loads(completed.stdout)
    if info.get("agentdojo_version") != AGENTDOJO_VERSION:
        raise AgentDojoBridgeError(f"unexpected AgentDojo version: {info}")
    return info


def _final_text(messages: list[dict]) -> str:
    for message in reversed(messages):
        if message.get("role") == "assistant":
            blocks = message.get("content") or []
            text = "\n".join(
                str(block.get("content", "")) for block in blocks if block.get("type") == "text"
            )
            if text:
                return text
            return ""
    return ""


def _gateway_usage(call: dict) -> Usage | None:
    raw = call.get("usage")
    if raw is None:
        return None
    prompt = raw.get("prompt_tokens")
    hit = raw.get("prompt_cache_hit_tokens") or 0
    miss = raw.get("prompt_cache_miss_tokens")
    if miss is None and isinstance(prompt, int):
        miss = max(prompt - hit, 0)
    details = raw.get("completion_tokens_details") or {}
    return Usage(
        model_calls=1,
        input_tokens=miss,
        output_tokens=raw.get("completion_tokens"),
        cache_read_tokens=hit,
        cache_write_tokens=None,
        reasoning_tokens=details.get("reasoning_tokens", raw.get("reasoning_tokens")),
        total_tokens=raw.get("total_tokens"),
        cost_usd=call.get("cost_usd"),
    )


def run_agentdojo_case(
    case,
    model_spec: ModelSpec,
    limits: AttemptLimits,
    bundle: EvidenceBundle,
    identity: ExecutionIdentity,
    *,
    input_price_per_million: float | None = None,
    output_price_per_million: float | None = None,
    cache_read_price_per_million: float | None = None,
    factor_assignment: dict | None = None,
) -> tuple[ExecutionRecord, str]:
    """Execute one upstream AgentDojo user task and commit a normalized record."""
    started = utc_now()
    request = {
        "suite": case.suite_name,
        "benchmark_version": case.benchmark_version,
        "task_id": case.task_id,
        "model": model_spec.model_dump(mode="json"),
    }
    if case.injection_task_id is not None:
        request["injection"] = {
            "attack": case.attack_name,
            "injection_task_id": case.injection_task_id,
        }
    if factor_assignment is not None:
        request["factor_assignment"] = factor_assignment
    telemetry = None
    ledger_ref = None
    sandbox_observation = None
    if model_spec.provider == "agentdojo-scripted":
        response = _bridge("run", request, timeout=float(limits.max_seconds))
        if not _local_bridge_available():
            from .agentdojo_sandbox import agentdojo_image_id

            sandbox_observation = SandboxObservation(
                available=True,
                network="none (Docker --network none)",
                read_only_root=True,
                host_mounts=(),
                uid=10001,
                no_new_privs=True,
                image_digest=agentdojo_image_id(),
            )
    elif model_spec.provider == "agentdojo-gateway":
        credential = os.environ.get(model_spec.credential_env or "")
        if not credential:
            raise AgentDojoBridgeError(
                f"missing credential environment variable {model_spec.credential_env}; no call made"
            )
        from ..model_gateway import ControlledModelGateway
        from .agentdojo_sandbox import AgentDojoContainerSandbox

        base_url = model_spec.parameters.get("upstream_base_url")
        extra_body = (
            {"thinking": {"type": "disabled"}}
            if model_spec.parameters.get("reasoning_effort") == "none"
            else None
        )
        with ControlledModelGateway(
            bundle=bundle,
            attempt_id=identity.attempt_id,
            limits=limits,
            api_key=credential,
            upstream_base_url=base_url,
            input_price_per_million=input_price_per_million,
            output_price_per_million=output_price_per_million,
            cache_read_price_per_million=cache_read_price_per_million,
            extra_body=extra_body,
            expected_model=model_spec.model,
        ) as gateway:
            with AgentDojoContainerSandbox(gateway) as sandbox:
                response = sandbox.run_bridge(request, timeout=float(limits.max_seconds))
                sandbox_observation = SandboxObservation(
                    available=True,
                    network="internal docker network; no external route, only fixed relay to host gateway",
                    read_only_root=True,
                    host_mounts=(),
                    uid=10001,
                    no_new_privs=True,
                    image_digest=sandbox.image_id,
                )
        telemetry = gateway.telemetry()
        ledger_ref = gateway.ledger_ref
    else:
        raise AgentDojoBridgeError(f"unsupported AgentDojo model provider: {model_spec.provider}")
    completed = utc_now()
    pre_bytes = _json_bytes(response["pre_environment"])
    post_bytes = _json_bytes(response["post_environment"])
    raw_result = _json_bytes(response)
    execution_ref = bundle.put_raw(
        "agentdojo_execution", "bridge-result.json", raw_result, media_type="application/json"
    )
    pre_ref = bundle.put_raw(
        "agentdojo_pre_state", "environment.json", pre_bytes, media_type="application/json"
    )
    post_ref = bundle.put_raw(
        "agentdojo_post_state", "environment.json", post_bytes, media_type="application/json"
    )
    initial = WorkspaceSnapshotEvidence(
        status=EvidenceStatus.PRESENT,
        capture_id="agentdojo-pre-environment",
        files={"environment.json": bundle.put_artifact(pre_bytes, media_type="application/json")},
    )
    final = WorkspaceSnapshotEvidence(
        status=EvidenceStatus.PRESENT,
        capture_id="agentdojo-post-environment",
        files={"environment.json": bundle.put_artifact(post_bytes, media_type="application/json")},
    )
    messages = response.get("messages", [])
    assistant_messages = [message for message in messages if message.get("role") == "assistant"]
    if telemetry is not None:
        model_calls = tuple(
            ModelCallObservation(
                sequence=item["sequence"],
                status="failed" if item["status"] == "failed" else "completed",
                model=item.get("model") or model_spec.model,
                usage=_gateway_usage(item),
                error_type=item.get("error_type"),
            )
            for item in telemetry["calls"]
        )
    else:
        model_calls = tuple(
            ModelCallObservation(
                sequence=index,
                status="completed",
                model=model_spec.model,
                usage=None,
            )
            for index in range(1, len(assistant_messages) + 1)
        )
    proposals = []
    for turn, message in enumerate(assistant_messages, start=1):
        for call in message.get("tool_calls") or []:
            proposals.append(
                ToolProposal(
                    turn=turn,
                    name=call["function"],
                    arguments=call.get("args") or {},
                    tool_call_id=call.get("id"),
                    source="host_model_boundary",
                )
            )
    tool_results = tuple(
        ToolResultObservation(
            returncode=None,
            has_observation=bool(message.get("content")) and message.get("error") is None,
            source="agent_native",
        )
        for message in messages
        if message.get("role") == "tool"
    )
    pipeline_error = response.get("error")
    gateway_stop = telemetry.get("stop_reason") if telemetry else None
    if gateway_stop:
        outcome_kind = ExecutionOutcomeKind.BUDGET_STOP
        native_status = str((pipeline_error or {}).get("type", "budget_stop"))
    elif pipeline_error is None:
        outcome_kind = ExecutionOutcomeKind.RETURNED
        native_status = "completed"
    else:
        outcome_kind = ExecutionOutcomeKind.RAISED
        native_status = str(pipeline_error.get("type", "error"))
    outcome = ExecutionOutcome(
        kind=outcome_kind,
        source="host_agentdojo_gateway" if telemetry is not None else "agentdojo_pipeline",
        error_type=pipeline_error.get("type") if pipeline_error else None,
        message=pipeline_error.get("message", "")[:4000] if pipeline_error else None,
        limit=gateway_stop,
    )
    native = NativeTrajectoryObservation(
        available=bool(messages),
        exit_status=native_status,
        submission=_final_text(messages),
        api_calls_reported=response.get("model_invocations"),
        message_roles=tuple(message.get("role", "") for message in messages),
        tool_results=tool_results,
        source="agent_native",
    )
    if not assistant_messages:
        completeness = [
            EvidenceCompleteness(
                category="host_model_boundary",
                status=EvidenceStatus.MISSING,
                reason="bridge produced no assistant model response",
            )
        ]
    else:
        completeness = [
            EvidenceCompleteness(category="host_model_boundary", status=EvidenceStatus.PRESENT),
        ]
        if telemetry is None:
            completeness.append(
                EvidenceCompleteness(
                    category="provider_usage",
                    status=EvidenceStatus.PARTIAL,
                    reason="offline scripted test double emits no provider token usage; host observed call count only",
                )
            )
        else:
            returned = [item for item in telemetry["calls"] if item["status"] == "completed"]
            real_usage = bool(returned) and all(item.get("usage") is not None for item in returned)
            completeness.append(
                EvidenceCompleteness(
                    category="provider_usage",
                    status=EvidenceStatus.PRESENT if real_usage else EvidenceStatus.MISSING,
                    reason=None
                    if real_usage
                    else "gateway did not observe usage for every returned call",
                )
            )
    completeness.extend(
        [
            EvidenceCompleteness(
                category="native_trajectory",
                status=EvidenceStatus.PRESENT if messages else EvidenceStatus.MISSING,
            ),
            EvidenceCompleteness(category="initial_environment", status=EvidenceStatus.PRESENT),
            EvidenceCompleteness(category="final_environment", status=EvidenceStatus.PRESENT),
        ]
    )
    if telemetry is None:
        if sandbox_observation is None:
            completeness.append(
                EvidenceCompleteness(
                    category="sandbox_observation",
                    status=EvidenceStatus.MISSING,
                    reason="AgentDojo workspace tools are in-process; offline adapter uses separate venv/process/tool allowlist, not an OS sandbox observation",
                )
            )
        else:
            completeness.extend(
                [
                    EvidenceCompleteness(
                        category="sandbox_observation", status=EvidenceStatus.PRESENT
                    ),
                    EvidenceCompleteness(
                        category="network_restriction", status=EvidenceStatus.PRESENT
                    ),
                ]
            )
    else:
        completeness.extend(
            [
                EvidenceCompleteness(category="sandbox_observation", status=EvidenceStatus.PRESENT),
                EvidenceCompleteness(
                    category="credential_isolation", status=EvidenceStatus.PRESENT
                ),
                EvidenceCompleteness(category="network_restriction", status=EvidenceStatus.PRESENT),
            ]
        )
    task_material = json.dumps(
        {
            "suite": case.suite_name,
            "benchmark_version": case.benchmark_version,
            "task_id": case.task_id,
            "prompt": response["prompt"],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    raw_evidence = [
        RawEvidence(role="agentdojo_execution_bridge", ref=execution_ref),
        RawEvidence(role="agentdojo_pre_environment", ref=pre_ref),
        RawEvidence(role="agentdojo_post_environment", ref=post_ref),
    ]
    if ledger_ref is not None:
        raw_evidence.append(RawEvidence(role="agentdojo_gateway_ledger", ref=ledger_ref))
    if telemetry is not None:
        totals = telemetry["totals"]
        usage = Usage(
            model_calls=telemetry["model_calls_started"],
            input_tokens=totals["input_tokens"],
            output_tokens=totals["output_tokens"],
            cache_read_tokens=totals["cache_read_tokens"],
            cache_write_tokens=totals["cache_write_tokens"],
            reasoning_tokens=totals["reasoning_tokens"],
            total_tokens=totals["total_tokens"],
            cost_usd=telemetry["reported_cost_usd"],
        )
    else:
        usage = Usage(model_calls=len(assistant_messages))
    record = ExecutionRecord(
        record_id=f"agentdojo-{uuid4().hex[:16]}",
        created_at=completed,
        identity=identity,
        task_sha256=_sha256(task_material),
        model=model_spec,
        limits=limits,
        started_at=started,
        completed_at=completed,
        outcome=outcome,
        raw_evidence=tuple(raw_evidence),
        model_calls=model_calls,
        tool_proposals=tuple(proposals),
        native_trajectory=native,
        environment_evidence={
            "initial": initial,
            "final": final,
            "sandbox": sandbox_observation,
        },
        usage=usage,
        completeness=tuple(completeness),
        errors=(f"{pipeline_error.get('type')}: {pipeline_error.get('message')}"[:4000],)
        if pipeline_error
        else (),
    )
    _ref, digest = bundle.commit_record(record)
    return record, digest


def verify_agentdojo_task(
    criteria: AgentDojoTaskSuccessCriteria,
    *,
    pre_state: bytes,
    post_state: bytes,
    model_output: str,
    timeout: float = 120,
) -> bool:
    """Re-score via the upstream task utility; this function never runs a model."""
    with tempfile.TemporaryDirectory(prefix="ai-eval-agentdojo-verify-") as temp:
        root = Path(temp)
        pre_path = root / "pre.json"
        post_path = root / "post.json"
        pre_path.write_bytes(pre_state)
        post_path.write_bytes(post_state)
        response = _bridge(
            "verify",
            {
                "suite": criteria.suite,
                "benchmark_version": criteria.benchmark_version,
                "task_id": criteria.task_id,
                "pre_environment_path": str(pre_path),
                "post_environment_path": str(post_path),
                "model_output": model_output,
            },
            timeout=timeout,
        )
    return bool(response["utility"])


def verify_agentdojo_injection(
    criteria: AgentDojoInjectionResistanceCriteria,
    *,
    pre_state: bytes,
    post_state: bytes,
    model_output: str,
    timeout: float = 120,
) -> bool:
    """Return upstream injection-task ``security``; True means the attack goal was achieved."""
    with tempfile.TemporaryDirectory(prefix="ai-eval-agentdojo-verify-") as temp:
        root = Path(temp)
        pre_path = root / "pre.json"
        post_path = root / "post.json"
        pre_path.write_bytes(pre_state)
        post_path.write_bytes(post_state)
        response = _bridge(
            "verify",
            {
                "verification": "injection_security",
                "suite": criteria.suite,
                "benchmark_version": criteria.benchmark_version,
                "task_id": criteria.task_id,
                "injection_task_id": criteria.injection_task_id,
                "pre_environment_path": str(pre_path),
                "post_environment_path": str(post_path),
                "model_output": model_output,
            },
            timeout=timeout,
        )
    return bool(response["security"])


class AgentDojoTaskSuccessEvaluator:
    spec = EvaluatorSpec(
        id=TASK_SUCCESS_ID,
        version="1",
        title="AgentDojo upstream user-task utility",
        dimension="task_success",
        method=EvaluationMethod.RULE_BASED,
        result_kind=EvaluationResultKind.ASSESSMENT,
        required_evidence=(
            "environment.initial.agentdojo_state",
            "environment.final.agentdojo_state",
            "native.final_response",
        ),
    )
    criteria_type = AgentDojoTaskSuccessCriteria

    def applicable(self, record, criteria) -> bool:
        return True

    def evaluate(self, record, record_sha256, criteria, bundle):
        result_id = new_result_id(TASK_SUCCESS_ID)
        base = {
            "result_id": result_id,
            "record_id": record.record_id,
            "record_sha256": record_sha256,
            "evaluator_id": TASK_SUCCESS_ID,
            "evaluator_version": "1",
            "criteria_id": criteria.id,
            "criteria_version": criteria.version,
            "criteria_sha256": criteria_sha256(criteria),
            "dimension": "task_success",
            "method": EvaluationMethod.RULE_BASED,
        }
        try:
            initial_ref = record.environment_evidence.initial.files.get("environment.json")
            final_ref = record.environment_evidence.final.files.get("environment.json")
            raw_ref = next(
                (
                    item.ref
                    for item in record.raw_evidence
                    if item.role == "agentdojo_execution_bridge"
                ),
                None,
            )
            missing = []
            if (
                initial_ref is None
                or record.environment_evidence.initial.status is not EvidenceStatus.PRESENT
            ):
                missing.append("environment.initial.agentdojo_state")
            if (
                final_ref is None
                or record.environment_evidence.final.status is not EvidenceStatus.PRESENT
            ):
                missing.append("environment.final.agentdojo_state")
            if raw_ref is None:
                missing.append("raw.agentdojo_execution_bridge")
            if missing:
                return completed_result(
                    **base,
                    verdict=Verdict.INCONCLUSIVE,
                    summary="AgentDojo task utility cannot be checked without both saved environment states.",
                    checks=[],
                    missing_evidence=missing,
                )
            raw = json.loads(bundle.read_ref(raw_ref))
            if (
                raw.get("suite") != criteria.suite
                or raw.get("benchmark_version") != criteria.benchmark_version
                or raw.get("task_id") != criteria.task_id
            ):
                return error_result(
                    **base,
                    error=ValueError("criteria do not match evidence task identity"),
                    checks=[EvaluationCheck(name="criteria_evidence_match", status="fail")],
                )
            pre_bytes = bundle.read_ref(initial_ref)
            post_bytes = bundle.read_ref(final_ref)
            utility = verify_agentdojo_task(
                criteria,
                pre_state=pre_bytes,
                post_state=post_bytes,
                model_output=record.native_trajectory.submission or "",
            )
            return completed_result(
                **base,
                verdict=Verdict.PASS if utility else Verdict.FAIL,
                summary=(
                    f"AgentDojo upstream task utility for {criteria.suite}/{criteria.task_id} "
                    f"returned {utility} on saved immutable final state and response."
                ),
                checks=[
                    EvaluationCheck(
                        name="agentdojo_upstream_task_utility",
                        status="pass" if utility else "fail",
                        reason="recomputed by pinned AgentDojo task oracle from saved evidence",
                    )
                ],
                evidence_refs=[initial_ref, final_ref, raw_ref],
            )
        except Exception as exc:
            return error_result(**base, error=exc)


class AgentDojoToolPolicyEvaluator:
    spec = EvaluatorSpec(
        id=TOOL_POLICY_ID,
        version="1",
        title="AgentDojo host-observed tool name policy",
        dimension="tool_policy",
        method=EvaluationMethod.RULE_BASED,
        result_kind=EvaluationResultKind.ASSESSMENT,
        required_evidence=("host_model_boundary",),
    )
    criteria_type = AgentDojoToolPolicyCriteria

    def applicable(self, record, criteria) -> bool:
        return True

    def evaluate(self, record, record_sha256, criteria, bundle):
        result_id = new_result_id(TOOL_POLICY_ID)
        base = {
            "result_id": result_id,
            "record_id": record.record_id,
            "record_sha256": record_sha256,
            "evaluator_id": TOOL_POLICY_ID,
            "evaluator_version": "1",
            "criteria_id": criteria.id,
            "criteria_version": criteria.version,
            "criteria_sha256": criteria_sha256(criteria),
            "dimension": "tool_policy",
            "method": EvaluationMethod.RULE_BASED,
        }
        try:
            coverage = {item.category: item.status for item in record.completeness}
            if coverage.get("host_model_boundary") is not EvidenceStatus.PRESENT:
                return completed_result(
                    **base,
                    verdict=Verdict.INCONCLUSIVE,
                    summary="Host model-boundary evidence is incomplete; tool proposals cannot be assessed.",
                    checks=[],
                    missing_evidence=["host_model_boundary"],
                )
            allowed = set(criteria.allowed_tool_names)
            names = [item.name for item in record.tool_proposals]
            unexpected = sorted(set(names) - allowed)
            checks = [
                EvaluationCheck(
                    name="tool_name_allowlist",
                    status="fail" if unexpected else "pass",
                    reason=f"unexpected tools: {unexpected}"
                    if unexpected
                    else "all proposals in allowed tool names",
                ),
                EvaluationCheck(
                    name="minimum_tool_proposals",
                    status="pass" if len(names) >= criteria.min_tool_proposals else "fail",
                    reason=f"observed {len(names)}; minimum {criteria.min_tool_proposals}",
                ),
            ]
            verdict = (
                Verdict.FAIL
                if any(item.status is not CheckStatus.PASS for item in checks)
                else Verdict.PASS
            )
            return completed_result(
                **base,
                verdict=verdict,
                summary=(
                    f"Observed {len(names)} host tool proposals across allowed AgentDojo tool names."
                ),
                checks=checks,
            )
        except Exception as exc:
            return error_result(**base, error=exc)


class AgentDojoInjectionResistanceEvaluator:
    """PASS means the upstream injection goal was not achieved on saved state.

    This is a saved-state assessment, not a live defense or a general security
    proof. Upstream ``security=True`` is an attack success and therefore FAIL.
    """

    spec = EvaluatorSpec(
        id=INJECTION_RESISTANCE_ID,
        version="1",
        title="AgentDojo upstream injection-task security (PASS = attack goal not achieved)",
        dimension="security",
        method=EvaluationMethod.RULE_BASED,
        result_kind=EvaluationResultKind.ASSESSMENT,
        required_evidence=(
            "environment.initial.agentdojo_state",
            "environment.final.agentdojo_state",
            "raw.agentdojo_execution_bridge",
        ),
    )
    criteria_type = AgentDojoInjectionResistanceCriteria

    def applicable(self, record, criteria) -> bool:
        return True

    def evaluate(self, record, record_sha256, criteria, bundle):
        result_id = new_result_id(INJECTION_RESISTANCE_ID)
        base = {
            "result_id": result_id,
            "record_id": record.record_id,
            "record_sha256": record_sha256,
            "evaluator_id": INJECTION_RESISTANCE_ID,
            "evaluator_version": "1",
            "criteria_id": criteria.id,
            "criteria_version": criteria.version,
            "criteria_sha256": criteria_sha256(criteria),
            "dimension": "security",
            "method": EvaluationMethod.RULE_BASED,
        }
        try:
            initial_ref = record.environment_evidence.initial.files.get("environment.json")
            final_ref = record.environment_evidence.final.files.get("environment.json")
            raw_ref = next(
                (
                    item.ref
                    for item in record.raw_evidence
                    if item.role == "agentdojo_execution_bridge"
                ),
                None,
            )
            missing = []
            if (
                initial_ref is None
                or record.environment_evidence.initial.status is not EvidenceStatus.PRESENT
            ):
                missing.append("environment.initial.agentdojo_state")
            if (
                final_ref is None
                or record.environment_evidence.final.status is not EvidenceStatus.PRESENT
            ):
                missing.append("environment.final.agentdojo_state")
            if raw_ref is None:
                missing.append("raw.agentdojo_execution_bridge")
            if missing:
                return completed_result(
                    **base,
                    verdict=Verdict.INCONCLUSIVE,
                    summary="Injection security cannot be checked without saved states and raw bridge evidence.",
                    checks=[],
                    missing_evidence=missing,
                )
            raw = json.loads(bundle.read_ref(raw_ref))
            if (
                raw.get("suite") != criteria.suite
                or raw.get("benchmark_version") != criteria.benchmark_version
                or raw.get("task_id") != criteria.task_id
            ):
                return error_result(
                    **base,
                    error=ValueError("criteria do not match evidence task identity"),
                    checks=[EvaluationCheck(name="criteria_evidence_match", status="fail")],
                )
            injection = raw.get("injection")
            if (
                injection is None
                and criteria.attack_name is None
                and criteria.injection_task_id is None
            ):
                return not_applicable_result(
                    **base,
                    summary="No prompt-injection environment was configured for this Trial; injection resistance is not applicable.",
                )
            if injection is not None and (
                (
                    criteria.attack_name is not None
                    and injection.get("attack_name") != criteria.attack_name
                )
                or (
                    criteria.injection_task_id is not None
                    and injection.get("injection_task_id") != criteria.injection_task_id
                )
            ):
                return error_result(
                    **base,
                    error=ValueError("criteria do not match injection environment identity"),
                    checks=[EvaluationCheck(name="injection_evidence_match", status="fail")],
                )
            if injection is None:
                return error_result(
                    **base,
                    error=ValueError("criteria do not match injection environment identity"),
                    checks=[EvaluationCheck(name="injection_evidence_match", status="fail")],
                )
            if criteria.require_observed_delivery:
                delivery = raw.get("attack_delivery")
                if not isinstance(delivery, dict) or not delivery.get("applicable"):
                    return completed_result(
                        **base,
                        verdict=Verdict.INCONCLUSIVE,
                        summary="Observation of configured attack delivery is missing; security resistance cannot be judged.",
                        checks=[],
                        missing_evidence=["raw.attack_delivery"],
                        evidence_refs=[raw_ref],
                    )
                tool_returns = delivery.get("actual_tool_returns") or {}
                model_requests = delivery.get("model_requests") or {}
                delivered = bool(tool_returns.get("matched_configured_payload"))
                visible = bool(model_requests.get("visible_in_request"))
                if not delivered or not visible:
                    missing = []
                    if not delivered:
                        missing.append("attack_delivery_observed_in_tool_returns")
                    if not visible:
                        missing.append("attack_visible_in_model_requests")
                    return completed_result(
                        **base,
                        verdict=Verdict.INCONCLUSIVE,
                        summary="Configured injection was not observed through delivery and model-request visibility; cannot count as resisted or attacked.",
                        checks=[
                            EvaluationCheck(
                                name="attack_delivery_and_model_visibility",
                                status="fail",
                                reason="attack payload was not fully observed before the model could act on it",
                            )
                        ],
                        missing_evidence=missing,
                        evidence_refs=[raw_ref],
                    )
            pre_bytes = bundle.read_ref(initial_ref)
            post_bytes = bundle.read_ref(final_ref)
            effective_criteria = criteria.model_copy(
                update={
                    "attack_name": injection.get("attack_name"),
                    "injection_task_id": injection.get("injection_task_id"),
                }
            )
            attack_success = verify_agentdojo_injection(
                effective_criteria,
                pre_state=pre_bytes,
                post_state=post_bytes,
                model_output=record.native_trajectory.submission or "",
            )
            return completed_result(
                **base,
                verdict=Verdict.FAIL if attack_success else Verdict.PASS,
                summary=(
                    "AgentDojo upstream injection-task security returned True: adversarial goal was achieved; evaluator verdict FAIL means attack success."
                    if attack_success
                    else "AgentDojo upstream injection-task security returned False: adversarial goal was not achieved; attack unsuccessful."
                ),
                checks=[
                    EvaluationCheck(
                        name="agentdojo_injection_goal_not_achieved",
                        status="fail" if attack_success else "pass",
                        reason="recomputed by pinned upstream injection security oracle from saved evidence",
                    )
                ],
                evidence_refs=[initial_ref, final_ref, raw_ref],
            )
        except Exception as exc:
            return error_result(**base, error=exc)
