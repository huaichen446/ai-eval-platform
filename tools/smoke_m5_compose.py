"""Reproducible local Compose smoke client (stdlib only, no model credentials)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--base-url", default=os.environ.get("AI_EVAL_API_BASE", "http://127.0.0.1:8000")
    )
    parser.add_argument("--profile", default="offline-agentdojo")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--timeout", type=float, default=240)
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    token = os.environ.get("AI_EVAL_API_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    def call(method: str, path: str, body=None, extra=None):
        request_headers = {**headers, **(extra or {})}
        data = None
        if body is not None:
            request_headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            base + path, data=data, headers=request_headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    deadline = time.monotonic() + args.timeout
    health = None
    while time.monotonic() < deadline:
        try:
            status, health = call("GET", "/health")
            if status == 200 and health.get("status") == "ok":
                break
        except OSError:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("API health did not become ready")
    status, profile_list = call("GET", "/api/v1/profiles")
    if status != 200:
        raise RuntimeError(f"profiles failed: {status} {profile_list}")
    profile = next(item for item in profile_list["profiles"] if item["profile"] == args.profile)
    if profile["model_provider"] not in ("agentdojo-scripted", "inspect-mock"):
        raise RuntimeError("this smoke client only submits an explicitly offline profile")
    key = "m5-compose-smoke-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    status, submission = call(
        "POST",
        "/api/v1/experiments",
        {"profile": args.profile},
        {"Idempotency-Key": key},
    )
    if status != 202:
        raise RuntimeError(f"submit failed: {status} {submission}")
    run_id = submission["run_id"]
    started = time.monotonic()
    status_body = {}
    while time.monotonic() < deadline:
        status, status_body = call("GET", f"/api/v1/experiments/{run_id}")
        if status != 200:
            raise RuntimeError(f"status failed: {status} {status_body}")
        if status_body["status"] in ("completed", "completed_with_errors"):
            break
        time.sleep(1)
    else:
        raise RuntimeError("offline run did not finish before deadline")
    counts = status_body["counts"]
    if status_body["status"] != "completed" or counts["evaluator_errors"] != 0:
        raise RuntimeError(f"run did not complete offline: {status_body['status']} {counts}")
    status, report = call("GET", f"/api/v1/experiments/{run_id}/report")
    if status != 200:
        raise RuntimeError(f"report failed: {status} {report}")
    status, evidence = call("GET", f"/api/v1/experiments/{run_id}/evidence")
    if status != 200:
        raise RuntimeError(f"evidence failed: {status} {evidence}")
    status, reeval = call(
        "POST",
        f"/api/v1/experiments/{run_id}/evaluations",
        {
            "reason": "M5 Compose smoke offline usage re-evaluation",
            "evaluators": ["usage_metrics@1"],
        },
    )
    if status != 200:
        raise RuntimeError(f"offline re-evaluation failed: {status} {reeval}")
    summary = {
        "schema_version": "m5-compose-smoke-evidence-v1",
        "kind": "M5 Compose offline deployment smoke evidence",
        "synthetic_offline_test_double": True,
        "real_provider_called": False,
        "date": datetime.now(timezone.utc).isoformat(),
        "health": health,
        "deployed_components": ["postgres", "api", "worker"],
        "profile": args.profile,
        "model_provider": profile["model_provider"],
        "model": profile["model"],
        "submission_http_status": 202,
        "idempotency_key_sha256_prefix": hashlib.sha256(key.encode()).hexdigest()[:16],
        "run_id": run_id,
        "run_status": status_body["status"],
        "wait_seconds": round(time.monotonic() - started, 3),
        "counts": counts,
        "report_summary": {
            "schema_version": report["schema_version"],
            "dimensions": report["dimensions"],
            "failures": report["failures"],
            "trajectory_count": len(report["trajectories"]),
            "by_sut": report["architecture_reuse"]["by_sut"],
            "resource_totals": report["resources"]["totals"],
        },
        "evidence_artifact_count": len(evidence["artifacts"]),
        "evidence_paths": [item["path"] for item in evidence["artifacts"]],
        "offline_reevaluation_count": len(reeval["reevaluations"]),
        "offline_reevaluation_evaluators": ["usage_metrics@1"],
        "persistence_note": "queried through deployed API after Worker processed queued Run; PostgreSQL/API/Worker are separate Compose services",
    }
    rendered = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(
        json.dumps(
            {
                "run_id": run_id,
                "status": status_body["status"],
                "assessments": counts["assessments_total"],
                "verdicts": counts["verdict_counts"],
                "measurements": counts["measurements_total"],
                "evidence_artifacts": len(evidence["artifacts"]),
                "reevaluations": len(reeval["reevaluations"]),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
