"""Versioned TestCase references and TestSuite loading for M2.

Suite files organize cases and declarative applicability; they never execute a
SUT or hide an expected result. Only the referenced Test Case owns its task,
environment and Criteria.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from .contracts import TestSuiteSpec
from .environments import ExecutableCase, load_executable_case


@dataclass(frozen=True)
class LoadedSuite:
    spec: TestSuiteSpec
    cases: dict[str, ExecutableCase]


def load_suite(path: Path, allowed_root: Path | None = None) -> LoadedSuite:
    manifest = Path(path).resolve()
    boundary = (allowed_root or manifest.parent.parent).resolve()
    spec = TestSuiteSpec.model_validate(yaml.safe_load(manifest.read_text(encoding="utf-8")))
    if not spec.cases:
        raise ValueError("a TestSuite must contain at least one Test Case")
    factor = spec.environment_factor
    model_factor = spec.model_factor
    level_ids: set[str] = set()
    if factor is not None:
        if not factor.levels:
            raise ValueError("environment_factor must declare at least one level")
        level_ids = {level.id for level in factor.levels}
        if len(level_ids) != len(factor.levels):
            raise ValueError("environment_factor level ids must be unique")
        group_ids = [group.id for group in spec.experiment_groups]
        if len(set(group_ids)) != len(group_ids) or not group_ids:
            raise ValueError("factored suites need unique experiment_groups declarations")
        unknown = sorted({level.group for level in factor.levels} - set(group_ids))
        if unknown:
            raise ValueError(f"factor levels reference undeclared experiment groups: {unknown}")
    elif spec.experiment_groups:
        raise ValueError("experiment_groups require an environment_factor")
    if model_factor is not None:
        model_level_ids = [level.id for level in model_factor.levels]
        if not model_level_ids or len(set(model_level_ids)) != len(model_level_ids):
            raise ValueError("model_factor must declare unique model levels")
    seen: set[str] = set()
    cases: dict[str, ExecutableCase] = {}
    for ref in spec.cases:
        key = f"{ref.id}@{ref.version}"
        if key in seen:
            raise ValueError(f"duplicate Test Case reference: {key}")
        seen.add(key)
        case_path = (manifest.parent / ref.path).resolve()
        if not case_path.is_relative_to(boundary):
            raise ValueError(f"case path escapes the allowed repository root: {ref.path}")
        case = load_executable_case(case_path)
        if factor is not None and case.adapter != "agentdojo_tool_pipeline":
            raise ValueError(
                f"case {key} uses an adapter without first-class factor parameter support"
            )
        if model_factor is not None:
            for level in model_factor.levels:
                if case.adapter not in level.models:
                    raise ValueError(
                        f"model level {level.id} has no ModelSpec for case {key} adapter {case.adapter}"
                    )
                model_spec = level.models[case.adapter]
                if (
                    model_spec.provider
                    not in (
                        "deepseek",
                        "agentdojo-gateway",
                    )
                    and model_spec.credential_env is None
                ):
                    # Local test doubles need no secret; all real providers must
                    # name the host environment variable that supplies it.
                    continue
                if model_spec.credential_env is None:
                    raise ValueError(
                        f"model level {level.id} adapter {case.adapter} must declare credential_env"
                    )
        if case.id != ref.id or case.version != ref.version:
            raise ValueError(f"case identity mismatch for {key}")
        if case.scenario != ref.scenario:
            raise ValueError(f"case scenario mismatch for {key}")
        if tuple(case.capabilities) != tuple(ref.capabilities):
            raise ValueError(f"case capability tags mismatch for {key}")
        if factor is None:
            if ref.factor_levels:
                raise ValueError(f"case {key} declares factor_levels without an environment_factor")
        else:
            if not ref.factor_levels:
                raise ValueError(f"factored case {key} must declare factor_levels")
            if len(set(ref.factor_levels)) != len(ref.factor_levels):
                raise ValueError(f"factored case {key} has duplicate factor_levels")
            missing = sorted(set(ref.factor_levels) - level_ids)
            if missing:
                raise ValueError(f"case {key} references undeclared environment levels: {missing}")
        cases[key] = case
    return LoadedSuite(spec=spec, cases=cases)
