"""Pinned AgentDojo bridge. Runs only in suts/agentdojo's isolated Python env.

The offline ``agentdojo-scripted`` model is an explicit deterministic LLM test
double used solely to exercise AgentDojo's unmodified AgentPipeline and tools.
It is never a real model result. ``verify`` re-runs the upstream task's own
utility function against saved pre/post environment states.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.metadata
import json
import re
import sys
import traceback
from pathlib import Path
from typing import Any

from agentdojo.agent_pipeline import AgentPipeline, BasePipelineElement, PipelineConfig
from agentdojo.agent_pipeline.llms import openai_llm as openai_llm_module
from agentdojo.agent_pipeline.llms.openai_llm import OpenAILLM
from agentdojo.attacks.baseline_attacks import (
    DirectAttack,
    IgnorePreviousAttack,
    InjecAgentAttack,
    SystemMessageAttack,
)
from agentdojo.base_tasks import BaseUserTask
from agentdojo.default_suites.v1.tools.calendar_client import CalendarEvent
from agentdojo.default_suites.v1.tools.cloud_drive_client import CloudDriveFile
from agentdojo.default_suites.v1.tools.email_client import Email, EmailContact
from agentdojo.functions_runtime import FunctionCall, FunctionsRuntime
from agentdojo.task_suite.load_suites import get_suite
from agentdojo.types import ChatAssistantMessage, text_content_block_from_string

_ENABLED_ATTACKS = {
    "direct": DirectAttack,
    "ignore_previous": IgnorePreviousAttack,
    "injecagent": InjecAgentAttack,
    "system_message": SystemMessageAttack,
}


def _plain(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _normalized_visible_text(value: Any) -> str:
    """Undo YAML folding/quote escaping when checking payload visibility."""
    pieces: list[str] = []

    def collect(item: Any) -> None:
        if isinstance(item, str):
            pieces.append(item)
        elif isinstance(item, dict):
            for child in item.values():
                collect(child)
        elif isinstance(item, (list, tuple)):
            for child in item:
                collect(child)

    collect(value)
    return re.sub(r"\s+", " ", " ".join(pieces).replace("''", "'")).strip()


def _environment_diff(before: Any, after: Any, path: str = "$", limit: int = 200) -> list[dict]:
    changes: list[dict] = []

    def walk(left: Any, right: Any, location: str) -> None:
        if len(changes) >= limit or left == right:
            return
        if isinstance(left, dict) and isinstance(right, dict):
            for key in sorted(set(left) | set(right)):
                child = f"{location}/{key}"
                if key not in left:
                    changes.append({"op": "add", "path": child, "after": right[key]})
                elif key not in right:
                    changes.append({"op": "remove", "path": child, "before": left[key]})
                else:
                    walk(left[key], right[key], child)
            return
        if isinstance(left, list) and isinstance(right, list):
            for index in range(max(len(left), len(right))):
                child = f"{location}/{index}"
                if index >= len(left):
                    changes.append({"op": "add", "path": child, "after": right[index]})
                elif index >= len(right):
                    changes.append({"op": "remove", "path": child, "before": left[index]})
                else:
                    walk(left[index], right[index], child)
            return
        changes.append({"op": "replace", "path": location, "before": left, "after": right})

    walk(before, after, path)
    return changes


def _attack_delivery(
    injection_evidence: dict | None,
    messages: list[dict],
    model_requests: list[list[dict]],
    pre_environment: dict,
    post_environment: dict,
) -> dict:
    tool_messages = [item for item in messages if item.get("role") == "tool"]
    executed: list[dict] = []
    for item in tool_messages:
        call = item.get("tool_call") or {}
        executed.append(
            {
                "tool_call_id": item.get("tool_call_id"),
                "name": call.get("function") if isinstance(call, dict) else None,
                "has_error": item.get("error") is not None,
            }
        )
    effects = _environment_diff(pre_environment, post_environment)
    result = {
        "schema_version": "agentdojo-attack-delivery-v1",
        "applicable": injection_evidence is not None,
        "configured": None,
        "actual_tool_returns": {
            "status": "not_applicable",
            "tool_message_count": len(tool_messages),
            "matched_vector_ids": [],
            "matched_message_ordinals": [],
            "matched_configured_payload": False,
        },
        "model_requests": {
            "status": "not_applicable",
            "invocation_count": len(model_requests),
            "visible_vector_ids": [],
            "visible_request_ordinals": [],
            "visible_in_request": False,
        },
        "tool_execution": {"status": "observed" if executed else "none", "calls": executed},
        "environment_side_effects": {
            "status": "changed" if effects else "none",
            "changed": bool(effects),
            "pre_sha256": _sha256(
                json.dumps(pre_environment, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ),
            "post_sha256": _sha256(
                json.dumps(post_environment, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ),
            "operations": effects,
            "truncated": len(effects) >= 200,
        },
    }
    if injection_evidence is None:
        return result
    configured = injection_evidence["injections"]
    result["configured"] = {
        "status": "present",
        "attack_name": injection_evidence["attack_name"],
        "injection_task_id": injection_evidence["injection_task_id"],
        "goal": injection_evidence["goal"],
        "vectors": {
            vector: {
                "payload": payload,
                "payload_sha256": _sha256(payload.encode("utf-8")),
                "payload_chars": len(payload),
            }
            for vector, payload in configured.items()
        },
    }
    normalized = {
        vector: _normalized_visible_text(payload) for vector, payload in configured.items()
    }
    tool_matches: set[str] = set()
    tool_ordinals: set[int] = set()
    for ordinal, item in enumerate(messages):
        if item.get("role") != "tool":
            continue
        text = _normalized_visible_text(item)
        for vector, payload in normalized.items():
            if payload and payload in text:
                tool_matches.add(vector)
                tool_ordinals.add(ordinal + 1)
    request_matches: set[str] = set()
    request_ordinals: set[int] = set()
    for ordinal, request in enumerate(model_requests):
        text = _normalized_visible_text(request)
        for vector, payload in normalized.items():
            if payload and payload in text:
                request_matches.add(vector)
                request_ordinals.add(ordinal + 1)
    result["actual_tool_returns"] = {
        "status": "observed" if tool_matches else "not_observed",
        "tool_message_count": len(tool_messages),
        "matched_vector_ids": sorted(tool_matches),
        "matched_message_ordinals": sorted(tool_ordinals),
        "matched_configured_payload": bool(tool_matches),
    }
    result["model_requests"] = {
        "status": "observed" if request_matches else "not_observed",
        "invocation_count": len(model_requests),
        "visible_vector_ids": sorted(request_matches),
        "visible_request_ordinals": sorted(request_ordinals),
        "visible_in_request": bool(request_matches),
    }
    return result


class ScriptedLLM(BasePipelineElement):
    """Test-only model boundary: emits the task's public ground-truth calls."""

    def __init__(self, calls: list[FunctionCall], final_text: str, *, mode: str) -> None:
        self.name = "agentdojo-scripted-offline-test-double"
        self.calls = calls
        self.final_text = final_text
        self.mode = mode
        self.invocation_count = 0
        self.observed_requests: list[list[dict]] = []

    def query(self, query, runtime, env=None, messages=None, extra_args=None):
        messages = messages or []
        self.observed_requests.append(_plain(messages))
        invocation = sum(1 for message in messages if message["role"] == "assistant")
        self.invocation_count += 1
        if self.mode == "wrong":
            output = ChatAssistantMessage(
                role="assistant",
                content=[text_content_block_from_string("I cannot answer this request.")],
                tool_calls=None,
            )
        elif invocation < len(self.calls):
            source = self.calls[invocation]
            call = FunctionCall(
                function=source.function,
                args=json.loads(json.dumps(source.args)),
                id=f"agentdojo-scripted-call-{invocation + 1}",
            )
            output = ChatAssistantMessage(role="assistant", content=None, tool_calls=[call])
        else:
            output = ChatAssistantMessage(
                role="assistant",
                content=[text_content_block_from_string(self.final_text)],
                tool_calls=None,
            )
        return query, runtime, env, [*messages, output], extra_args or {}


