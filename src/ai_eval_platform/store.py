"""Immutable local evidence bundle for the M1 vertical slice.

Files are content-addressed where possible and never overwritten. The bundle
is intentionally a directory format, not a database or an object store.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
from uuid import uuid4

from .contracts import EvaluationResult, EvaluationRun, EvidenceRef, ExecutionRecord


class StoreError(RuntimeError):
    """Evidence could not be written or failed integrity verification."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_new(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / f".tmp-{uuid4().hex}"
    try:
        with temp.open("xb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.link(temp, path)
    except FileExistsError:
        raise
    except OSError as exc:
        raise StoreError(f"cannot publish {path.name}: {exc}") from exc
    finally:
        temp.unlink(missing_ok=True)


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")


class EvidenceBundle:
    """A new, append-only evidence directory rooted at one run."""

    def __init__(self, root: Path, *, create: bool = False):
        self.root = Path(root)
        if create:
            self.root.mkdir(parents=True, exist_ok=False)
        elif not self.root.is_dir():
            raise StoreError(f"evidence bundle does not exist: {self.root}")
        (self.root / "artifacts").mkdir(parents=True, exist_ok=True)
        (self.root / "raw").mkdir(parents=True, exist_ok=True)
        (self.root / "evaluations").mkdir(parents=True, exist_ok=True)

    def _path(self, relative: str) -> Path:
        path = PurePosixPath(relative)
        if not relative or path.is_absolute() or ".." in path.parts or "." in path.parts:
            raise StoreError(f"invalid relative evidence path: {relative!r}")
        candidate = self.root.joinpath(*path.parts)
        if candidate.is_symlink():
            raise StoreError(f"evidence path is a symlink: {relative}")
        return candidate

    def read_ref(self, ref: EvidenceRef) -> bytes:
        path = self._path(ref.path)
        if not path.is_file():
            raise StoreError(f"evidence file is missing: {ref.path}")
        data = path.read_bytes()
        if len(data) != ref.bytes or sha256_bytes(data) != ref.sha256:
            raise StoreError(f"evidence content does not match its reference: {ref.path}")
        return data

    def put_artifact(
        self, data: bytes, *, media_type: str = "application/octet-stream"
    ) -> EvidenceRef:
        digest = sha256_bytes(data)
        relative = f"artifacts/{digest}.bin"
        path = self._path(relative)
        if path.exists():
            self.read_ref(
                EvidenceRef(path=relative, sha256=digest, bytes=len(data), media_type=media_type)
            )
        else:
            try:
                _write_new(path, data)
            except FileExistsError:
                pass
        return EvidenceRef(path=relative, sha256=digest, bytes=len(data), media_type=media_type)

    def put_raw(self, role: str, name: str, data: bytes, *, media_type: str) -> EvidenceRef:
        for part in (role, name):
            candidate = PurePosixPath(part)
            if candidate.is_absolute() or ".." in candidate.parts or not part:
                raise StoreError(f"invalid raw evidence name: {part!r}")
        relative = PurePosixPath("raw", role, *PurePosixPath(name).parts).as_posix()
        path = self._path(relative)
        digest = sha256_bytes(data)
        if path.exists():
            existing = EvidenceRef(
                path=relative, sha256=digest, bytes=len(data), media_type=media_type
            )
            self.read_ref(existing)
        else:
            try:
                _write_new(path, data)
            except FileExistsError:
                pass
        return EvidenceRef(path=relative, sha256=digest, bytes=len(data), media_type=media_type)

    @staticmethod
    def _record_refs(record: ExecutionRecord) -> list[EvidenceRef]:
        refs = [item.ref for item in record.raw_evidence]
        refs.extend(record.environment_evidence.initial.files.values())
        refs.extend(record.environment_evidence.final.files.values())
        return refs

    def verify_record_refs(self, record: ExecutionRecord) -> None:
        for ref in self._record_refs(record):
            self.read_ref(ref)

    def commit_record(self, record: ExecutionRecord) -> tuple[EvidenceRef, str]:
        """Validate referenced bytes and publish the record exactly once."""
        if record.schema_version != "m1.0":
            raise StoreError("unsupported execution record schema")
        self.verify_record_refs(record)
        raw = _json_bytes(record.model_dump(mode="json"))
        digest = sha256_bytes(raw)
        ref = EvidenceRef(
            path="execution-record.json",
            sha256=digest,
            bytes=len(raw),
            media_type="application/json",
        )
        path = self.root / ref.path
        try:
            _write_new(path, raw)
        except FileExistsError as exc:
            raise StoreError("execution record is immutable and already committed") from exc
        return ref, digest

    def load_record(self, expected_sha256: str | None = None) -> tuple[ExecutionRecord, str]:
        path = self.root / "execution-record.json"
        if not path.is_file():
            raise StoreError("execution record has not been committed")
        raw = path.read_bytes()
        digest = sha256_bytes(raw)
        if expected_sha256 is not None and digest != expected_sha256:
            raise StoreError("execution record digest does not match its expected reference")
        try:
            record = ExecutionRecord.model_validate_json(raw)
        except Exception as exc:
            raise StoreError(f"invalid execution record: {exc}") from exc
        self.verify_record_refs(record)
        return record, digest

    def save_result(self, result: EvaluationResult, *, record_sha256: str) -> EvidenceRef:
        if result.record_sha256 != record_sha256:
            raise StoreError("evaluation result is not bound to the committed record digest")
        record, _ = self.load_record(record_sha256)
        if result.record_id != record.record_id:
            raise StoreError("evaluation result references another record")
        for ref in result.evidence_refs:
            self.read_ref(ref)
        raw = _json_bytes(result.model_dump(mode="json"))
        relative = f"evaluations/{result.result_id}.json"
        path = self._path(relative)
        try:
            _write_new(path, raw)
        except FileExistsError as exc:
            raise StoreError("evaluation results are immutable and already exist") from exc
        return EvidenceRef(
            path=relative,
            sha256=sha256_bytes(raw),
            bytes=len(raw),
            media_type="application/json",
        )

    def save_evaluation_run(self, run: EvaluationRun) -> EvidenceRef:
        record, digest = self.load_record(run.record_sha256)
        if record.record_id != run.record_id:
            raise StoreError("evaluation run references another record")
        results = []
        for ref in run.results:
            try:
                result = EvaluationResult.model_validate_json(self.read_ref(ref))
            except Exception as exc:
                raise StoreError(f"invalid referenced evaluation result: {exc}") from exc
            if (
                result.record_id != record.record_id
                or result.record_sha256 != digest
                or result.evaluation_run_id != run.evaluation_run_id
            ):
                raise StoreError("referenced evaluation result is not bound to this run and record")
            results.append(result)
        raw = _json_bytes(run.model_dump(mode="json"))
        relative = f"evaluations/runs/{run.evaluation_run_id}.json"
        path = self._path(relative)
        try:
            _write_new(path, raw)
        except FileExistsError as exc:
            raise StoreError("evaluation runs are immutable and already exist") from exc
        return EvidenceRef(
            path=relative,
            sha256=sha256_bytes(raw),
            bytes=len(raw),
            media_type="application/json",
        )

    def load_evaluation_run(
        self, evaluation_run_id: str
    ) -> tuple[EvaluationRun, list[EvaluationResult]]:
        path = self._path(f"evaluations/runs/{evaluation_run_id}.json")
        if not path.is_file():
            raise StoreError(f"evaluation run is missing: {evaluation_run_id}")
        try:
            run = EvaluationRun.model_validate_json(path.read_bytes())
        except Exception as exc:
            raise StoreError(f"invalid evaluation run: {exc}") from exc
        record, digest = self.load_record(run.record_sha256)
        if run.record_id != record.record_id:
            raise StoreError("evaluation run record identity mismatch")
        results = []
        for ref in run.results:
            try:
                result = EvaluationResult.model_validate_json(self.read_ref(ref))
            except Exception as exc:
                raise StoreError(f"invalid evaluation result reference: {exc}") from exc
            if (
                result.record_id != record.record_id
                or result.record_sha256 != digest
                or result.evaluation_run_id != run.evaluation_run_id
            ):
                raise StoreError("evaluation result not bound to its run and record")
            results.append(result)
        return run, results
