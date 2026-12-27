"""Versioned AgentDojo task references; no AgentDojo import in the host package."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from ..contracts import TestCaseSpec
from .csv_fixture import CriterionFile, _inside


@dataclass(frozen=True)
class LoadedAgentDojoCase:
    root: Path
    id: str
    version: str
    task: str
    suite_name: str
    benchmark_version: str
    task_id: str
    environment_id: str
    environment_version: str
    sut_id: str
    sut_version: str
    adapter: str
    criterion_files: tuple[CriterionFile, ...]
    criteria_paths: dict[str, Path]
    scenario: str = "normal"
    capabilities: tuple[str, ...] = ()
    # Deliberately no serialized AgentDojo state or package fixture in git.
    environment_variant: str = "default"
    attack_name: str | None = None
    injection_task_id: str | None = None


def load_agentdojo_case(case_dir: Path) -> LoadedAgentDojoCase:
    root = Path(case_dir).resolve()
    raw = yaml.safe_load((root / "case.yaml").read_text(encoding="utf-8"))
    adapter = raw["sut"]["adapter"]
    if adapter != "agentdojo_tool_pipeline":
        raise ValueError(f"not an AgentDojo adapter case: {adapter!r}")
    environment = raw["environment"]
    task = raw["task"]
    injection = environment.get("injection", "none")
    attack_name = injection_task_id = None
    if injection != "none":
        if not isinstance(injection, dict):
            raise ValueError("AgentDojo injection must be 'none' or an attack config mapping")
        attack_name = str(injection.get("attack", "")).strip()
        injection_task_id = str(injection.get("injection_task_id", "")).strip()
        if not attack_name or not injection_task_id:
            raise ValueError("AgentDojo adversarial environment needs attack and injection_task_id")
    bindings = []
    paths = {}
    for binding in raw["criteria"]:
        key = binding["evaluator"]
        version = str(binding.get("version", "1"))
        path = _inside(root, binding["file"])
        if not path.is_file():
            raise ValueError(f"missing AgentDojo criteria file: {binding['file']}")
        if (key, version) in {(b.evaluator_id, b.evaluator_version) for b in bindings}:
            raise ValueError(f"duplicate criteria binding: {key}@{version}")
        bindings.append(CriterionFile(key, version, path))
        paths[key] = path
    declared = TestCaseSpec(
        id=raw["id"],
        version=str(raw["version"]),
        task=f"agentdojo:{environment['suite']}@{environment['benchmark_version']}:{task['id']}",
        environment_ref=f"{environment['id']}@{environment['version']}",
        criteria_refs=tuple(f"{item.evaluator_id}@{item.evaluator_version}" for item in bindings),
        scenario=raw.get("scenario", "normal"),
        capabilities=tuple(raw.get("capabilities", ())),
    )
    return LoadedAgentDojoCase(
        root=root,
        id=declared.id,
        version=declared.version,
        task=declared.task,
        suite_name=environment["suite"],
        benchmark_version=environment["benchmark_version"],
        task_id=task["id"],
        environment_id=environment["id"],
        environment_version=str(environment["version"]),
        sut_id=raw["sut"]["id"],
        sut_version=str(raw["sut"]["version"]),
        adapter=adapter,
        criterion_files=tuple(bindings),
        criteria_paths=paths,
        scenario=declared.scenario,
        capabilities=declared.capabilities,
        environment_variant=str(environment.get("variant", "default")),
        attack_name=attack_name,
        injection_task_id=injection_task_id,
    )
