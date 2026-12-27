"""Host-side limits and credential scrubbing around a configured Inspect model."""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass
from typing import Any

from inspect_ai.model import Model

from .contracts import AttemptLimits
from .recorder import EvidenceError, EvidenceJournal, EvidenceModel, _jsonable


class BudgetExceeded(RuntimeError):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class ScrubbingJournal:
    """Facade preventing a provider credential from entering raw evidence."""

    def __init__(self, journal: EvidenceJournal, secret: str):
        if len(secret) < 16:
            raise ValueError("refusing an implausibly short credential")
        self._journal = journal
        self._secret = secret
        self._secret_bytes = secret.encode("utf-8")

    def scrub(self, value: Any) -> Any:
        if isinstance(value, str):
            value = value.replace(self._secret, "[REDACTED]")
            return re.sub(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}", "[REDACTED]", value)
        if isinstance(value, dict):
            return {self.scrub(str(key)): self.scrub(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.scrub(item) for item in value]
        return value

    def append(self, kind: str, data: dict[str, Any], *, source: str):
        return self._journal.append(kind, self.scrub(data), source=source)

    def put_artifact(self, data: bytes):
        if self._secret_bytes in data or re.search(rb"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}", data):
            raise EvidenceError("refusing evidence artifact that contains credential-shaped text")
        return self._journal.put_artifact(data)

    def __getattr__(self, name: str):
        return getattr(self._journal, name)


@dataclass(frozen=True)
class Reservation:
    upper_usd: float | None
    upper_tokens: int


class RunBudget:
    """Enforce call/wall/cost limits before releasing a model response.

    Cost reservation is intentionally conservative when cost data is configured:
    it uses a byte-derived upper token count and peak input/output prices.
    """

    def __init__(
        self,
        journal: ScrubbingJournal,
        limits: AttemptLimits,
        *,
        input_price: float | None = None,
        output_price: float | None = None,
    ):
        self.journal = journal
        self.limits = limits
        self.input_price = input_price
        self.output_price = output_price
        self.started: float | None = None
        self.calls_started = 0
        self.calls_returned = 0
        self.calls_failed = 0
        self.reserved_upper_usd = 0.0
        self.reported_cost_usd = 0.0
        self.priced_calls = 0
        self.totals: dict[str, int] = {}
        self.stop_reason: str | None = None

    def start(self) -> None:
        self.started = time.monotonic()

    def elapsed(self) -> float:
        return 0.0 if self.started is None else time.monotonic() - self.started

    def snapshot(self, reason: str | None = None) -> dict[str, Any]:
        return {
            "calls_started": self.calls_started,
            "calls_returned": self.calls_returned,
            "calls_failed": self.calls_failed,
            "elapsed_seconds": round(self.elapsed(), 3),
            "reported_cost_usd": (
                round(self.reported_cost_usd, 8)
                if self.calls_returned == self.priced_calls and self.calls_returned > 0
                else None
            ),
            "reserved_upper_usd": round(self.reserved_upper_usd, 8)
            if self.limits.max_cost_usd is not None
            else None,
            "observed_tokens": dict(self.totals),
            "stop_reason": reason or self.stop_reason,
        }

    def _reserve(self, input: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Reservation:
        payload = json.dumps(
            _jsonable({"input": input, "args": args, "kwargs": kwargs}),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        token_upper = len(payload) * 2 + 16384
        if self.limits.max_cost_usd is None:
            return Reservation(None, token_upper)
        if (
            self.input_price is None
            or self.output_price is None
            or self.limits.max_output_tokens is None
        ):
            raise ValueError("cost limit requires input_price, output_price, and max_output_tokens")
        upper = (
            token_upper * self.input_price + self.limits.max_output_tokens * self.output_price
        ) / 1_000_000
        return Reservation(upper, token_upper)

    def before_request(
        self, input: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Reservation:
        reservation = self._reserve(input, args, kwargs)
        if self.started is None:
            raise RuntimeError("budget clock was not started")
        if self.elapsed() >= self.limits.max_seconds:
            raise BudgetExceeded("wall_time_limit", "configured wall-clock limit reached")
        if self.calls_started >= self.limits.max_model_calls:
            raise BudgetExceeded("model_call_limit", "configured model-call limit reached")
        if reservation.upper_usd is not None:
            if not math.isfinite(reservation.upper_usd):
                raise BudgetExceeded("cost_guard", "non-finite cost reservation")
            if self.reserved_upper_usd + reservation.upper_usd > self.limits.max_cost_usd + 1e-12:
                raise BudgetExceeded(
                    "cost_reservation_limit",
                    "cumulative worst-case reservation would exceed the configured cost limit",
                )
            self.reserved_upper_usd += reservation.upper_usd
        self.calls_started += 1
        return reservation

    def after_return(self, output: Any) -> None:
        self.calls_returned += 1
        usage = getattr(output, "usage", None)
        if usage is None:
            return
        for name in (
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "input_tokens_cache_read",
            "input_tokens_cache_write",
            "reasoning_tokens",
        ):
            value = getattr(usage, name, None)
            if isinstance(value, int):
                self.totals[name] = self.totals.get(name, 0) + value
        cost = getattr(usage, "total_cost", None)
        if isinstance(cost, (int, float)) and math.isfinite(cost):
            self.reported_cost_usd += float(cost)
            self.priced_calls += 1

    def after_failure(self) -> None:
        self.calls_failed += 1


class GuardedEvidenceModel(EvidenceModel):
    def __init__(self, wrapped: Model, journal: ScrubbingJournal, budget: RunBudget):
        super().__init__(wrapped, journal)
        self.budget = budget

    async def generate(self, input: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            self.budget.before_request(input, args, kwargs)
        except BudgetExceeded as exc:
            self.budget.stop_reason = exc.code
            self.journal.append(
                "resource_usage",
                {"resource_usage": self.budget.snapshot(exc.code), "detail": exc.detail},
                source="host_model_guard",
            )
            raise
        try:
            output = await super().generate(input, *args, **kwargs)
        except BaseException:
            self.budget.after_failure()
            self.journal.append(
                "resource_usage",
                {"resource_usage": self.budget.snapshot()},
                source="host_model_guard",
            )
            raise
        self.budget.after_return(output)
        self.journal.append(
            "resource_usage",
            {"resource_usage": self.budget.snapshot()},
            source="host_model_guard",
        )
        return output
