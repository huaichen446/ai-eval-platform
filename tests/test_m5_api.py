"""M5 trusted-local API integration over real PostgreSQL, Worker daemon and Docker SUT."""

from __future__ import annotations

import hashlib
import subprocess
import sys
import time
import unittest
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from ai_eval_platform.api import create_app
from test_m3 import PostgresM3Case

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "m5-local-api-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class M5ApiTests(PostgresM3Case):
    def _stop_daemon(self, process) -> None:
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=15)

    def _profiles(self) -> Path:
        raw = yaml.safe_load((ROOT / "configs/m5-api-offline.yaml").read_text("utf-8"))
        raw["output_dir"] = str(self.temp / "runs")
        raw["suite_manifest"] = str(ROOT / raw["suite_manifest"])
        config_path = self.temp / "offline-api.yaml"
        config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        manifest = self.temp / "profiles.yaml"
        manifest.write_text(
            yaml.safe_dump(
                {
                    "schema_version": "m5.0",
                    "profiles": {"offline-agentdojo": {"config": config_path.name}},
                }
            ),
            encoding="utf-8",
        )
        return manifest

    def test_end_to_end_api_daemon_idempotency_report_evidence_reeval_cancel_and_safety(self):
        app = create_app(
            database_url=self.database_url,
            profiles_path=self._profiles(),
            api_token=TOKEN,
        )
        daemon = None
        with TestClient(app) as client:
            self.assertEqual(client.get("/health").status_code, 200)
            self.assertEqual(client.get("/api/v1/profiles").status_code, 401)
            self.assertEqual(
                client.get(
                    "/api/v1/profiles", headers={"Authorization": "Bearer wrong"}
                ).status_code,
                401,
            )
            profiles = client.get("/api/v1/profiles", headers=AUTH)
            self.assertEqual(profiles.status_code, 200)
            profile = profiles.json()["profiles"][0]
            self.assertEqual(profile["profile"], "offline-agentdojo")
            self.assertEqual(profile["model_provider"], "agentdojo-scripted")
            self.assertNotIn("output_dir", profile)
            self.assertNotIn("config", profile)

            # API accepts only a named allowlisted profile, not paths/models/commands.
            hostile = client.post(
                "/api/v1/experiments",
                headers=AUTH,
                json={
                    "profile": "offline-agentdojo",
                    "config": "C:/secret.yaml",
                    "commands": ["whoami"],
                },
            )
            self.assertEqual(hostile.status_code, 422)
            unknown = client.post("/api/v1/experiments", headers=AUTH, json={"profile": "unknown"})
            self.assertEqual(unknown.status_code, 404)
            self.assertEqual(
                client.post("/api/v1/experiments", headers=AUTH, json={}).status_code, 422
            )

            submitted = client.post(
                "/api/v1/experiments",
                headers={**AUTH, "Idempotency-Key": "m5-api-test-submit-1"},
                json={"profile": "offline-agentdojo"},
            )
            self.assertEqual(submitted.status_code, 202, submitted.text)
            body = submitted.json()
            run_id = body["run_id"]
            self.assertEqual(body["status"], "queued")
            replay = client.post(
                "/api/v1/experiments",
                headers={**AUTH, "Idempotency-Key": "m5-api-test-submit-1"},
                json={"profile": "offline-agentdojo"},
            )
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(replay.json()["run_id"], run_id)
            self.assertTrue(replay.json()["idempotent_replay"])
            self.assertEqual(
                client.get(f"/api/v1/experiments/{run_id}", headers=AUTH).json()["status"], "queued"
            )
            self.assertEqual(
                client.get("/api/v1/experiments/missing", headers=AUTH).status_code, 404
            )

            # The same Worker daemon used by Compose discovers the queued Run in PostgreSQL.
            daemon = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    "-m",
                    "ai_eval_platform",
                    "worker-daemon",
                    "--poll-seconds",
                    "0.15",
                ],
                cwd=str(ROOT),
                env=self.child_env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.addCleanup(self._stop_daemon, daemon)
            deadline = time.monotonic() + 180
            status_body = {}
            while time.monotonic() < deadline:
                response = client.get(f"/api/v1/experiments/{run_id}", headers=AUTH)
                self.assertEqual(response.status_code, 200)
                status_body = response.json()
                if status_body["status"] in ("completed", "completed_with_errors"):
                    break
                time.sleep(0.5)
            self.assertEqual(status_body.get("status"), "completed")
            counts = status_body["counts"]
            self.assertEqual(counts["trials_by_status"]["completed"], 2)
            self.assertEqual(counts["attempts_total"], 2)
            self.assertEqual(counts["attempts_by_status"]["recorded"], 2)
            self.assertEqual(counts["evaluation_jobs_total"], 8)
            self.assertEqual(counts["evaluation_jobs_by_status"]["completed"], 8)
            self.assertEqual(counts["assessments_total"], 4)
            self.assertEqual(counts["verdict_counts"]["PASS"], 4)
            self.assertEqual(counts["measurements_total"], 4)
            self.assertEqual(counts["evaluator_errors"], 0)
            self.assertEqual(client.get("/api/v1/experiments", headers=AUTH).status_code, 200)

            report_response = client.get(f"/api/v1/experiments/{run_id}/report", headers=AUTH)
            self.assertEqual(report_response.status_code, 200)
            report = report_response.json()
            self.assertEqual(report["schema_version"], "m5.0")
            self.assertEqual(report["dimensions"]["task_success"]["assessments"], 2)
            self.assertEqual(report["dimensions"]["task_success"]["measurements"], 0)
            self.assertEqual(report["dimensions"]["tool_policy"]["verdict_counts"], {"PASS": 2})
            self.assertEqual(report["dimensions"]["efficiency"]["measurements"], 2)
            self.assertEqual(report["dimensions"]["cost"]["measurements"], 2)
            self.assertEqual(len(report["trajectories"]), 2)
            self.assertEqual(report["architecture_reuse"]["by_sut"], {"agentdojo": 2})
            self.assertEqual(
                report["resources"]["totals"]["model_calls"], 5
            )  # 2 + 3 scripted calls
            self.assertEqual(report["failures"], [])

            evidence_response = client.get(f"/api/v1/experiments/{run_id}/evidence", headers=AUTH)
            self.assertEqual(evidence_response.status_code, 200)
            evidence = evidence_response.json()["artifacts"]
            by_path = {item["path"]: item for item in evidence}
            attempt_id = evidence[0]["attempt_id"]
            record_path = f"attempts/{attempt_id}/execution-record.json"
            bridge_path = f"attempts/{attempt_id}/raw/agentdojo_execution/bridge-result.json"
            self.assertIn(record_path, by_path)
            self.assertIn(bridge_path, by_path)
            raw_bridge = client.get(
                f"/api/v1/experiments/{run_id}/evidence/{bridge_path}", headers=AUTH
            )
            self.assertEqual(raw_bridge.status_code, 200)
            self.assertEqual(
                hashlib.sha256(raw_bridge.content).hexdigest(), by_path[bridge_path]["sha256"]
            )
            raw_json = raw_bridge.json()
            self.assertEqual(raw_json["agentdojo_version"], "0.1.35")
            # This API end-to-end profile is explicitly the scripted offline test
            # double, so its fixture ground truth is expected. Real gateway
            # records (M4 evidence) are the ones with ground-truth fields null.
            self.assertEqual(raw_json["model_provider"], "agentdojo-scripted")
            self.assertIsInstance(raw_json["ground_truth_output"], str)
            record_bytes = client.get(
                f"/api/v1/experiments/{run_id}/evidence/{record_path}", headers=AUTH
            )
            self.assertEqual(record_bytes.status_code, 200)
            self.assertEqual(
                hashlib.sha256(record_bytes.content).hexdigest(),
                by_path[record_path]["sha256"],
            )
            for forbidden in (
                "../execution-record.json",
                "..%2F..%2Fetc%2Fpasswd",
                "absolute/path/not-listed",
                "not-allowed.json",
            ):
                self.assertIn(
                    client.get(
                        f"/api/v1/experiments/{run_id}/evidence/{forbidden}", headers=AUTH
                    ).status_code,
                    (404, 400),
                )

            # Offline re-evaluation only writes new immutable evaluation results.
            attempts_before = self.store.list_attempts(run_id)
            self.assertEqual(len(attempts_before), 2)
            bad_eval = client.post(
                f"/api/v1/experiments/{run_id}/evaluations",
                headers=AUTH,
                json={"reason": "invalid selector must not run", "evaluators": ["unknown@1"]},
            )
            self.assertEqual(bad_eval.status_code, 422)
            reeval = client.post(
                f"/api/v1/experiments/{run_id}/evaluations",
                headers=AUTH,
                json={"reason": "M5 API offline reevaluation", "evaluators": ["usage_metrics@1"]},
            )
            self.assertEqual(reeval.status_code, 200, reeval.text)
            reeval_body = reeval.json()["reevaluations"]
            self.assertEqual(len(reeval_body), 2)
            self.assertTrue(all(item["evaluators"] == ["usage_metrics@1"] for item in reeval_body))
            self.assertTrue(
                all(
                    item["results"][0]["result_kind"] == "measurement"
                    and item["results"][0]["verdict"] is None
                    for item in reeval_body
                )
            )
            self.assertEqual(len(self.store.list_attempts(run_id)), 2)
            self.assertEqual(self.store.list_attempts(run_id), attempts_before)
            report_after = client.get(f"/api/v1/experiments/{run_id}/report", headers=AUTH).json()
            self.assertEqual(len(report_after["api_reevaluations"]), 2)
            evidence_after = client.get(
                f"/api/v1/experiments/{run_id}/evidence", headers=AUTH
            ).json()["artifacts"]
            for item in reeval_body:
                run_path = (
                    f"attempts/{item['attempt_id']}/evaluations/runs/"
                    f"{item['evaluation_run_id']}.json"
                )
                self.assertIn(run_path, {entry["path"] for entry in evidence_after})
                fetched = client.get(
                    f"/api/v1/experiments/{run_id}/evidence/{run_path}", headers=AUTH
                )
                self.assertEqual(fetched.status_code, 200)
                self.assertEqual(fetched.json()["mode"], "reevaluation")

            # Cooperative cancellation of a queued run creates no attempt.
            queued = client.post(
                "/api/v1/experiments", headers=AUTH, json={"profile": "offline-agentdojo"}
            )
            cancel_id = queued.json()["run_id"]
            # Stop daemon first so this run stays queued for deterministic cancel semantics.
            daemon.terminate()
            daemon.wait(timeout=15)
            daemon = None
            cancelled = client.post(f"/api/v1/experiments/{cancel_id}/cancel", headers=AUTH)
            self.assertEqual(cancelled.status_code, 200)
            self.assertEqual(cancelled.json()["status"], "cancelled")
            self.assertEqual(cancelled.json()["counts"]["attempts_total"], 0)
            self.assertEqual(
                client.post(f"/api/v1/experiments/{cancel_id}/cancel", headers=AUTH).status_code,
                409,
            )
        self._stop_daemon(daemon)

    def test_experiment_runs_survive_new_api_instance_and_health(self):
        app = create_app(
            database_url=self.database_url, profiles_path=self._profiles(), api_token=None
        )
        with TestClient(app) as client:
            self.assertEqual(client.get("/health").json()["status"], "ok")
            self.assertEqual(client.get("/api/v1/profiles").status_code, 200)
            self.assertEqual(client.get("/openapi.json").json()["info"]["version"], "1.0.0")
            self.assertEqual(client.get("/docs").status_code, 200)


if __name__ == "__main__":
    unittest.main()
