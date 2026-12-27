"""Verify Docker policy and the actual unprivileged process before a probe."""

import asyncio
import json
import re
import subprocess

from inspect_ai.util import sandbox


# Select only policy fields. Never capture Config.Env, labels or mount sources.
_FORMAT = """{
 "image_id": {{json .Image}},
 "network": {{json .HostConfig.NetworkMode}},
 "privileged": {{json .HostConfig.Privileged}},
 "read_only": {{json .HostConfig.ReadonlyRootfs}},
 "cap_drop": {{json .HostConfig.CapDrop}},
 "cap_add": {{json .HostConfig.CapAdd}},
 "cpu_nanos": {{json .HostConfig.NanoCpus}},
 "memory_bytes": {{json .HostConfig.Memory}},
 "pids": {{json .HostConfig.PidsLimit}},
 "mounts": [{{range $i, $m := .Mounts}}{{if $i}},{{end}}{{json $m.Type}}{{end}}]
}"""

_PROCESS = """
import importlib.metadata, json, os, shutil, socket
from pathlib import Path
status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
print(json.dumps(dict(uid=os.geteuid(), gid=os.getegid(), cwd=os.getcwd(),
    cap_effective=int(status['CapEff'], 16), cap_permitted=int(status['CapPrm'], 16),
    cap_inheritable=int(status['CapInh'], 16), cap_ambient=int(status['CapAmb'], 16),
    no_new_privs=int(status['NoNewPrivs']),
    interfaces=sorted(name for _, name in socket.if_nameindex()),
    mini_version=importlib.metadata.version('mini-swe-agent'), mini=shutil.which('mini'))))
"""


def _validate(policy: dict, process: dict) -> None:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", policy.get("image_id") or ""):
        raise RuntimeError("missing Docker image identity")
    # Docker Engine 29 reports CAP_SETUID, Compose accepts SETUID.
    added = policy.get("cap_add")
    if not isinstance(added, list) or not all(isinstance(cap, str) for cap in added):
        raise RuntimeError("missing Docker capability list")
    if sorted(cap.removeprefix("CAP_") for cap in added) != ["SETGID", "SETUID"]:
        raise RuntimeError("expected only SETGID and SETUID for the Inspect tools service")
    if (
        policy.get("network") != "none"
        or policy.get("privileged") is not False
        or policy.get("read_only") is not True
        or policy.get("cap_drop") != ["ALL"]
        or not isinstance(policy.get("mounts"), list)
        or set(policy["mounts"]) - {"tmpfs"}
    ):
        raise RuntimeError("unsafe Docker network, privilege or mount settings")
    for key, maximum in (("cpu_nanos", 10**9), ("memory_bytes", 1536 * 2**20), ("pids", 128)):
        value = policy.get(key)
        if type(value) is not int or not 0 < value <= maximum:
            raise RuntimeError(f"missing or excessive Docker limit: {key}")
    expected = dict(
        uid=10001,
        gid=10001,
        cwd="/workspace",
        no_new_privs=1,
        cap_effective=0,
        cap_permitted=0,
        cap_inheritable=0,
        cap_ambient=0,
        interfaces=["lo"],
        mini_version="2.2.3",
        mini="/usr/local/bin/mini",
    )
    for name, value in expected.items():
        if process.get(name) != value:
            raise RuntimeError(f"unexpected sandbox process field: {name}")


async def inspect_isolation(container: str | None) -> dict:
    """Cross-check a live Inspect container and its default exec user."""
    if not container or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", container):
        raise RuntimeError("expected an Inspect Docker container name")
    result = await asyncio.to_thread(
        subprocess.run,
        ["docker", "container", "inspect", "--format", _FORMAT, container],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    policy = json.loads(result.stdout)
    probe = await sandbox().exec(["python", "-I", "-B", "-c", _PROCESS], timeout=10)
    if not probe.success:
        raise RuntimeError("sandbox process inspection failed")
    process = json.loads(probe.stdout)
    _validate(policy, process)
    return {"docker": policy, "process": process}


async def inspect_tools() -> dict:
    """Check the actual tools installation after Inspect has injected it."""
    # Location is specific to the pinned Inspect AI version.
    from inspect_ai.util._sandbox._cli import SANDBOX_TOOLS_DIR

    box = sandbox()
    info = await box.exec(["stat", "-c", "%u:%g:%a", SANDBOX_TOOLS_DIR])
    if not info.success or info.stdout.strip() != "0:0:700":
        raise RuntimeError("Inspect tools are not private to the container's root user")
    writable = await box.exec(["test", "-w", SANDBOX_TOOLS_DIR])
    if writable.returncode != 1:
        raise RuntimeError("unverified write protection for Inspect tools")
    remote = await box.exec_remote(["id", "-u"], stream=False)
    if not remote.success or remote.stdout.strip() != "10001":
        raise RuntimeError("Inspect remote command did not drop privileges")
    return {"owner_group_mode": info.stdout.strip(), "m0_writable": False, "remote_uid": 10001}


async def inspect_mini() -> dict:
    """Import the installed CLI in the isolated container, without calling it."""
    script = """
import json, os, sys
from importlib.metadata import version
from inspect import signature
os.environ["MSWEA_SILENT_STARTUP"] = "1"
from minisweagent.agents.default import DefaultAgent
from minisweagent.environments.local import LocalEnvironment
from minisweagent.run.mini import main

if not {"agent_class", "task", "output", "yolo", "exit_immediately"} <= set(signature(main).parameters):
    raise RuntimeError("mini CLI parameters incompatible with Inspect SWE")
if not all(callable(f) for f in (DefaultAgent.run, DefaultAgent.save, LocalEnvironment.execute)):
    raise RuntimeError("missing mini interface")
print(json.dumps({"python": sys.version.split()[0], "mini": version("mini-swe-agent"),
                  "litellm": version("litellm"), "openai": version("openai")}))
"""
    result = await sandbox().exec(["python", "-I", "-B", "-c", script], timeout=30)
    if not result.success:
        raise RuntimeError("mini import or CLI signature check failed")
    return json.loads(result.stdout)
