"""Minimal Docker boundary for AgentDojo with a fixed-destination gateway relay."""

from __future__ import annotations

import json
import os
import subprocess
import time
from uuid import uuid4

from ..model_gateway import ControlledModelGateway

AGENTDOJO_IMAGE = "ai-eval-agentdojo:0.1.35-local"
RELAY_PORT = 18080


class AgentDojoSandboxError(RuntimeError):
    pass


def agentdojo_image_id() -> str:
    completed = subprocess.run(
        ["docker", "image", "inspect", AGENTDOJO_IMAGE, "--format", "{{.Id}}"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if completed.returncode != 0 or not completed.stdout.strip():
        raise AgentDojoSandboxError(f"AgentDojo image missing: {AGENTDOJO_IMAGE}")
    return completed.stdout.strip()


def run_agentdojo_isolated(command: str, request: dict, *, timeout: float) -> dict:
    """Wheel-installed Worker fallback: bridge/verifier in the SUT image, no network.

    Scripted offline runs and independent verification need no model gateway.
    Provider calls never take this path. The private verifier input is sent via
    stdin only to this evaluator-side process, never to a SUT run container.
    """
    if command == "run" and request.get("model", {}).get("provider") != "agentdojo-scripted":
        raise AgentDojoSandboxError("isolated no-network bridge only accepts scripted offline runs")
    if command not in ("run", "verify"):
        raise AgentDojoSandboxError(f"unsupported isolated AgentDojo bridge command: {command}")
    agentdojo_image_id()
    name = f"ai-eval-m4-iso-{uuid4().hex[:12]}"
    command_line = [
        "docker",
        "run",
        "--rm",
        "-i",
        "--name",
        name,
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
        "1",
        "--memory",
        "768m",
        "--pids-limit",
        "64",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=32m",
        AGENTDOJO_IMAGE,
        command,
        "--request",
        "-",
        "--response",
        "-",
    ]
    try:
        completed = subprocess.run(
            command_line,
            input=json.dumps(request, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=20, check=False)
        raise AgentDojoSandboxError(f"isolated bridge {command} exceeded {timeout}s") from exc
    try:
        return json.loads(completed.stdout)
    except Exception as exc:
        raise AgentDojoSandboxError(
            f"isolated bridge {command} produced no valid response (exit {completed.returncode}); "
            f"stderr={completed.stderr[-1000:]}"
        ) from exc


class AgentDojoContainerSandbox:
    def __init__(self, gateway: ControlledModelGateway) -> None:
        self.gateway = gateway
        suffix = uuid4().hex[:12]
        self.sut_name = f"ai-eval-m4-sut-{suffix}"
        self.relay_name = f"ai-eval-m4-relay-{suffix}"
        self.network = f"ai-eval-m4-net-{suffix}"
        # Host CLI: relay reaches gateway on the host via host-gateway.
        # Containerized Worker: Compose supplies a dedicated internal ingress
        # network shared only with the Worker, and the relay resolves "worker".
        self.relay_network = os.environ.get("AI_EVAL_GATEWAY_RELAY_NETWORK", "").strip() or None
        self.relay_host = os.environ.get(
            "AI_EVAL_GATEWAY_RELAY_HOST", "host.docker.internal"
        ).strip()
        if self.relay_network and not self.relay_host:
            raise AgentDojoSandboxError("relay ingress network requires an explicit upstream host")
        self.image_id: str | None = None
        self.started = False

    @staticmethod
    def _docker(arguments: list[str], *, timeout: float = 60, **kwargs):
        return subprocess.run(
            ["docker", *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
            check=False,
            **kwargs,
        )

    def __enter__(self) -> "AgentDojoContainerSandbox":
        inspected = self._docker(["image", "inspect", AGENTDOJO_IMAGE, "--format", "{{.Id}}"])
        if inspected.returncode != 0:
            raise AgentDojoSandboxError(
                f"AgentDojo container image missing: {AGENTDOJO_IMAGE}; "
                f"{inspected.stderr[-500:]}"
            )
        self.image_id = inspected.stdout.strip()
        created = self._docker(["network", "create", "--internal", self.network])
        if created.returncode != 0:
            raise AgentDojoSandboxError(f"cannot create internal Docker network: {created.stderr}")
        relay_command = [
            "run",
            "-d",
            "--rm",
            "--name",
            self.relay_name,
        ]
        if self.relay_network:
            relay_command += ["--network", self.relay_network]
        else:
            relay_command += [
                "--network",
                "bridge",
                "--add-host",
                "host.docker.internal:host-gateway",
            ]
        relay_command += [
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--user",
            "10001:10001",
            "--entrypoint",
            "python",
            "-e",
            f"AI_EVAL_GATEWAY_HOST={self.relay_host}",
            "-e",
            f"AI_EVAL_GATEWAY_PORT={self.gateway.port}",
            "-e",
            f"AI_EVAL_RELAY_PORT={RELAY_PORT}",
            AGENTDOJO_IMAGE,
            "-B",
            "/app/gateway_relay.py",
        ]
        relay = self._docker(relay_command)
        if relay.returncode != 0:
            self._cleanup()
            raise AgentDojoSandboxError(f"cannot start fixed gateway relay: {relay.stderr}")
        connected = self._docker(["network", "connect", self.network, self.relay_name])
        if connected.returncode != 0:
            self._cleanup()
            raise AgentDojoSandboxError(
                f"cannot attach relay to internal network: {connected.stderr}"
            )
        time.sleep(0.3)
        running = self._docker(["inspect", "--format", "{{.State.Running}}", self.relay_name])
        if running.returncode != 0 or running.stdout.strip() != "true":
            self._cleanup()
            raise AgentDojoSandboxError("gateway relay exited before SUT start")
        self.started = True
        return self

    def run_bridge(self, request: dict, *, timeout: float) -> dict:
        transport = {
            "base_url": f"http://{self.relay_name}:{RELAY_PORT}/v1",
            "session_token": self.gateway.token,
        }
        payload = {**request, "transport": transport}
        command = [
            "docker",
            "run",
            "--rm",
            "-i",
            "--name",
            self.sut_name,
            "--network",
            self.network,
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--user",
            "10001:10001",
            "--cpus",
            "1",
            "--memory",
            "768m",
            "--pids-limit",
            "64",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=32m",
            AGENTDOJO_IMAGE,
            "run",
            "--request",
            "-",
            "--response",
            "-",
        ]
        try:
            completed = subprocess.run(
                command,
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            self._docker(["rm", "-f", self.sut_name])
            raise AgentDojoSandboxError(f"AgentDojo container exceeded {timeout}s") from exc
        try:
            response = json.loads(completed.stdout)
        except Exception as exc:
            raise AgentDojoSandboxError(
                f"AgentDojo container produced no valid response (exit {completed.returncode}); "
                f"stderr={completed.stderr[-1000:]}"
            ) from exc
        if response.get("schema_version") != "agentdojo-bridge-v1":
            raise AgentDojoSandboxError(
                f"AgentDojo container refused run (exit {completed.returncode}): "
                f"{str(response.get('error'))[:1000]}"
            )
        return response

    def probe_boundary(self) -> dict:
        """Diagnostic in the same SUT image/network/user; no upstream code or secrets."""
        completed = self._docker(
            [
                "run",
                "--rm",
                "--network",
                self.network,
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges:true",
                "--user",
                "10001:10001",
                "-e",
                f"AI_EVAL_PROBE_RELAY_HOST={self.relay_name}",
                "-e",
                f"AI_EVAL_PROBE_RELAY_PORT={RELAY_PORT}",
                "--entrypoint",
                "python",
                AGENTDOJO_IMAGE,
                "-B",
                "/app/boundary_probe.py",
            ],
            timeout=30,
        )
        if completed.returncode != 0:
            raise AgentDojoSandboxError(f"boundary probe failed: {completed.stderr[-500:]}")
        return json.loads(completed.stdout.strip().splitlines()[-1])

    def _cleanup(self) -> None:
        for name in (self.sut_name, self.relay_name):
            self._docker(["rm", "-f", name], timeout=20)
        if self.started or self.image_id is not None:
            self._docker(["network", "rm", self.network], timeout=20)
        self.started = False

    def __exit__(self, exc_type, exc, traceback) -> None:
        self._cleanup()
