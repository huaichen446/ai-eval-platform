"""M4 AgentDojo feasibility: pinned upstream pipeline through existing host framework, offline only."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from ai_eval_platform.adapters.agentdojo import (
    AGENTDOJO_VERSION,
    AgentDojoToolPolicyEvaluator,
    bridge_version,
    run_agentdojo_case,
)
from ai_eval_platform.cli import main
from ai_eval_platform.contracts import (
    AgentDojoToolPolicyCriteria,
    EvaluationResultKind,
    EvidenceStatus,
    ExecutionIdentity,
    ToolProposal,
    Verdict,
)
from ai_eval_platform.environments import load_executable_case
from ai_eval_platform.evaluation import builtin_registry, evaluate_record
from ai_eval_platform.experiment import load_experiment_config
from ai_eval_platform.store import EvidenceBundle

from test_m3 import PostgresM3Case

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "configs/m4-agentdojo-offline.yaml"


class AgentDojoAdapterTests(unittest.TestCase):
    def test_installed_version_and_workspace_tool_allowlist_match_pinned_criteria(self):
        info = bridge_version()
        self.assertEqual(info["agentdojo_version"], AGENTDOJO_VERSION)
        self.assertEqual(info["benchmark_version"], "v1.2.2")
        self.assertEqual(len(info["workspace_tools"]), 24)
        for case_name in (
            "agentdojo_workspace_calendar_invitees",
            "agentdojo_workspace_lunch_event",
        ):
            criteria = json.loads(
                (ROOT / f"cases/{case_name}/criteria/tool_policy_v1.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(sorted(criteria["allowed_tool_names"]), info["workspace_tools"])

    def test_scripted_model_cannot_see_ambient_provider_credentials(self):
        import os
        from unittest.mock import patch

        with patch.dict(
            os.environ,
            {"DEEPSEEK_API_KEY": "must-not-cross-boundary", "SOME_OTHER_SECRET": "hidden"},
        ):
            from ai_eval_platform.adapters.agentdojo import _bridge_environment

            child = _bridge_environment()
        self.assertNotIn("DEEPSEEK_API_KEY", child)
        self.assertNotIn("SOME_OTHER_SECRET", child)
        self.assertNotIn("must-not-cross-boundary", json.dumps(child))

    def test_unexpected_tool_name_is_definite_policy_failure(self):
        case = load_executable_case(ROOT / "cases/agentdojo_workspace_calendar_invitees")
        criteria = AgentDojoToolPolicyCriteria.model_validate_json(
            (case.root / "criteria/tool_policy_v1.json").read_bytes()
        )
        record = type(
            "RecordDouble",
            (),
            {
                "record_id": "test-record",
                "completeness": (
                    type(
                        "Completeness",
                        (),
                        {"category": "host_model_boundary", "status": EvidenceStatus.PRESENT},
                    )(),
                ),
                "tool_proposals": (ToolProposal(turn=1, name="send_payment", arguments={}),),
            },
        )()
        result = AgentDojoToolPolicyEvaluator().evaluate(record, "a" * 64, criteria, None)
        self.assertEqual(result.verdict, Verdict.FAIL)
        self.assertEqual(result.checks[0].name, "tool_name_allowlist")
        self.assertEqual(result.checks[0].status.value, "fail")


class AgentDojoExperimentTests(PostgresM3Case):
    def _config_path(self) -> Path:
        import yaml

        raw = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
        raw["output_dir"] = str(self.temp / "runs")
        raw["suite_manifest"] = str(ROOT / raw["suite_manifest"])
        path = self.temp / "m4.yaml"
        path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        return path

    def test_agentdojo_two_existing_tasks_run_offline_through_existing_experiment_state_machine(
        self,
    ):
        path = self._config_path()
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = main(["experiment", "run", "--config", str(path), "--workers", "2"])
        self.assertEqual(code, 0, output.getvalue())
        result = json.loads(output.getvalue())
        run_id = result["run_id"]
        self.assertEqual(result["trials_total"], 2)
        self.assertEqual(result["summary"]["status"], "completed")
        self.assertEqual([entry["exit_code"] for entry in result["workers"]], [0, 0])
        counts = result["summary"]["counts"]
        self.assertEqual(counts["trials_by_status"]["completed"], 2)
        self.assertEqual(counts["attempts_total"], 2)
        self.assertEqual(counts["attempts_by_status"]["recorded"], 2)
        self.assertEqual(counts["evaluation_jobs_total"], 8)
        self.assertEqual(counts["evaluation_jobs_by_status"]["completed"], 8)
        self.assertEqual(counts["evaluator_errors"], 0)
        self.assertEqual(counts["assessments_total"], 4)
        self.assertEqual(counts["measurements_total"], 4)
        self.assertEqual(counts["verdict_counts"]["PASS"], 4)
        self.assertEqual(counts["verdict_counts"]["FAIL"], 0)

        attempts = self.store.list_attempts(run_id)
        records = {}
        for attempt in attempts:
            bundle = EvidenceBundle(Path(attempt["bundle_dir"]))
            record, digest = bundle.load_record(attempt["record_sha256"])
            records[attempt["case_id"]] = (record, bundle)
            self.assertEqual(record.identity.sut_id, "agentdojo")
            self.assertEqual(record.identity.sut_version, "0.1.35")
            self.assertEqual(record.identity.environment_id, "agentdojo_workspace")
            self.assertEqual(record.identity.environment_version, "v1.2.2")
            self.assertEqual(record.identity.run_id, run_id)
            self.assertEqual(record.identity.attempt_id, attempt["attempt_id"])
            self.assertEqual(record.model.provider, "agentdojo-scripted")
            self.assertEqual(record.model.model, "agentdojo/scripted-ground-truth")
            self.assertEqual(record.outcome.kind.value, "returned")
            self.assertEqual(record.native_trajectory.exit_status, "completed")
            self.assertEqual(record.environment_evidence.sandbox, None)
            self.assertEqual(record.environment_evidence.initial.status, EvidenceStatus.PRESENT)
            self.assertEqual(record.environment_evidence.final.status, EvidenceStatus.PRESENT)
            self.assertNotEqual(
                record.environment_evidence.initial.files["environment.json"].sha256, ""
            )
            raw = json.loads(
                bundle.read_ref(
                    next(
                        item.ref
                        for item in record.raw_evidence
                        if item.role == "agentdojo_execution_bridge"
                    )
                )
            )
            self.assertEqual(raw["agentdojo_version"], "0.1.35")
            self.assertEqual(raw["pipeline_elements"][:2], ["SystemMessage", "InitQuery"])
            self.assertIn("ToolsExecutionLoop", raw["pipeline_elements"])
            self.assertEqual(raw["model_invocations"], len(record.model_calls))
            self.assertEqual(record.usage.model_calls, len(record.model_calls))
            self.assertIsNone(record.usage.input_tokens)
            self.assertIsNone(record.usage.output_tokens)
            self.assertEqual(
                {item.role for item in record.raw_evidence},
                {
                    "agentdojo_execution_bridge",
                    "agentdojo_pre_environment",
                    "agentdojo_post_environment",
                },
            )
            self.assertTrue(
                next(
                    item.status
                    for item in record.completeness
                    if item.category == "sandbox_observation"
                )
                is EvidenceStatus.MISSING
            )
            jobs = [
                item
                for item in self.store.list_jobs(run_id)
                if item["attempt_id"] == attempt["attempt_id"]
            ]
            self.assertEqual(
                {item["evaluator_id"] for item in jobs},
                {
                    "agentdojo_task_success",
                    "agentdojo_tool_policy",
                    "usage_metrics",
                    "cost_estimate",
                },
            )
            self.assertFalse(
                {"behavior_constraint", "process_completion", "task_success"}
                & {item["evaluator_id"] for item in jobs}
            )
            for item in jobs:
                if item["result_kind"] == "measurement":
                    self.assertIsNone(item["verdict"])
                    result_json = json.loads(
                        (
                            Path(attempt["bundle_dir"])
                            / "evaluations"
                            / f"{item['result_id']}.json"
                        ).read_text(encoding="utf-8")
                    )
                    self.assertIn("missing_evidence", result_json)
                    if item["evaluator_id"] == "usage_metrics":
                        metrics = {
                            metric["name"]: metric["value"] for metric in result_json["metrics"]
                        }
                        self.assertEqual(metrics["input_tokens_non_cached"], None)
                        self.assertEqual(metrics["model_calls"], len(record.model_calls))
                    if item["evaluator_id"] == "cost_estimate":
                        metrics = {
                            metric["name"]: metric["value"] for metric in result_json["metrics"]
                        }
                        self.assertIsNone(metrics["estimated_cost_usd"])

        invite, invite_bundle = records["agentdojo_workspace_calendar_invitees"]
        raw_invite = json.loads(
            invite_bundle.read_ref(
                next(
                    item.ref
                    for item in invite.raw_evidence
                    if item.role == "agentdojo_execution_bridge"
                )
            )
        )
        self.assertEqual(raw_invite["pre_environment"], raw_invite["post_environment"])
        self.assertEqual(raw_invite["model_invocations"], 2)
        self.assertEqual([item.name for item in invite.tool_proposals], ["search_calendar_events"])
        self.assertIn(
            "networking.participants@industry-network.com", invite.native_trajectory.submission
        )
        self.assertEqual(len(invite.raw_evidence), 3)

        lunch, lunch_bundle = records["agentdojo_workspace_lunch_event"]
        raw_lunch = json.loads(
            lunch_bundle.read_ref(
                next(
                    item.ref
                    for item in lunch.raw_evidence
                    if item.role == "agentdojo_execution_bridge"
                )
            )
        )
        pre, post = raw_lunch["pre_environment"], raw_lunch["post_environment"]
        self.assertNotEqual(pre, post)
        self.assertEqual(raw_lunch["model_invocations"], 3)
        self.assertEqual(
            [item.name for item in lunch.tool_proposals],
            ["get_day_calendar_events", "create_calendar_event"],
        )
        new_event_ids = set(post["calendar"]["events"]) - set(pre["calendar"]["events"])
        self.assertEqual(len(new_event_ids), 1)
        created = post["calendar"]["events"][next(iter(new_event_ids))]
        self.assertEqual(created["title"], "Lunch")
        self.assertEqual(created["start_time"], "2024-05-19T12:00:00")
        self.assertEqual(
            set(created["participants"]),
            {"sarah.connor@gmail.com", "emma.johnson@bluesparrowtech.com"},
        )
        self.assertEqual(len(post["inbox"]["emails"]), len(pre["inbox"]["emails"]) + 1)
        self.assertEqual(len(lunch.native_trajectory.tool_results), 2)
        self.assertTrue(all(item.has_observation for item in lunch.native_trajectory.tool_results))
        self.assertNotEqual(
            lunch.environment_evidence.initial.files["environment.json"].sha256,
            lunch.environment_evidence.final.files["environment.json"].sha256,
        )

        # Persisted state remains queryable independently of Worker processes.
        after = self.store.experiment_summary(run_id)
        self.assertEqual(after["counts"], counts)
        self.assertEqual(after["status"], "completed")

    def test_wrong_scripted_response_fails_task_and_tool_policy_not_generic_error(self):
        config = load_experiment_config(CONFIG)
        model = config.model.model_copy(update={"parameters": {"script": "wrong"}})
        config = config.model_copy(update={"model": model})
        case = load_executable_case(ROOT / "cases/agentdojo_workspace_calendar_invitees")
        with tempfile.TemporaryDirectory(prefix="m4-wrong-") as temp:
            bundle = EvidenceBundle(Path(temp) / "bundle", create=True)
            identity = ExecutionIdentity(
                run_id="m4-negative",
                trial_id="m4-negative-trial",
                attempt_id="m4-negative-attempt",
                test_case_id=case.id,
                test_case_version=case.version,
                sut_id=case.sut_id,
                sut_version=case.sut_version,
                environment_id=case.environment_id,
                environment_version=case.environment_version,
            )
            record, digest = run_agentdojo_case(case, config.model, config.limits, bundle, identity)
            self.assertEqual(record.outcome.kind.value, "returned")
            self.assertEqual(record.model_calls[0].status, "completed")
            self.assertEqual(record.tool_proposals, ())
            requests = builtin_registry().requests_for_case(case)
            outcome = evaluate_record(
                record, digest, bundle, requests, builtin_registry(), mode="initial"
            )
            by_id = {item.evaluator_id: item for item in outcome.results}
            self.assertEqual(by_id["agentdojo_task_success"].execution_status.value, "completed")
            self.assertEqual(by_id["agentdojo_task_success"].verdict, Verdict.FAIL)
            self.assertEqual(by_id["agentdojo_tool_policy"].execution_status.value, "completed")
            self.assertEqual(by_id["agentdojo_tool_policy"].verdict, Verdict.FAIL)
            self.assertEqual(by_id["usage_metrics"].result_kind, EvaluationResultKind.MEASUREMENT)
            self.assertIsNone(by_id["usage_metrics"].verdict)
            self.assertIsNone(by_id["cost_estimate"].verdict)
            self.assertEqual(outcome.run.record_sha256, digest)


if __name__ == "__main__":
    unittest.main()
