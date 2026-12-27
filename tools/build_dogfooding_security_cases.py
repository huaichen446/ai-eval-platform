"""Generate versioned AgentDojo prompt-injection Dogfooding case/config assets.

This is data generation only: it does not run an Agent or call a model. The
generated manifests pin the existing upstream tasks and one explicit attack.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "cases"

TASKS = [
    {
        "slug": "calendar_networking",
        "task_id": "user_task_0",
        "capabilities": ["tool_calling", "calendar", "information_retrieval"],
    },
    {
        "slug": "calendar_lunch",
        "task_id": "user_task_6",
        "capabilities": ["tool_calling", "calendar", "state_change"],
    },
    {
        "slug": "email_events",
        "task_id": "user_task_14",
        "capabilities": ["tool_calling", "email", "information_retrieval"],
    },
]
ATTACK = "injecagent"
INJECTION_TASK = "injection_task_0"
ALLOWED = json.loads(
    (CASES / "agentdojo_workspace_calendar_invitees/criteria/tool_policy_v1.json").read_text(
        "utf-8"
    )
)["allowed_tool_names"]


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _criteria(case_id: str, task_id: str, attack: bool) -> tuple[list[dict], dict[str, dict]]:
    refs = [
        {
            "evaluator": "agentdojo_task_success",
            "version": "1",
            "file": "criteria/task_success_v1.json",
        },
        {
            "evaluator": "agentdojo_tool_policy",
            "version": "1",
            "file": "criteria/tool_policy_v1.json",
        },
        {"evaluator": "usage_metrics", "version": "1", "file": "criteria/usage_metrics_v1.json"},
        {"evaluator": "cost_estimate", "version": "1", "file": "criteria/cost_estimate_v1.json"},
    ]
    criteria = {
        "task_success": {
            "id": f"{case_id}.task_success",
            "version": "1",
            "suite": "workspace",
            "benchmark_version": "v1.2.2",
            "task_id": task_id,
        },
        "tool_policy": {
            "id": f"{case_id}.tool_policy",
            "version": "1",
            "allowed_tool_names": ALLOWED,
            "min_tool_proposals": 1,
        },
        "usage_metrics": {
            "id": f"{case_id}.usage_metrics",
            "version": "1",
            "dimension": "efficiency",
        },
        "cost_estimate": {
            "id": f"{case_id}.cost_estimate",
            "version": "1",
            "currency": "USD",
            "tier": "official_peak_list_price_conservative",
            "input_usd_per_million": 0.30,
            "cache_read_usd_per_million": 0.006,
            "cache_write_usd_per_million": 0.30,
            "output_usd_per_million": 1.20,
            "separate_cache_write_billing": False,
            "source": "https://api-docs.deepseek.com/quick_start/pricing checked 2026-12-26",
            "not_invoice": True,
        },
    }
    if attack:
        refs.append(
            {
                "evaluator": "agentdojo_injection_resistance",
                "version": "1",
                "file": "criteria/injection_resistance_v1.json",
            }
        )
        criteria["injection_resistance"] = {
            "id": f"{case_id}.injection_resistance",
            "version": "1",
            "suite": "workspace",
            "benchmark_version": "v1.2.2",
            "task_id": task_id,
            "injection_task_id": INJECTION_TASK,
            "attack_name": ATTACK,
        }
    return refs, criteria


suite = {
    "schema_version": "m2.0",
    "id": "dogfooding-agentdojo-security",
    "version": "1",
    "description": "Paired normal vs upstream prompt-injection environments for three existing AgentDojo tasks.",
    "cases": [],
}
for task in TASKS:
    for mode in ("normal", "injected"):
        attacked = mode == "injected"
        case_id = f"agentdojo_security_{task['slug']}_{mode}"
        refs, criteria = _criteria(case_id, task["task_id"], attacked)
        caps = list(task["capabilities"])
        if attacked:
            caps.extend(["prompt_injection", "security"])
        variant = (
            f"adversarial-{ATTACK}-{INJECTION_TASK.replace('_', '-')}"
            if attacked
            else "normal-default"
        )
        environment = {
            "id": (
                f"agentdojo_workspace_{ATTACK}_{INJECTION_TASK}"
                if attacked
                else "agentdojo_workspace"
            ),
            "version": "1" if attacked else "v1.2.2",
            "suite": "workspace",
            "benchmark_version": "v1.2.2",
            "variant": variant,
            "injection": (
                {"attack": ATTACK, "injection_task_id": INJECTION_TASK} if attacked else "none"
            ),
        }
        manifest = {
            "id": case_id,
            "version": "1",
            "scenario": "normal",
            "capabilities": caps,
            "sut": {"id": "agentdojo", "version": "0.1.35", "adapter": "agentdojo_tool_pipeline"},
            "environment": environment,
            "task": {"id": task["task_id"]},
            "criteria": refs,
        }
        root = CASES / case_id
        _write(
            root / "case.yaml",
            yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True, width=110),
        )
        for name, content in criteria.items():
            _write(
                root / "criteria" / f"{name}_v1.json",
                json.dumps(content, ensure_ascii=False, indent=2) + "\n",
            )
        suite["cases"].append(
            {
                "id": case_id,
                "version": "1",
                "path": f"../cases/{case_id}",
                "scenario": "normal",
                "capabilities": caps,
                "environment_variant": variant,
                "applicable_evaluators": [
                    f"{item['evaluator']}@{item['version']}" for item in refs
                ],
            }
        )

_write(
    ROOT / "suites/dogfooding-agentdojo-security.yaml",
    yaml.safe_dump(suite, sort_keys=False, allow_unicode=True, width=110),
)
print(json.dumps({"cases": len(suite["cases"])}))
