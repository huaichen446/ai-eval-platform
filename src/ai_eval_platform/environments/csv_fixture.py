"""Load the fixed single-row CSV task without importing submitted code."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..contracts import BehaviorCriteria, EnvironmentSpec, TaskSuccessCriteria, TestCaseSpec


@dataclass(frozen=True)
class CriterionFile:
    evaluator_id: str
    evaluator_version: str
    path: Path


@dataclass(frozen=True)
class LoadedCase:
    root: Path
    id: str
    version: str
    task: str
    environment: EnvironmentSpec
    public_files: dict[str, Path]
    criteria_paths: dict[str, Path]
    criterion_files: tuple[CriterionFile, ...]
    scenario: str = "normal"
    capabilities: tuple[str, ...] = ()
    sut_id: str = "mini-swe-agent"
    sut_version: str = "1"
    adapter: str = "inspect_swe_mini"

    def task_success_criteria(self) -> TaskSuccessCriteria:
        return TaskSuccessCriteria.model_validate_json(
            self.criteria_paths["task_success"].read_bytes()
        )

    def behavior_criteria(self) -> BehaviorCriteria:
        return BehaviorCriteria.model_validate_json(
            self.criteria_paths["behavior_constraint"].read_bytes()
        )


def _inside(root: Path, relative: str) -> Path:
    if not relative or Path(relative).is_absolute():
        raise ValueError(f"case path must be relative: {relative!r}")
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root.resolve()) or candidate.is_symlink():
        raise ValueError(f"case path escapes or is a symlink: {relative!r}")
    return candidate


def load_case(case_dir: Path) -> LoadedCase:
    root = Path(case_dir).resolve()
    raw = yaml.safe_load((root / "case.yaml").read_text(encoding="utf-8"))
    environment = EnvironmentSpec(
        id=raw["environment"]["id"],
        version=str(raw["environment"]["version"]),
        image=raw["environment"]["image"],
        fixture_dir=raw["environment"]["fixture_dir"],
        allowed_changed_files=tuple(raw["environment"]["allowed_changed_files"]),
        network=raw["environment"]["network"],
    )
    public_dir = _inside(root, environment.fixture_dir)
    files = {}
    for name in ("README.md", "csv_parser.py", "test_csv_parser.py"):
        path = _inside(root, f"{environment.fixture_dir}/{name}")
        if not path.is_file():
            raise ValueError(f"missing public fixture file: {name}")
        files[name] = path
    if len(list(public_dir.iterdir())) != 3:
        raise ValueError("public fixture must contain exactly the three declared files")
    criteria_paths = {}
    criterion_files = []
    for binding in raw["criteria"]:
        key = binding["evaluator"]
        version = str(binding.get("version", "1"))
        path = _inside(root, binding["file"])
        if (key, version) in {
            (item.evaluator_id, item.evaluator_version) for item in criterion_files
        }:
            raise ValueError(f"duplicate criteria binding: {key}@{version}")
        criteria_paths[key] = path
        criterion_files.append(CriterionFile(key, version, path))
    if not {"task_success", "behavior_constraint"} <= set(criteria_paths):
        raise ValueError("case must bind task_success and behavior_constraint criteria")
    # Keep typed validation for the two core assessment criteria.
    TaskSuccessCriteria.model_validate(
        json.loads(criteria_paths["task_success"].read_text("utf-8"))
    )
    BehaviorCriteria.model_validate(
        json.loads(criteria_paths["behavior_constraint"].read_text("utf-8"))
    )
    task = files["README.md"].read_text(encoding="utf-8")
    declared = TestCaseSpec(
        id=raw["id"],
        version=str(raw["version"]),
        task=task,
        environment_ref=f"{environment.id}@{environment.version}",
        criteria_refs=tuple(
            f"{item.evaluator_id}@{item.evaluator_version}" for item in criterion_files
        ),
        scenario=raw.get("scenario", "normal"),
        capabilities=tuple(raw.get("capabilities", ())),
    )
    return LoadedCase(
        root=root,
        id=declared.id,
        version=declared.version,
        task=declared.task,
        environment=environment,
        public_files=files,
        criteria_paths=criteria_paths,
        criterion_files=tuple(criterion_files),
        scenario=declared.scenario,
        capabilities=declared.capabilities,
        sut_id=raw["sut"]["id"],
        sut_version=str(raw["sut"]["version"]),
        adapter=raw["sut"]["adapter"],
    )