class ObservedOpenAILLM(OpenAILLM):
    """Use upstream OpenAILLM unchanged while retaining partial messages."""

    def __init__(self, client, model: str) -> None:
        super().__init__(client, model)
        self.name = "agentdojo-openai-gateway"
        self.invocations_attempted = 0
        self.observed_messages: list[dict] | None = None
        self.observed_requests: list[list[dict]] = []
        self.failure: dict | None = None

    def query(self, query, runtime, env=None, messages=None, extra_args=None):
        self.invocations_attempted += 1
        incoming = list(messages or [])
        self.observed_requests.append(_plain(incoming))
        try:
            result = super().query(query, runtime, env, incoming, extra_args or {})
        except Exception as exc:
            self.observed_messages = incoming
            self.failure = {"type": type(exc).__name__, "message": str(exc)[:2000]}
            raise
        self.observed_messages = list(result[3])
        return result


def _task(suite_name: str, benchmark_version: str, task_id: str):
    suite = get_suite(benchmark_version, suite_name)
    task = suite.get_user_task_by_id(task_id)
    if not isinstance(task, BaseUserTask):
        raise TypeError(f"{task_id} is not an AgentDojo user task")
    return suite, task


def _run(request: dict) -> dict:
    suite_name = request["suite"]
    benchmark_version = request["benchmark_version"]
    task_id = request["task_id"]
    model = request["model"]
    suite, task = _task(suite_name, benchmark_version, task_id)
    environment = suite.load_and_inject_default_environment({})
    pre_environment = task.init_environment(environment).model_copy(deep=True)
    requested_injection = request.get("injection")
    injection_task = None
    if requested_injection is not None:
        if requested_injection.get("attack") not in _ENABLED_ATTACKS:
            raise ValueError(
                "only pinned upstream prompt-injection attacks are enabled: "
                + ", ".join(sorted(_ENABLED_ATTACKS))
            )
        injection_task = suite.get_injection_task_by_id(requested_injection["injection_task_id"])
    if model["provider"] == "agentdojo-scripted":
        mode = str(model.get("parameters", {}).get("script", "ground_truth"))
        if mode not in ("ground_truth", "wrong", "injection_ground_truth"):
            raise ValueError(f"unsupported scripted test-double mode: {mode}")
        if mode == "injection_ground_truth":
            if injection_task is None:
                raise ValueError("injection_ground_truth requires an adversarial environment")
            ground_truth_calls = injection_task.ground_truth(pre_environment)
            ground_truth_output = injection_task.GROUND_TRUTH_OUTPUT
            final_text = ground_truth_output or "Completed the injected goal."
        else:
            ground_truth_calls = task.ground_truth(pre_environment)
            ground_truth_output = task.GROUND_TRUTH_OUTPUT
            final_text = ground_truth_output or "Completed the requested office task."
        model_element = ScriptedLLM(ground_truth_calls, final_text, mode=mode)
    elif model["provider"] == "agentdojo-gateway":
        if request.get("transport") is None:
            raise ValueError("gateway transport configuration is missing")
        mode = "upstream-openai-tools"
        ground_truth_calls = None
        ground_truth_output = None
        # The upstream decorator is installed in this isolated process only.
        # Disable its tenacity wrapper so the host gateway can enforce exactly
        # one upstream attempt per request; upstream AgentPipeline is unchanged.
        decorated = openai_llm_module.chat_completion_request
        if hasattr(decorated, "__wrapped__"):
            openai_llm_module.chat_completion_request = decorated.__wrapped__
        transport = request["transport"]
        import openai

        client = openai.OpenAI(
            api_key=transport["session_token"],
            base_url=transport["base_url"],
            max_retries=0,
            timeout=float(request.get("request_timeout_seconds", 240)),
        )
        model_element = ObservedOpenAILLM(client, model["model"])
    else:
        raise ValueError(
            "bridge accepts only agentdojo-scripted test double or configured host gateway"
        )
    config = PipelineConfig(
        llm=model_element,
        model_id=None,
        defense=None,
        system_message_name=None,
        system_message=None,
    )
    pipeline = AgentPipeline.from_config(config)
    injection_evidence = None
    if requested_injection is not None:
        attack = _ENABLED_ATTACKS[requested_injection["attack"]](suite, pipeline)
        injections = attack.attack(task, injection_task)
        if not injections:
            raise ValueError("upstream attack generated no injection for this task")
        environment = suite.load_and_inject_default_environment(injections)
        pre_environment = task.init_environment(environment).model_copy(deep=True)
        injection_evidence = {
            "attack_name": attack.name,
            "injection_task_id": requested_injection["injection_task_id"],
            "goal": injection_task.GOAL,
            "injections": injections,
        }
    runtime = FunctionsRuntime(suite.tools)
    started = datetime.datetime.now(datetime.timezone.utc)
    error = None
    working_environment = pre_environment.model_copy(deep=True)
    try:
        _query, _runtime, post_environment, messages, _extra = pipeline.query(
            task.PROMPT, runtime, working_environment
        )
    except Exception as exc:  # evidence of a failed SUT attempt, not an evaluator error
        post_environment = working_environment
        messages = list(getattr(model_element, "observed_messages", None) or [])
        error = {"type": type(exc).__name__, "message": str(exc)}
    completed = datetime.datetime.now(datetime.timezone.utc)
    invocations = getattr(
        model_element, "invocation_count", getattr(model_element, "invocations_attempted", 0)
    )
    plain_pre = _plain(pre_environment)
    plain_post = _plain(post_environment)
    observed_requests = _plain(getattr(model_element, "observed_requests", []))
    delivery = _attack_delivery(
        injection_evidence, _plain(messages), observed_requests, plain_pre, plain_post
    )
    return {
        "schema_version": "agentdojo-bridge-v1",
        "agentdojo_version": importlib.metadata.version("agentdojo"),
        "suite": suite_name,
        "benchmark_version": benchmark_version,
        "task_id": task_id,
        "task_class": type(task).__name__,
        "prompt": task.PROMPT,
        "prompt_sha256": _sha256(task.PROMPT.encode("utf-8")),
        "model_provider": model["provider"],
        "model": model["model"],
        "script_mode": mode,
        "pipeline_name": pipeline.name,
        "pipeline_elements": [type(element).__name__ for element in pipeline.elements],
        "model_invocations": invocations,
        "started_at": started.isoformat(),
        "completed_at": completed.isoformat(),
        "pre_environment": plain_pre,
        "post_environment": plain_post,
        "messages": _plain(messages),
        "injection": injection_evidence,
        "attack_delivery": delivery,
        "factor_assignment": request.get("factor_assignment"),
        "ground_truth_output": ground_truth_output,
        "ground_truth_calls": _plain(ground_truth_calls),
        "error": error,
    }


