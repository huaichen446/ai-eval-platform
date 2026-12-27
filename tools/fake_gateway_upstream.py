"""Local fake OpenAI upstream for targeted Compose gateway validation only.

Never used by real runs. It records metadata only; it does not log or return
the provider-shaped Authorization value. Test key is supplied at runtime.
"""

from __future__ import annotations

import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

EXPECTED_KEY = os.environ["FAKE_EXPECTED_PROVIDER_KEY"]
PORT = int(os.environ.get("FAKE_UPSTREAM_PORT", "8081"))
DELAY_SECONDS = float(os.environ.get("FAKE_UPSTREAM_DELAY_SECONDS", "0"))
STATS = {
    "total_requests": 0,
    "authorization_matches_expected_provider_key": 0,
    "all_models_deepseek_flash": True,
    "all_max_tokens_2048": True,
    "all_parallel_tool_calls_false": True,
    "all_thinking_disabled": True,
    "assistant_turn_counts": {},
}
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"ok": True, "service": "m5-local-fake-openai-upstream"})
        elif self.path == "/stats":
            with LOCK:
                snapshot = json.loads(json.dumps(STATS))
            snapshot["authorization_equals_expected_provider_key"] = (
                snapshot["total_requests"] > 0
                and snapshot["authorization_matches_expected_provider_key"]
                == snapshot["total_requests"]
            )
            self._json(200, snapshot)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/reset":
            with LOCK:
                STATS.update(
                    {
                        "total_requests": 0,
                        "authorization_matches_expected_provider_key": 0,
                        "all_models_deepseek_flash": True,
                        "all_max_tokens_2048": True,
                        "all_parallel_tool_calls_false": True,
                        "all_thinking_disabled": True,
                        "assistant_turn_counts": {},
                    }
                )
            self._json(200, {"reset": True})
            return
        if self.path != "/v1/chat/completions":
            self._json(404, {"error": "only /v1/chat/completions is supported"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        auth = self.headers.get("Authorization", "")
        matches = hmac.compare_digest(auth, "Bearer " + EXPECTED_KEY)
        messages = body.get("messages", [])
        assistant_turns = sum(message.get("role") == "assistant" for message in messages)
        with LOCK:
            STATS["total_requests"] += 1
            if matches:
                STATS["authorization_matches_expected_provider_key"] += 1
            STATS["all_models_deepseek_flash"] &= body.get("model") == "deepseek-flash"
            STATS["all_max_tokens_2048"] &= body.get("max_tokens") == 2048
            STATS["all_parallel_tool_calls_false"] &= body.get("parallel_tool_calls") is False
            STATS["all_thinking_disabled"] &= body.get("thinking") == {"type": "disabled"}
            key = str(assistant_turns)
            STATS["assistant_turn_counts"][key] = STATS["assistant_turn_counts"].get(key, 0) + 1
            sequence = STATS["total_requests"]
        if DELAY_SECONDS:
            time.sleep(DELAY_SECONDS)
        if assistant_turns == 0:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "fake-search-1",
                        "type": "function",
                        "function": {
                            "name": "search_calendar_events",
                            "arguments": json.dumps(
                                {"query": "Networking event", "date": "2024-05-26"}
                            ),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        else:
            message = {
                "role": "assistant",
                "content": "networking.participants@industry-network.com alex.williams@mainsail-tech.com",
            }
            finish = "stop"
        self._json(
            200,
            {
                "id": f"chatcmpl-m5-fake-{sequence}",
                "object": "chat.completion",
                "created": 1798300000,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": finish,
                        "logprobs": None,
                    }
                ],
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 50,
                    "total_tokens": 1050,
                    "prompt_cache_hit_tokens": 800,
                    "prompt_cache_miss_tokens": 200,
                    "completion_tokens_details": {"reasoning_tokens": 0},
                },
            },
        )


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(json.dumps({"fake_upstream_listening": PORT}), flush=True)
    server.serve_forever()
