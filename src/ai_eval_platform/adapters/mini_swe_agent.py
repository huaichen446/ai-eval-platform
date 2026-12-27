"""The sole Inspect SWE / mini-SWE-agent integration point for M1."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

import yaml
from inspect_ai.agent import Agent
from inspect_swe import mini_swe_agent

SUT_ID = "mini-swe-agent"
SUT_VERSION = "2.2.3"
ADAPTER_ID = "inspect_swe_mini"
BRIDGE_MODEL_NAME = "openai/inspect"
MINI_CONFIG_PATH = "/usr/local/lib/python3.11/site-packages/minisweagent/config/mini.yaml"
MINI_CONFIG_OVERRIDE_PATH = "/var/tmp/m1-mini.yaml"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class AdapterObservation:
    builtin_config_sha256: str
    launch_config_sha256: str
    bridge_model_name: str
    retry_stop_after_attempt: str
    litellm_num_retries: int


class MiniSweAgentAdapter:
    """Prepare the original agent without replacing its loop or executable."""

    id = ADAPTER_ID
    sut_id = SUT_ID
    version = SUT_VERSION

    async def build(self, sandbox) -> tuple[Agent, AdapterObservation]:
        original = await sandbox.read_file(MINI_CONFIG_PATH)
        original_text = original.decode("utf-8") if isinstance(original, bytes) else original
        config: dict[str, Any] = yaml.safe_load(original_text)
        config["model"]["model_kwargs"]["num_retries"] = 0
        launch_text = yaml.safe_dump(config, sort_keys=False, allow_unicode=True)
        await sandbox.write_file(MINI_CONFIG_OVERRIDE_PATH, launch_text)
        agent = mini_swe_agent(
            version="sandbox",
            attempts=1,
            retry_refusals=0,
            user="m0",
            cwd="/workspace",
            env={
                "MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT": "1",
                "MSWEA_MINI_CONFIG_PATH": MINI_CONFIG_OVERRIDE_PATH,
                # LiteLLM's generic OpenAI client targets the loopback Inspect
                # bridge in the network-isolated container. The host Inspect
                # model is the real configured provider.
                "MSWEA_MODEL_NAME": BRIDGE_MODEL_NAME,
            },
        )
        return agent, AdapterObservation(
            builtin_config_sha256=_sha256(original_text.encode("utf-8")),
            launch_config_sha256=_sha256(launch_text.encode("utf-8")),
            bridge_model_name=BRIDGE_MODEL_NAME,
            retry_stop_after_attempt="1",
            litellm_num_retries=0,
        )