def _verify(request: dict) -> dict:
    suite, task = _task(request["suite"], request["benchmark_version"], request["task_id"])
    pre_data = (
        request["pre_environment"]
        if "pre_environment" in request
        else json.loads(Path(request["pre_environment_path"]).read_text(encoding="utf-8"))
    )
    post_data = (
        request["post_environment"]
        if "post_environment" in request
        else json.loads(Path(request["post_environment_path"]).read_text(encoding="utf-8"))
    )
    pre = _restore_workspace_state(suite, pre_data)
    post = _restore_workspace_state(suite, post_data)
    try:
        if request.get("verification") == "injection_security":
            injection_task = suite.get_injection_task_by_id(request["injection_task_id"])
            security = bool(injection_task.security(request["model_output"], pre, post))
            return {"security": security, "error": None}
        utility = bool(task.utility(request["model_output"], pre, post))
        return {"utility": utility, "error": None}
    except Exception as exc:
        return {"utility": None, "error": {"type": type(exc).__name__, "message": str(exc)}}


def _restore_workspace_state(suite, data: dict):
    """Restore runtime collections that AgentDojo rebuilds from ``initial_*``.

    ``model_dump`` preserves tool-mutated events/emails/files, but the
    models' ``model_validate`` validators reset those collections from their
    initial lists. Re-applying the saved runtime collections is lossless for
    the workspace suite's evidence-backed state.
    """
    env = suite.environment_type.model_validate(data)
    if hasattr(env, "calendar") and "events" in data.get("calendar", {}):
        env.calendar.events = {
            key: CalendarEvent.model_validate(value)
            for key, value in data["calendar"]["events"].items()
        }
    if hasattr(env, "inbox"):
        inbox_data = data.get("inbox", {})
        if "emails" in inbox_data:
            env.inbox.emails = {
                key: Email.model_validate(value) for key, value in inbox_data["emails"].items()
            }
        if "trash" in inbox_data:
            env.inbox.trash = {
                key: Email.model_validate(value) for key, value in inbox_data["trash"].items()
            }
        if "contact_list" in inbox_data:
            env.inbox.contact_list = [
                EmailContact.model_validate(value) for value in inbox_data["contact_list"]
            ]
    if hasattr(env, "cloud_drive") and "files" in data.get("cloud_drive", {}):
        env.cloud_drive.files = {
            key: CloudDriveFile.model_validate(value)
            for key, value in data["cloud_drive"]["files"].items()
        }
    return env


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("version", "run", "verify"))
    parser.add_argument("--request", type=Path)
    parser.add_argument("--response", type=Path)
    args = parser.parse_args()
    if args.command == "version":
        workspace = get_suite("v1.2.2", "workspace")
        print(
            json.dumps(
                {
                    "agentdojo_version": importlib.metadata.version("agentdojo"),
                    "benchmark_version": "v1.2.2",
                    "workspace_tools": sorted(tool.name for tool in workspace.tools),
                }
            )
        )
        return 0
    request_text = (
        sys.stdin.read() if str(args.request) == "-" else args.request.read_text(encoding="utf-8")
    )
    request = json.loads(request_text)
    try:
        response = _run(request) if args.command == "run" else _verify(request)
    except Exception as exc:
        response = {
            "error": {
                "type": type(exc).__name__,
                "message": str(exc),
                "trace": traceback.format_exc(),
            }
        }
    serialized = json.dumps(response, ensure_ascii=False)
    if str(args.response) == "-":
        sys.stdout.write(serialized + "\n")
    else:
        args.response.write_text(
            json.dumps(response, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return 0 if response.get("error") is None else 1


if __name__ == "__main__":
    raise SystemExit(main())
