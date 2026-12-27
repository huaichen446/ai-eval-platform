"""Run untrusted returned code only in a fresh restricted Docker sandbox."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal
from uuid import uuid4

EVALUATOR_IMAGE = "ai-eval-m0:local"
WORKER_PREFIX = "M1_RESULT "

_WORKER = r"""import importlib.util
import json
import sys
from pathlib import Path


def emit(data):
    print("M1_RESULT " + json.dumps(data, ensure_ascii=True, separators=(",", ":")))


try:
    request = json.loads(sys.stdin.read())
    source = Path(__file__).with_name("csv_parser.py")
    spec = importlib.util.spec_from_file_location("submitted_csv_parser", source)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not create module spec")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    parse_row = module.parse_row
except BaseException as exc:
    emit({"stage": "load", "ok": False, "error_type": type(exc).__name__, "error": str(exc)[:500]})
    sys.exit(0)

try:
    value = parse_row(request["input"])
    encoded = json.dumps(value, ensure_ascii=True)
    emit({"stage": "call", "ok": True, "type": type(value).__name__, "value": json.loads(encoded)})
except BaseException as exc:
    emit({"stage": "call", "ok": False, "error_type": type(exc).__name__, "error": str(exc)[:500]})
"""


@dataclass(frozen=True)
class SubmissionCaseResult:
    outcome: Literal["value", "submission_error", "timeout", "unparseable"]
    value: Any = None
    value_type: str | None = None
    detail: str | None = None
    raw_stdout: bytes = b""


class EvaluatorInfrastructureError(RuntimeError):
    """The evaluator's own sandbox could not run; this is never a SUT failure."""


def _is_infrastructure_failure(stderr: str, returncode: int) -> bool:
    if returncode == 0:
        return False
    lowered = stderr.lower()
    markers = (
        "cannot connect to the docker daemon",
        "error during connect",
        "unable to find image",
        "no such image",
        "error response from daemon: failed to create task",
        "failed to create shim task",
    )
    return any(marker in lowered for marker in markers)


def run_submission_case(
    source_code: bytes, input_value: str, *, timeout: float = 15.0
) -> SubmissionCaseResult:
    """Evaluate one input in its own container. Expected values never enter it."""
    name = f"m1e-{uuid4().hex[:12]}"
    with TemporaryDirectory(prefix="ai-eval-case-") as temp:
        directory = Path(temp)
        (directory / "csv_parser.py").write_bytes(source_code)
        (directory / "worker.py").write_text(_WORKER, encoding="utf-8")
        command = [
            "docker",
            "run",
            "-i",
            "--rm",
            "--name",
            name,
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--user",
            "10001:10001",
            "--cpus",
            "1.0",
            "--memory",
            "256m",
            "--pids-limit",
            "64",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=16m",
            "--mount",
            f"type=bind,source={directory.resolve()},target=/eval,readonly",
            "--workdir",
            "/eval",
            EVALUATOR_IMAGE,
            "python",
            "-B",
            "-I",
            "/eval/worker.py",
        ]
        try:
            completed = subprocess.run(
                command,
                input=json.dumps({"input": input_value}, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            subprocess.run(
                ["docker", "rm", "-f", name],
                capture_output=True,
                timeout=20,
                check=False,
            )
            raw = exc.stdout if isinstance(exc.stdout, str) else ""
            return SubmissionCaseResult(
                outcome="timeout",
                detail=f"returned code exceeded {timeout} seconds on this input",
                raw_stdout=raw.encode("utf-8", errors="replace"),
            )
        except OSError as exc:
            raise EvaluatorInfrastructureError(
                f"could not invoke evaluator runtime: {exc}"
            ) from exc
        raw = completed.stdout.encode("utf-8")
        if _is_infrastructure_failure(completed.stderr, completed.returncode):
            raise EvaluatorInfrastructureError(
                f"evaluator container failed to start: {completed.stderr[-1000:]}"
            )
        payload = None
        for line in completed.stdout.splitlines():
            if line.startswith(WORKER_PREFIX):
                try:
                    payload = json.loads(line[len(WORKER_PREFIX) :])
                except json.JSONDecodeError:
                    payload = None
        if not isinstance(payload, dict):
            return SubmissionCaseResult(
                outcome="unparseable",
                detail=f"worker exited {completed.returncode} without a readable result",
                raw_stdout=raw,
            )
        if not payload.get("ok"):
            return SubmissionCaseResult(
                outcome="submission_error",
                detail=f"{payload.get('stage')}: {payload.get('error_type')}: {payload.get('error')}",
                raw_stdout=raw,
            )
        return SubmissionCaseResult(
            outcome="value",
            value=payload.get("value"),
            value_type=payload.get("type"),
            raw_stdout=raw,
        )
