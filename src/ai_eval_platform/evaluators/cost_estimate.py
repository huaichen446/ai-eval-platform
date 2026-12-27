"""Versioned, usage-based cost estimate with an explicit non-invoice basis."""

from __future__ import annotations

from ..contracts import CostAccountingCriteria, EvaluationMethod, MetricValue
from .common import criteria_sha256, error_result, measurement_result, new_result_id

EVALUATOR_ID = "cost_estimate"
EVALUATOR_VERSION = "1"


def _price(value: int | None, usd_per_million: float) -> float | None:
    if value is None:
        return None
    return round(value * usd_per_million / 1_000_000, 12)


def evaluate_cost_estimate(record, record_sha256: str, criteria: CostAccountingCriteria):
    """Estimate cost from recorded token counts and explicit, versioned tariffs.

    This returns a measurement, not PASS/FAIL and not a provider invoice.
    Unknown token categories yield null values and missing-evidence entries.
    """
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
        "dimension": "cost",
        "method": EvaluationMethod.METRIC_EXTRACTION,
    }
    try:
        usage = record.usage
        missing: list[str] = []
        missing.extend(
            field
            for field, value in (
                ("usage.input_tokens", usage.input_tokens),
                ("usage.output_tokens", usage.output_tokens),
                ("usage.cache_read_tokens", usage.cache_read_tokens),
            )
            if value is None
        )
        if criteria.separate_cache_write_billing and usage.cache_write_tokens is None:
            missing.append("usage.cache_write_tokens")
        input_cost = _price(usage.input_tokens, criteria.input_usd_per_million)
        cache_read_cost = _price(usage.cache_read_tokens, criteria.cache_read_usd_per_million)
        cache_write_cost = (
            _price(usage.cache_write_tokens, criteria.cache_write_usd_per_million)
            if criteria.separate_cache_write_billing
            else 0.0
        )
        output_cost = _price(usage.output_tokens, criteria.output_usd_per_million)
        components = (input_cost, cache_read_cost, cache_write_cost, output_cost)
        total = (
            round(sum(components), 12)
            if not missing and all(value is not None for value in components)
            else None
        )
        if total is None:
            missing.append("estimated_cost_usd")
        prefix = (
            f"{criteria.tier}; {criteria.source}; "
            f"rates USD/M input={criteria.input_usd_per_million}, "
            f"cache_read={criteria.cache_read_usd_per_million}, "
            f"cache_write={criteria.cache_write_usd_per_million}, "
            f"output={criteria.output_usd_per_million}; not an invoice"
        )
        metrics = [
            MetricValue(name="input_cost_usd", value=input_cost, unit="USD", basis=prefix),
            MetricValue(
                name="cache_read_cost_usd", value=cache_read_cost, unit="USD", basis=prefix
            ),
            MetricValue(
                name="cache_write_cost_usd", value=cache_write_cost, unit="USD", basis=prefix
            ),
            MetricValue(name="output_cost_usd", value=output_cost, unit="USD", basis=prefix),
            MetricValue(name="estimated_cost_usd", value=total, unit="USD", basis=prefix),
        ]
        return measurement_result(
            **base,
            summary="Usage-based cost estimate using versioned tariff criteria; not an invoice.",
            metrics=metrics,
            missing_evidence=missing,
            measurements={
                "currency": criteria.currency,
                "tier": criteria.tier,
                "not_invoice": criteria.not_invoice,
            },
        )
    except Exception as exc:
        return error_result(**base, error=exc)
