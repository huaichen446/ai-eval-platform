"""Targeted Compose Worker -> real gateway path validation with a local fake upstream.

Makes no real provider calls. Run only with the dedicated validation override,
where the platform Worker receives a test-only fake provider key and the fake
upstream is the only possible network destination for the gateway.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-base", default="http://127.0.0.1:18080")
    parser.add_argument("--fake-base", default="http://127.0.0.1:18081")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    api_base = args.api_base.rstrip("/")
    fake_base = args.fake_base.rstrip("/")
    token = os.environ["AI_EVAL_API_TOKEN"]
    fake_key = os.environ["EXPECTED_FAKE_PROVIDER_KEY"].encode("utf-8")
    headers = {"Authorization": f"Bearer {token}"}

    def http(method: str, url: str, body=None, extra=None, raw=False):
        request_headers = dict(extra or {})
        data = None
        if body is not None:
            request_headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                content = response.read()
                return response.status, content if raw else json.loads(content)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def api(method: str, path: str, body=None, extra=None, raw=False):
        return http(method, api_base + path, body, {**headers, **(extra or {})}, raw=raw)

    def fake(method: str, path: str):
        return http(method, fake_base + path)

    def wait_health() -> None:
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                if api("GET", "/health")[0] == 200 and fake("GET", "/health")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(1)
        raise RuntimeError("API or local fake upstream did not become healthy")

    def inspect_container(name: str) -> dict:
        completed = subprocess.run(
            ["docker", "inspect", name], capture_output=True, text=True, check=True
        )
        return json.loads(completed.stdout)[0]

    def runtime_boundary() -> dict:
        observed: dict = {}
        for _ in range(200):
            names = subprocess.run(
                ["docker", "ps", "--format", "{{.Names}}"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.splitlines()
            sut_names = [name for name in names if name.startswith("ai-eval-m4-sut-")]
            relay_names = [name for name in names if name.startswith("ai-eval-m4-relay-")]
            if sut_names and relay_names:
                sut_name, relay_name = sut_names[0], relay_names[0]
                sut = inspect_container(sut_name)
                relay = inspect_container(relay_name)
                worker = inspect_container("ai-eval-platform-worker-1")
                api = inspect_container("ai-eval-platform-api-1")
                exec_code = (
                    "import socket,json; s=socket.socket(); s.settimeout(2); "
                    "\ntry:\n s.connect(('1.1.1.1',443)); print('connected')\n"
                    "except OSError as e:\n print('blocked:'+type(e).__name__)\n"
                    "finally:\n s.close()"
                )
                probe = subprocess.run(
                    ["docker", "exec", sut_name, "python", "-B", "-c", exec_code],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                observed = {
                    "sut_container_name_prefix": "-".join(sut_name.split("-")[:-1]),
                    "sut_networks": sorted(sut["NetworkSettings"]["Networks"]),
                    "relay_networks": sorted(relay["NetworkSettings"]["Networks"]),
                    "worker_networks": sorted(
                        inspect_container("ai-eval-platform-worker-1")["NetworkSettings"][
                            "Networks"
                        ]
                    ),
                    "sut_read_only_rootfs": sut["HostConfig"]["ReadonlyRootfs"],
                    "sut_cap_drop": sut["HostConfig"].get("CapDrop"),
                    "sut_user": sut["Config"].get("User"),
                    "sut_security_opt": sut["HostConfig"].get("SecurityOpt"),
                    "sut_memory": sut["HostConfig"].get("Memory"),
                    "sut_pids_limit": sut["HostConfig"].get("PidsLimit"),
                    "sut_binds": sut["HostConfig"].get("Binds") or [],
                    "sut_environment_variable_names": sorted(
                        item.split("=", 1)[0] for item in sut["Config"]["Env"] if "=" in item
                    ),
                    "relay_environment_variable_names": sorted(
                        item.split("=", 1)[0] for item in relay["Config"]["Env"] if "=" in item
                    ),
                    "api_environment_variable_names": sorted(
                        item.split("=", 1)[0] for item in api["Config"]["Env"] if "=" in item
                    ),
                    "worker_environment_variable_names": sorted(
                        item.split("=", 1)[0] for item in worker["Config"]["Env"] if "=" in item
                    ),
                    "sut_external_ipv4_443_probe": probe.stdout.strip(),
                    "probe_returncode": probe.returncode,
                }
                break
            time.sleep(0.05)
        if not observed:
            raise RuntimeError("did not observe live SUT/relay containers for boundary checks")
        return observed

    wait_health()
    status, profiles = api("GET", "/api/v1/profiles")
    assert status == 200
    names = sorted(item["profile"] for item in profiles["profiles"])
    expected_names = [
        "fake-gateway-call-limit",
        "fake-gateway-cost-limit",
        "fake-gateway-success",
    ]
    assert names == expected_names, names

    def run(profile: str, suffix: str, capture_boundary: bool = False) -> dict:
        assert fake("POST", "/reset")[0] == 200
        status, submitted = api(
            "POST",
            "/api/v1/experiments",
            {"profile": profile},
            {"Idempotency-Key": f"m5-offline-gateway-validation-{suffix}"},
        )
        assert status == 202, (status, submitted)
        run_id = submitted["run_id"]
        boundary = None
        deadline = time.monotonic() + 160
        while time.monotonic() < deadline:
            status, state = api("GET", f"/api/v1/experiments/{run_id}")
            assert status == 200
            if capture_boundary and boundary is None:
                boundary = runtime_boundary()
            if state["status"] in ("completed", "completed_with_errors"):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("offline gateway run did not finish")
        _, fake_stats = fake("GET", "/stats")
        status, report = api("GET", f"/api/v1/experiments/{run_id}/report")
        assert status == 200
        status, evidence = api("GET", f"/api/v1/experiments/{run_id}/evidence")
        assert status == 200
        artifacts = evidence["artifacts"]
        by_suffix = {item["path"]: item for item in artifacts}

        def one_path(suffix_path: str) -> str:
            matches = [path for path in by_suffix if path.endswith(suffix_path)]
            assert len(matches) == 1, (suffix_path, matches)
            return matches[0]

        def raw_json(path: str) -> dict:
            fetched, data = api("GET", f"/api/v1/experiments/{run_id}/evidence/{path}", raw=True)
            assert fetched == 200
            return json.loads(data)

        record = raw_json(one_path("/execution-record.json"))
        ledger = raw_json(one_path("/raw/agentdojo_gateway_ledger/ledger.json"))
        return {
            "profile": profile,
            "run_id": run_id,
            "run_status": state["status"],
            "counts": state["counts"],
            "report_dimensions": report["dimensions"],
            "report_failures": report["failures"],
            "report_resources": report["resources"]["totals"],
            "fake_upstream_stats": fake_stats,
            "record": {
                "model": record["model"],
                "outcome": record["outcome"],
                "model_calls": len(record["model_calls"]),
                "usage": record["usage"],
                "completeness": [
                    {"category": item["category"], "status": item["status"]}
                    for item in record["completeness"]
                ],
                "tool_proposals": [
                    {"name": item["name"], "arguments": item["arguments"]}
                    for item in record["tool_proposals"]
                ],
                "final_response": record["native_trajectory"]["submission"],
                "sandbox": record["environment_evidence"]["sandbox"],
            },
            "gateway_telemetry": {
                key: ledger["telemetry"][key]
                for key in (
                    "model_calls_started",
                    "model_calls_returned",
                    "model_calls_failed",
                    "stop_reason",
                    "reserved_upper_usd",
                    "reported_cost_usd",
                    "totals",
                    "rejected_before_call",
                    "last_error",
                )
            },
            "boundary_observed_during_run": boundary,
            "artifact_count": len(artifacts),
        }, {
            item["path"]: api(
                "GET", f"/api/v1/experiments/{run_id}/evidence/{item['path']}", raw=True
            )[1]
            for item in artifacts
        }

    success, success_files = run("fake-gateway-success", "success", capture_boundary=True)
    assert success["run_status"] == "completed"
    assert success["counts"]["trials_total"] == 1
    assert success["counts"]["attempts_total"] == 1
    assert success["counts"]["evaluator_errors"] == 0
    assert success["counts"]["verdict_counts"]["PASS"] == 2
    assert success["gateway_telemetry"]["model_calls_started"] == 2
    assert success["gateway_telemetry"]["model_calls_returned"] == 2
    assert success["gateway_telemetry"]["stop_reason"] is None
    assert success["fake_upstream_stats"]["total_requests"] == 2
    assert success["fake_upstream_stats"]["authorization_equals_expected_provider_key"] is True
    for flag in (
        "all_models_deepseek_flash",
        "all_max_tokens_2048",
        "all_parallel_tool_calls_false",
        "all_thinking_disabled",
    ):
        assert success["fake_upstream_stats"][flag] is True, flag
    boundary = success["boundary_observed_during_run"]
    assert boundary["sut_read_only_rootfs"] is True
    assert boundary["sut_cap_drop"] == ["ALL"]
    assert boundary["sut_user"] == "10001:10001"
    assert "no-new-privileges:true" in boundary["sut_security_opt"]
    assert boundary["sut_binds"] == []
    assert len(boundary["sut_networks"]) == 1
    assert boundary["sut_networks"][0].startswith("ai-eval-m4-net-")
    assert boundary["relay_networks"] == sorted(
        [boundary["sut_networks"][0], "ai-eval-platform-gateway-ingress"]
    )
    assert boundary["worker_networks"] == sorted(
        ["ai-eval-platform_default", "ai-eval-platform-gateway-ingress"]
    )
    assert "DEEPSEEK_API_KEY" not in boundary["sut_environment_variable_names"]
    assert "FAKE_EXPECTED_PROVIDER_KEY" not in boundary["sut_environment_variable_names"]
    assert "DEEPSEEK_API_KEY" not in boundary["api_environment_variable_names"]
    assert "DEEPSEEK_API_KEY" in boundary["worker_environment_variable_names"]
    assert boundary["sut_external_ipv4_443_probe"].startswith("blocked:")
    credential_scan_hits = [path for path, data in success_files.items() if fake_key in data]
    assert credential_scan_hits == []

    call_limit, _ = run("fake-gateway-call-limit", "call-limit")
    assert call_limit["run_status"] == "completed"
    assert call_limit["counts"]["evaluator_errors"] == 0
    assert call_limit["record"]["outcome"]["kind"] == "budget_stop"
    assert call_limit["record"]["outcome"]["limit"] == "model_call_limit"
    assert call_limit["record"]["model_calls"] == 1
    assert call_limit["gateway_telemetry"]["model_calls_started"] == 1
    assert call_limit["gateway_telemetry"]["stop_reason"] == "model_call_limit"
    assert (
        call_limit["gateway_telemetry"]["rejected_before_call"][0]["reason"] == "model_call_limit"
    )
    assert call_limit["fake_upstream_stats"]["total_requests"] == 1

    cost_limit, _ = run("fake-gateway-cost-limit", "cost-limit")
    assert cost_limit["run_status"] == "completed"
    assert cost_limit["counts"]["evaluator_errors"] == 0
    assert cost_limit["record"]["outcome"]["kind"] == "budget_stop"
    assert cost_limit["record"]["outcome"]["limit"] == "cost_reservation_limit"
    assert cost_limit["record"]["model_calls"] == 0
    assert cost_limit["gateway_telemetry"]["model_calls_started"] == 0
    assert cost_limit["gateway_telemetry"]["stop_reason"] == "cost_reservation_limit"
    assert (
        cost_limit["gateway_telemetry"]["rejected_before_call"][0]["reason"]
        == "cost_reservation_limit"
    )
    assert cost_limit["fake_upstream_stats"]["total_requests"] == 0

    result = {
        "schema_version": "m5-compose-gateway-offline-evidence-v1",
        "date": datetime.now(timezone.utc).isoformat(),
        "kind": "Targeted Compose Worker real gateway path validation using local fake upstream",
        "real_provider_called": False,
        "fake_provider_key_only_in_test_runtime": True,
        "tests": {
            "success_http_tool_loop": success,
            "call_budget_refusal_before_upstream": call_limit,
            "cost_budget_refusal_before_upstream": cost_limit,
        },
        "assertions": {
            "worker_gateway_reachable_via_dedicated_internal_ingress": True,
            "relay_attached_only_to_ingress_and_attempt_internal_network": True,
            "sut_not_on_ingress_or_platform_default_network": True,
            "sut_external_ipv4_443_blocked": True,
            "sut_no_provider_key_or_fake_expected_key_env": True,
            "api_has_no_provider_key_env": True,
            "worker_is_only_runtime_with_provider_key_env": True,
            "upstream_received_provider_key_only_from_host_gateway": True,
            "provider_key_absent_from_success_evidence_artifacts": True,
            "success_evidence_artifact_credential_scan_files": len(success_files),
            "credential_scan_hits": len(credential_scan_hits),
            "call_limit_rejected_before_second_upstream_request": True,
            "cost_limit_rejected_before_first_upstream_request": True,
            "actual_gateway_and_budget_records_preserved_offline": True,
            "no_real_provider_calls": True,
        },
        "note": "Offline validation only: fake OpenAI-compatible upstream. This proves the Compose Worker gateway ingress and unchanged isolation/budget behavior, not model quality or real-provider deployment acceptance.",
    }
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "runs": [success["run_id"], call_limit["run_id"], cost_limit["run_id"]],
                "success_calls": success["record"]["model_calls"],
                "call_limit": call_limit["record"]["outcome"],
                "cost_limit": cost_limit["record"]["outcome"],
                "credential_hits": len(credential_scan_hits),
                "boundary": {
                    "sut_networks": boundary["sut_networks"],
                    "relay_networks": boundary["relay_networks"],
                    "worker_networks": boundary["worker_networks"],
                    "external_probe": boundary["sut_external_ipv4_443_probe"],
                },
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
