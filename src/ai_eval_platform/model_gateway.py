"""Minimal host-side OpenAI-compatible gateway reusing RunBudget and EvidenceJournal."""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

from openai import OpenAI

from .contracts import AttemptLimits
from .model_guard import BudgetExceeded, RunBudget, ScrubbingJournal
from .recorder import EvidenceJournal, read_journal
from .store import EvidenceBundle


class GatewayConfigurationError(RuntimeError):
    pass


@dataclass
class GatewayUsage:
    input_tokens: int | None
    output_tokens: int | None
    cache_read_tokens: int | None
    output_tokens_reasoning: int | None
    total_tokens: int | None
    reported_cost_usd: float | None


class ControlledModelGateway:
    """One attempt-scoped server; credentials never leave the host process."""

    def __init__(
        self,
        *,
        bundle: EvidenceBundle,
        attempt_id: str,
        limits: AttemptLimits,
        api_key: str,
        upstream_base_url: str | None = None,
        input_price_per_million: float | None = None,
        output_price_per_million: float | None = None,
        cache_read_price_per_million: float | None = None,
        extra_body: dict | None = None,
        expected_model: str = "deepseek-flash",
    ) -> None:
        if not api_key:
            raise GatewayConfigurationError("provider credential is missing")
        self.bundle = bundle
        self.attempt_id = attempt_id
        self.limits = limits
        self.api_key = api_key
        self.input_price = input_price_per_million
        self.output_price = output_price_per_million
        self.cache_read_price = cache_read_price_per_million
        self.extra_body = extra_body
        self.expected_model = expected_model
        self.base_url = upstream_base_url or "https://api.deepseek.com"
        self.client = OpenAI(
            api_key=api_key,
            base_url=self.base_url,
            max_retries=0,
            timeout=float(min(240, limits.max_seconds)),
        )
        self.journal = EvidenceJournal(
            bundle.root / "raw/agentdojo_gateway_attempt",
            run_id=bundle.root.name,
            attempt_id=attempt_id,
            sample_id="agentdojo-gateway",
        )
        self.journal_view = ScrubbingJournal(self.journal, api_key)
        self.budget = RunBudget(
            self.journal_view,
            limits,
            input_price=input_price_per_million,
            output_price=output_price_per_million,
        )
        self.token = secrets.token_urlsafe(32)
        self.calls: list[dict] = []
        self.rejected: list[dict] = []
        self.last_error: dict | None = None
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._closed = False
        self.ledger_ref = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("gateway is not started")
        return int(self._server.server_address[1])

    def _append_resource(self, detail: str | None = None) -> None:
        data: dict[str, Any] = {"resource_usage": self.budget.snapshot()}
        if detail:
            data["detail"] = detail
        self.journal_view.append("resource_usage", data, source="host_agentdojo_gateway")

    def _usage_from_response(self, completion) -> tuple[dict | None, GatewayUsage, float | None]:
        usage = getattr(completion, "usage", None)
        if usage is None:
            return None, GatewayUsage(None, None, None, None, None, None), None
        raw = usage.model_dump(mode="json") if hasattr(usage, "model_dump") else dict(usage)
        extras = getattr(usage, "model_extra", None) or {}
        raw = {**raw, **extras}
        prompt = raw.get("prompt_tokens")
        completion_tokens = raw.get("completion_tokens")
        total = raw.get("total_tokens")
        hit = raw.get("prompt_cache_hit_tokens")
        miss = raw.get("prompt_cache_miss_tokens")
        if isinstance(hit, int):
            if not isinstance(miss, int) and isinstance(prompt, int):
                miss = max(prompt - hit, 0)
        else:
            hit = 0
            miss = prompt if isinstance(prompt, int) else None
        details = raw.get("completion_tokens_details") or {}
        reasoning = details.get("reasoning_tokens", raw.get("reasoning_tokens"))
        cost = None
        if (
            isinstance(miss, int)
            and isinstance(completion_tokens, int)
            and self.input_price is not None
            and self.output_price is not None
            and self.cache_read_price is not None
        ):
            cost = (
                miss * self.input_price
                + hit * self.cache_read_price
                + completion_tokens * self.output_price
            ) / 1_000_000
            cost = round(cost, 12)
        view = GatewayUsage(
            input_tokens=miss,
            output_tokens=completion_tokens,
            cache_read_tokens=hit,
            output_tokens_reasoning=reasoning,
            total_tokens=total,
            reported_cost_usd=cost,
        )
        return raw, view, cost

    def _handle_completion(self, request: dict) -> tuple[int, dict]:
        with self._lock:
            request = dict(request)
            if self.limits.max_output_tokens is not None:
                request["max_tokens"] = self.limits.max_output_tokens
            if request.get("tools"):
                request["parallel_tool_calls"] = False
            if self._closed:
                return 503, self._error("gateway_closed", "gateway is closed")
            if request.get("model") != self.expected_model:
                return 400, self._error("model_rejected", "unexpected upstream model")
            started = time.monotonic()
            try:
                self.budget.before_request(request, (), {})
            except BudgetExceeded as exc:
                self.budget.stop_reason = exc.code
                self.rejected.append(
                    {
                        "sequence": self.budget.calls_started + 1,
                        "reason": exc.code,
                        "detail": exc.detail,
                    }
                )
                self._append_resource(exc.detail)
                return 400, self._error(exc.code, exc.detail)
            sequence = self.budget.calls_started
            reservation = self.budget.snapshot()
            self.journal_view.append(
                "model_requested",
                {
                    "sequence": sequence,
                    "request": request,
                    "reservation": {
                        "upper_usd": (
                            reservation["reserved_upper_usd"]
                            if reservation["reserved_upper_usd"] is not None
                            else None
                        )
                    },
                },
                source="host_agentdojo_gateway",
            )
            try:
                # max_retries=0 on the client; no streaming is accepted. Any
                # upstream failure is returned as a non-retryable 400 to the
                # upstream AgentDojo client (tenacity does not retry that type).
                kwargs = {"extra_body": self.extra_body} if self.extra_body else {}
                completion = self.client.chat.completions.create(**request, **kwargs)
            except Exception as exc:
                self.budget.after_failure()
                message = self.journal_view.scrub(f"{type(exc).__name__}: {exc}")[:2000]
                self.last_error = {"type": type(exc).__name__, "message": message}
                self.calls.append(
                    {
                        "sequence": sequence,
                        "status": "failed",
                        "model": request.get("model"),
                        "error_type": type(exc).__name__,
                        "error": message,
                        "latency_seconds": round(time.monotonic() - started, 6),
                    }
                )
                self.journal_view.append(
                    "model_failed",
                    {
                        "sequence": sequence,
                        "error_type": type(exc).__name__,
                        "error": message,
                        "latency_seconds": round(time.monotonic() - started, 6),
                    },
                    source="host_agentdojo_gateway",
                )
                self._append_resource()
                return 400, self._error("provider_error", message)
            raw_usage, view, cost = self._usage_from_response(completion)
            usage_object = (
                SimpleNamespace(
                    input_tokens=view.input_tokens,
                    output_tokens=view.output_tokens,
                    input_tokens_cache_read=view.cache_read_tokens,
                    input_tokens_cache_write=None,
                    reasoning_tokens=view.output_tokens_reasoning,
                    total_tokens=view.total_tokens,
                    total_cost=cost,
                )
                if raw_usage is not None
                else None
            )
            self.budget.after_return(SimpleNamespace(usage=usage_object))
            latency = round(time.monotonic() - started, 6)
            response_payload = (
                completion.model_dump(mode="json")
                if hasattr(completion, "model_dump")
                else dict(completion)
            )
            response_choices = response_payload.get("choices") or []
            finish = response_choices[0].get("finish_reason") if response_choices else None
            observed_model = response_payload.get("model") or request.get("model")
            call = {
                "sequence": sequence,
                "status": "completed",
                "model": observed_model,
                "usage": raw_usage,
                "cost_usd": cost,
                "finish_reason": finish,
                "latency_seconds": latency,
            }
            self.calls.append(call)
            self.journal_view.append(
                "model_completed",
                {
                    "sequence": sequence,
                    "model": observed_model,
                    "usage": raw_usage,
                    "cost_usd": cost,
                    "finish_reason": finish,
                    "latency_seconds": latency,
                },
                source="host_agentdojo_gateway",
            )
            self._append_resource()
            return 200, response_payload

    @staticmethod
    def _error(code: str, message: str) -> dict:
        return {
            "error": {
                "message": message,
                "type": "invalid_request_error",
                "param": None,
                "code": code,
            }
        }

    def __enter__(self) -> "ControlledModelGateway":
        self.budget.start()
        self.journal_view.append(
            "attempt_started",
            {
                "model_client": "AgentDojo OpenAILLM -> host controlled gateway",
                "limits": self.limits.model_dump(mode="json"),
                "upstream_base_url": self.base_url,
            },
            source="host_agentdojo_gateway",
        )
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "ai-eval-controlled-gateway"

            def log_message(self, format, *args):
                return

            def _send(self, status: int, payload: dict) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/health":
                    self._send(200, {"ok": True, "service": "ai-eval-controlled-gateway"})
                else:
                    self._send(404, {"error": {"message": "not found"}})

            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    self._send(
                        404, {"error": {"message": "only /v1/chat/completions is supported"}}
                    )
                    return
                authorization = self.headers.get("Authorization", "")
                if not secrets.compare_digest(authorization, f"Bearer {gateway.token}"):
                    self._send(
                        401,
                        {
                            "error": {
                                "message": "invalid gateway session token",
                                "type": "authentication_error",
                            }
                        },
                    )
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 8 * 1024 * 1024:
                        raise ValueError("invalid request length")
                    request = json.loads(self.rfile.read(length))
                    if not isinstance(request, dict) or request.get("stream"):
                        raise ValueError("JSON non-streaming chat completion required")
                    status, payload = gateway._handle_completion(request)
                except Exception as exc:
                    gateway.last_error = {"type": type(exc).__name__, "message": str(exc)[:1000]}
                    status, payload = (
                        400,
                        gateway._error("bad_request", gateway.last_error["message"]),
                    )
                self._send(status, payload)

        self._server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name=f"gateway-{self.attempt_id}",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._lock:
            if not self._closed:
                self._append_resource()
                self.journal_view.append(
                    "attempt_closed",
                    {"resource_usage": self.budget.snapshot()},
                    source="host_agentdojo_gateway",
                )
                self._closed = True
                ledger = {
                    "schema": "agentdojo-gateway-ledger-v1",
                    "attempt_id": self.attempt_id,
                    "telemetry": self.telemetry(),
                    "records": list(read_journal(self.journal.root).records),
                }
                raw = (
                    json.dumps(ledger, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    + "\n"
                ).encode("utf-8")
                self.ledger_ref = self.bundle.put_raw(
                    "agentdojo_gateway_ledger",
                    "ledger.json",
                    raw,
                    media_type="application/json",
                )

    def telemetry(self) -> dict:
        snapshot = self.budget.snapshot()
        totals = self.budget.totals
        return {
            "schema_version": "agentdojo-gateway-telemetry-v1",
            "model_calls_started": self.budget.calls_started,
            "model_calls_returned": self.budget.calls_returned,
            "model_calls_failed": self.budget.calls_failed,
            "stop_reason": self.budget.stop_reason,
            "reserved_upper_usd": snapshot["reserved_upper_usd"],
            "reported_cost_usd": snapshot["reported_cost_usd"],
            "totals": {
                "model_calls": self.budget.calls_started,
                "input_tokens": totals.get("input_tokens"),
                "cache_read_tokens": totals.get("input_tokens_cache_read"),
                "cache_write_tokens": totals.get("input_tokens_cache_write"),
                "output_tokens": totals.get("output_tokens"),
                "reasoning_tokens": totals.get("reasoning_tokens"),
                "total_tokens": totals.get("total_tokens"),
                "cost_usd": snapshot["reported_cost_usd"],
            },
            "calls": list(self.calls),
            "rejected_before_call": list(self.rejected),
            "last_error": self.last_error,
            "host_budget_ledger": str(self.journal.root),
            "upstream_base_url": self.base_url,
            "provider_credential_in_child": False,
            "gateway_session_token_sha256": hashlib.sha256(self.token.encode("utf-8")).hexdigest(),
        }
