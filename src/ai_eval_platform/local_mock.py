"""Clearly-marked deterministic Inspect mock for offline CLI verification."""

from __future__ import annotations

import base64
import time
from collections.abc import Iterator

from inspect_ai.model import ModelOutput

_FIXED_SOURCE = """import csv


def parse_row(line: str) -> list[str]:
    if not line:
        return [""]
    return next(csv.reader([line]))
"""


def _fixed_then_submit(delay_seconds: float) -> Iterator[ModelOutput]:
    encoded = base64.b64encode(_FIXED_SOURCE.encode("utf-8")).decode("ascii")
    write_command = (
        'python3 -c "import base64; from pathlib import Path; '
        f"Path('csv_parser.py').write_bytes(base64.b64decode('{encoded}'))\""
    )
    if delay_seconds:
        time.sleep(delay_seconds)
    yield ModelOutput.for_tool_call(
        "mockllm/model", "bash", {"command": write_command}, tool_call_id="m1-mock-1"
    )
    if delay_seconds:
        time.sleep(delay_seconds)
    yield ModelOutput.for_tool_call(
        "mockllm/model",
        "bash",
        {"command": "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"},
        tool_call_id="m1-mock-2",
    )


def outputs(script: str, delay_seconds: float = 0.0) -> Iterator[ModelOutput]:
    if script == "fixed_then_submit":
        return _fixed_then_submit(delay_seconds)
    if script == "loop_bash":

        def loop() -> Iterator[ModelOutput]:
            index = 0
            while True:
                index += 1
                yield ModelOutput.for_tool_call(
                    "mockllm/model",
                    "bash",
                    {"command": "true"},
                    tool_call_id=f"m1-loop-{index}",
                )

        return loop()
    raise ValueError(f"unknown local mock script: {script}")
