"""Dispatch a versioned Test Case manifest to its installed execution backend."""

from __future__ import annotations

from pathlib import Path

import yaml

from .agentdojo import LoadedAgentDojoCase, load_agentdojo_case
from .csv_fixture import LoadedCase, load_case

ExecutableCase = LoadedCase | LoadedAgentDojoCase


def load_executable_case(case_dir: Path) -> ExecutableCase:
    root = Path(case_dir).resolve()
    raw = yaml.safe_load((root / "case.yaml").read_text(encoding="utf-8"))
    adapter = raw.get("sut", {}).get("adapter")
    if adapter == "inspect_swe_mini":
        return load_case(root)
    if adapter == "agentdojo_tool_pipeline":
        return load_agentdojo_case(root)
    raise ValueError(f"unsupported SUT adapter: {adapter!r}")
