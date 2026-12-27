"""Measurement-only efficiency observations derived from an ExecutionRecord."""

from __future__ import annotations

from ..contracts import (
    EvaluationMethod,
    MetricValue,
    UsageMetricsCriteria,
)
from .common import criteria_sha256, error_result, measurement_result, new_result_id

EVALUATOR_ID = "usage_metrics"
EVALUATOR_VERSION = "1"


def evaluate_usage_metrics(record, record_sha256: str, criteria: UsageMetricsCriteria):
    result_id = new_result_id(EVALUATOR_ID)
    base = {
        "result_id": result_id,
        "record_id": record.record_id,
        "record_sha256": record_sha256,
        "evaluator_id": EVALUATOR_ID,
        "evaluator_version": EVALUATOR_VERSION,
        "criteria_id": criteria.id,
        "criteria_version": criteria.version,
        "criteria_sha256": criteria_sha256(criteria),
        "dimension": criteria.dimension,
        "method": EvaluationMethod.METRIC_EXTRACTION,
    }
    try:
        usage = record.usage
        missing: list[str] = []
        metrics: list[MetricValue] = []

        def add(name: str, value, unit: str, basis: str) -> None:
            metrics.append(MetricValue(name=name, value=value, unit=unit, basis=basis))
            if value is None:
                missing.append(f"usage.{name}")

        add(
            "model_calls",
            usage.model_calls,
            "calls",
            "ExecutionRecord.usage.model_calls as recorded by host runner",
        )
        add(
            "input_tokens_non_cached",
            usage.input_tokens,
            "tokens",
            "provider usage normalized by Inspect; non-cached input only",
        )
        add(
            "output_tokens",
            usage.output_tokens,
            "tokens",
            "provider usage normalized by Inspect; includes reasoning tokens when reported",
        )
        add(
            "cache_read_tokens",
            usage.cache_read_tokens,
            "tokens",
            "provider-reported prompt cache read tokens",
        )
        add(
            "reasoning_tokens",
            usage.reasoning_tokens,
            "tokens",
            "provider-reported reasoning tokens",
        )
        add("total_tokens", usage.total_tokens, "tokens", "provider-reported total token usage")
        add(
            "recorded_cost_usd",
            usage.cost_usd,
            "USD",
            "ExecutionRecord.usage.cost_usd as recorded; instrumentation-defined estimate, not an invoice",
        )
        if record.started_at is not None and record.completed_at is not None:
            elapsed = round((record.completed_at - record.started_at).total_seconds(), 6)
        else:
            elapsed = None
        add(
            "execution_elapsed_seconds",
            elapsed,
            "seconds",
            "completed_at minus started_at of the recorded sample; wall-clock duration, not billed compute time",
        )
        coverage = {item.category: item.status.value for item in record.completeness}
        proposals = (
            len(record.tool_proposals) if coverage.get("host_model_boundary") == "present" else None
        )
        add(
            "observed_tool_proposals",
            proposals,
            "calls",
            "count of host-observed model tool proposals when model-boundary coverage is present",
        )
        return measurement_result(
            **base,
            summary="Measurement-only resource observations; no PASS/FAIL threshold was declared.",
            metrics=metrics,
            missing_evidence=missing,
        )
    except Exception as exc:
        return error_result(**base, error=exc)
