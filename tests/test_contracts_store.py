"""Framework-neutral contracts and immutable bundle checks."""

import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from ai_eval_platform.contracts import (
    AttemptLimits,
    EvaluationResult,
    EvaluatorExecutionStatus,
    EvidenceRef,
    Verdict,
)
from ai_eval_platform.store import EvidenceBundle, StoreError

FIXTURE = Path(__file__).parent / "fixtures" / "m0_real_bundle"


class ContractTests(unittest.TestCase):
    def test_evidence_paths_cannot_escape_or_be_absolute(self):
        for path in ("../x", "/tmp/x", "a/../b", "a//b", "C:/x"):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                EvidenceRef(path=path, sha256="0" * 64, bytes=1, media_type="text/plain")

    def test_m1_is_one_attempt_without_retries(self):
        with self.assertRaises(ValidationError):
            AttemptLimits(max_model_calls=2, max_seconds=10, concurrency=2)
        with self.assertRaises(ValidationError):
            AttemptLimits(max_model_calls=2, max_seconds=10, automatic_retries=1)

    def test_business_verdict_is_distinct_from_evaluator_failure(self):
        base = dict(
            result_id="r",
            record_id="record",
            record_sha256="a" * 64,
            created_at=datetime.now(timezone.utc),
            evaluator_id="e",
            evaluator_version="1",
            criteria_id="c",
            criteria_version="1",
            criteria_sha256="b" * 64,
            dimension="task_success",
            summary="test",
        )
        completed = EvaluationResult(
            **base, execution_status=EvaluatorExecutionStatus.COMPLETED, verdict=Verdict.FAIL
        )
        self.assertEqual(completed.verdict, Verdict.FAIL)
        with self.assertRaises(ValidationError):
            EvaluationResult(
                **base, execution_status=EvaluatorExecutionStatus.COMPLETED, verdict=None
            )
        with self.assertRaises(ValidationError):
            EvaluationResult(
                **base,
                execution_status=EvaluatorExecutionStatus.ERROR,
                verdict=Verdict.FAIL,
                error="boom",
            )


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="m1-store-test-")))
        self.root = self.temp / "bundle"
        shutil.copytree(FIXTURE, self.root)
        self.bundle = EvidenceBundle(self.root)
        self.record, self.digest = self.bundle.load_record()

    def test_artifact_and_raw_are_content_addressed_or_immutable(self):
        one = self.bundle.put_artifact(b"same bytes", media_type="text/plain")
        two = self.bundle.put_artifact(b"same bytes", media_type="text/plain")
        self.assertEqual(one, two)
        self.assertEqual(self.bundle.read_ref(one), b"same bytes")
        raw = self.bundle.put_raw("test", "one.txt", b"raw", media_type="text/plain")
        self.assertEqual(raw.path, "raw/test/one.txt")
        with self.assertRaises(StoreError):
            self.bundle.put_raw("test", "one.txt", b"different", media_type="text/plain")

    def test_record_cannot_be_overwritten_or_loaded_with_wrong_digest(self):
        with self.assertRaises(StoreError):
            self.bundle.commit_record(self.record)
        with self.assertRaises(StoreError):
            self.bundle.load_record("f" * 64)
        self.assertEqual(self.bundle.load_record(self.digest)[1], self.digest)

    def test_changed_artifact_or_record_is_rejected(self):
        final_ref = self.record.environment_evidence.final.files["csv_parser.py"]
        artifact = self.root / final_ref.path
        original = artifact.read_bytes()
        artifact.write_bytes(original + b"# changed")
        with self.assertRaisesRegex(StoreError, "does not match"):
            self.bundle.load_record(self.digest)
        artifact.write_bytes(original)
        record_path = self.root / "execution-record.json"
        record_path.write_text(record_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with self.assertRaisesRegex(StoreError, "digest"):
            self.bundle.load_record(self.digest)

    def test_missing_referenced_file_is_rejected(self):
        final_ref = self.record.environment_evidence.final.files["README.md"]
        (self.root / final_ref.path).unlink()
        with self.assertRaisesRegex(StoreError, "missing"):
            self.bundle.load_record(self.digest)


if __name__ == "__main__":
    unittest.main()
