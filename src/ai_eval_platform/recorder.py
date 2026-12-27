"""Raw host-side attempt ledger adapted from the validated M0.4 recorder.

This is source evidence, not the public M1 Execution Record. The latter is
constructed separately from these durable observations and the Inspect log.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from inspect_ai.model import Model
from pydantic import BaseModel

SCHEMA = "m1-raw-attempt-v1"
MAX_RECORD_BYTES = 8 * 1024 * 1024
_RECORD_NAME = re.compile(r"^(\d{8})\.json$")
_TEMP_NAME = re.compile(r"^\.tmp-[0-9a-f]+$")
_KINDS = frozenset(
    {
        "probe_planned",
        "attempt_started",
        "sandbox_observed",
        "model_requested",
        "model_completed",
        "model_failed",
        "snapshot",
        "resource_usage",
        "attempt_outcome",
        "attempt_closed",
        "observation_gap",
    }
)


class EvidenceError(RuntimeError):
    """Evidence was not written or verified as required."""


class EvidenceCorrupt(EvidenceError):
    """Committed evidence is invalid, missing, or out of sequence."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical_json(value: Any) -> bytes:
    return (
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        + "\n"
    ).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _publish_new(path: Path, data: bytes) -> None:
    """Write, flush, and publish a complete new file without overwriting."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / f".tmp-{uuid4().hex}"
    try:
        with temp.open("xb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        # Creating a hard link is atomic and refuses an existing destination.
        # The temporary name lets readers ignore an unfinished write.
        os.link(temp, path)
    except FileExistsError:
        raise
    except OSError as exc:
        raise EvidenceError(f"could not publish evidence file {path.name}: {exc}") from exc
    finally:
        temp.unlink(missing_ok=True)


class EvidenceJournal:
    """One Attempt's ordered records and content-addressed artifacts.

    A single writer numbers records under a lock. Artifact files are immutable
    and referenced by SHA-256. This is not a tamper-proof store against someone
    who controls the host; it detects accidental alteration and incomplete
    writes and makes a missing final record visible as an unclosed Attempt.
    """

    def __init__(self, root: Path, *, run_id: str, attempt_id: str, sample_id: str):
        self.root = Path(root)
        self.run_id = run_id
        self.attempt_id = attempt_id
        self.sample_id = sample_id
        self.records = self.root / "records"
        self.artifacts = self.root / "artifacts"
        self.root.mkdir(parents=True, exist_ok=False)
        self.records.mkdir()
        self.artifacts.mkdir()
        self._next_seq = 0
        self._previous_sha256: str | None = None
        self._closed = False
        self._lock = threading.Lock()

    def append(self, kind: str, data: dict[str, Any], *, source: str) -> dict[str, Any]:
        if kind not in _KINDS:
            raise ValueError(f"unknown evidence kind: {kind}")
        if not source:
            raise ValueError("evidence source is required")
        if not isinstance(data, dict):
            raise TypeError("evidence data must be an object")
        with self._lock:
            if self._closed:
                raise EvidenceError("cannot append after attempt_closed")
            seq = self._next_seq
            record = {
                "schema": SCHEMA,
                "run_id": self.run_id,
                "attempt_id": self.attempt_id,
                "sample_id": self.sample_id,
                "seq": seq,
                "kind": kind,
                "source": source,
                "observed_at": utc_now(),
                "previous_sha256": self._previous_sha256,
                "data": data,
            }
            raw = canonical_json(record)
            if len(raw) > MAX_RECORD_BYTES:
                raise EvidenceError(
                    f"record {kind!r} is {len(raw)} bytes, above {MAX_RECORD_BYTES}; not truncated"
                )
            path = self.records / f"{seq:08d}.json"
            try:
                _publish_new(path, raw)
            except FileExistsError as exc:
                raise EvidenceCorrupt(f"record already exists: {path.name}") from exc
            self._next_seq += 1
            self._previous_sha256 = sha256_bytes(raw)
            if kind == "attempt_closed":
                self._closed = True
            return record

    def put_artifact(self, data: bytes) -> dict[str, Any]:
        if not isinstance(data, bytes):
            raise TypeError("artifact data must be bytes")
        digest = sha256_bytes(data)
        name = f"{digest}.bin"
        path = self.artifacts / name
        if path.exists():
            if sha256_bytes(path.read_bytes()) != digest:
                raise EvidenceCorrupt(f"existing artifact does not match its name: {name}")
        else:
            try:
                _publish_new(path, data)
            except FileExistsError:
                pass
            if sha256_bytes(path.read_bytes()) != digest:
                raise EvidenceCorrupt(f"artifact does not match its name: {name}")
        return {"sha256": digest, "bytes": len(data), "path": f"artifacts/{name}"}


@dataclass(frozen=True)
class JournalView:
    root: Path
    records: tuple[dict[str, Any], ...]
    pending_writes: tuple[str, ...]

    @property
    def closed(self) -> bool:
        return bool(self.records and self.records[-1]["kind"] == "attempt_closed")

    def of_kind(self, kind: str) -> list[dict[str, Any]]:
        return [record for record in self.records if record["kind"] == kind]


def read_journal(root: Path) -> JournalView:
    """Reopen committed records, rejecting gaps, broken chains, and edits."""
    root = Path(root)
    records_dir = root / "records"
    if not records_dir.is_dir():
        raise EvidenceCorrupt(f"missing records directory: {records_dir}")
    committed: dict[int, Path] = {}
    pending: list[str] = []
    for path in sorted(records_dir.iterdir()):
        if _TEMP_NAME.match(path.name):
            pending.append(path.name)
            continue
        match = _RECORD_NAME.match(path.name)
        if not match:
            raise EvidenceCorrupt(f"unexpected file in records directory: {path.name}")
        seq = int(match.group(1))
        if seq in committed:
            raise EvidenceCorrupt(f"duplicate record sequence: {seq}")
        committed[seq] = path
    expected = list(range(len(committed)))
    if sorted(committed) != expected:
        raise EvidenceCorrupt(
            f"record sequence gap: found {sorted(committed)}, expected {expected}"
        )

    records: list[dict[str, Any]] = []
    previous: str | None = None
    identity: tuple[str, str, str] | None = None
    closed = False
    for seq in expected:
        path = committed[seq]
        raw = path.read_bytes()
        try:
            record = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EvidenceCorrupt(f"invalid JSON in {path.name}: {exc}") from exc
        if not isinstance(record, dict):
            raise EvidenceCorrupt(f"{path.name} is not a record object")
        if record.get("schema") != SCHEMA:
            raise EvidenceCorrupt(f"{path.name} has an unexpected schema")
        if record.get("seq") != seq:
            raise EvidenceCorrupt(f"{path.name} has an unexpected sequence")
        if record.get("kind") not in _KINDS or not record.get("source"):
            raise EvidenceCorrupt(f"{path.name} has an invalid kind or source")
        if not isinstance(record.get("data"), dict) or not record.get("observed_at"):
            raise EvidenceCorrupt(f"{path.name} has invalid data or timestamp")
        if record.get("previous_sha256") != previous:
            raise EvidenceCorrupt(f"hash chain mismatch at sequence {seq}")
        current_identity = (record.get("run_id"), record.get("attempt_id"), record.get("sample_id"))
        if any(not isinstance(part, str) for part in current_identity):
            raise EvidenceCorrupt(f"missing identity at sequence {seq}")
        if identity is None:
            identity = current_identity  # type: ignore[assignment]
        elif current_identity != identity:
            raise EvidenceCorrupt(f"identity changed at sequence {seq}")
        if closed:
            raise EvidenceCorrupt(f"record {seq} appears after attempt_closed")
        if record["kind"] == "attempt_closed":
            closed = True
        records.append(record)
        previous = sha256_bytes(raw)
    return JournalView(root=root, records=tuple(records), pending_writes=tuple(pending))


def read_artifact(journal_root: Path, ref: dict[str, Any]) -> bytes:
    """Read a referenced artifact and verify its recorded size and hash."""
    relative = ref.get("path")
    if not isinstance(relative, str):
        raise EvidenceCorrupt("artifact reference has no path")
    path = Path(journal_root) / relative
    root = Path(journal_root).resolve()
    if path.resolve().parent != (root / "artifacts").resolve():
        raise EvidenceCorrupt(f"artifact path escapes the artifacts directory: {relative}")
    if not path.is_file():
        raise EvidenceCorrupt(f"referenced artifact is missing: {relative}")
    data = path.read_bytes()
    if len(data) != ref.get("bytes") or sha256_bytes(data) != ref.get("sha256"):
        raise EvidenceCorrupt(f"artifact content does not match its reference: {relative}")
    return data


def _jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def error_fields(exc: BaseException) -> dict[str, Any]:
    message = str(exc)
    limit = 4096
    return {
        "error_type": type(exc).__name__,
        "message": message[:limit],
        "message_truncated": len(message) > limit,
    }


class EvidenceModel(Model):
    """Record host model-boundary facts before work proceeds across the boundary.

    The request is committed before the wrapped model runs. A returned output
    is committed before it is handed back to the sandbox bridge. If a required
    record cannot be written, the output is not released as if recording had
    succeeded. Provider-internal retries are not separately represented here;
    Inspect's own model events remain a cross-check for the overall call.
    """

    def __init__(self, wrapped: Model, journal: EvidenceJournal):
        super().__init__(wrapped.api, wrapped.config, getattr(wrapped, "model_args", None))
        self._role = wrapped.role
        self._explicit_base_url = wrapped.explicit_base_url
        self.journal = journal

    async def generate(self, input: Any, *args: Any, **kwargs: Any) -> Any:
        recorded_input = input if isinstance(input, str) else _jsonable(input)
        self.journal.append(
            "model_requested",
            {"model": self.name, "input": recorded_input},
            source="host_model_wrapper",
        )
        try:
            output = await super().generate(input, *args, **kwargs)
        except BaseException as exc:
            self.journal.append(
                "model_failed",
                {"model": self.name, **error_fields(exc)},
                source="host_model_wrapper",
            )
            raise
        self.journal.append(
            "model_completed",
            {
                "model": self.name,
                "output": _jsonable(output),
                "output_error": output.error,
            },
            source="host_model_wrapper",
        )
        return output


def evidence_model(wrapped: Model, journal: EvidenceJournal) -> EvidenceModel:
    """Construct the wrapper without changing the configured model provider."""
    return EvidenceModel(wrapped, journal)


__all__ = [
    "EvidenceCorrupt",
    "EvidenceError",
    "EvidenceJournal",
    "EvidenceModel",
    "JournalView",
    "SCHEMA",
    "canonical_json",
    "error_fields",
    "evidence_model",
    "read_artifact",
    "read_journal",
    "sha256_bytes",
    "utc_now",
]
