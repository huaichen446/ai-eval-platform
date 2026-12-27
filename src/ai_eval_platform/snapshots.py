"""Best-effort host-side snapshots adapted from the validated M0.4 probe.

The host invokes Docker directly and runs only the image's fixed tar reader,
not the sandbox command service or any SUT output. Nothing is mounted into the
container. A snapshot is a copy at a point in time, not an atomic final-state
guarantee.
"""

from __future__ import annotations

import io
import posixpath
import subprocess
import tarfile
import threading
from pathlib import PurePosixPath
from typing import Any, Callable
from uuid import uuid4

from .recorder import EvidenceJournal, sha256_bytes, utc_now

DOCKER = "docker"
WORKSPACE = "/workspace"
MAX_ARCHIVE_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024


def _short_error(exc: BaseException, limit: int = 1024) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text[:limit]


def _member_name(name: str) -> str | None:
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        return None
    return path.as_posix()


def _kind_name(member: tarfile.TarInfo) -> str:
    if member.issym():
        return "symlink"
    if member.islnk():
        return "hardlink"
    if member.isfifo():
        return "fifo"
    if member.ischr() or member.isblk():
        return "device"
    return f"tar_type_{member.type!r}"


def _data_from_archive(
    journal: EvidenceJournal,
    archive: bytes,
    *,
    component: str,
    requested_path: str,
    captured_at: str,
    archive_bytes: int,
    archive_sha256: str,
) -> dict[str, Any]:
    """Persist regular-file contents from a tar stream without extracting it."""
    data: dict[str, Any] = {
        "component": component,
        "requested_path": requested_path,
        "capture_id": uuid4().hex,
        "status": "captured",
        "reason": None,
        "archive_bytes": archive_bytes,
        "archive_sha256": archive_sha256,
        "files": [],
        "directories": [],
        "skipped": [],
    }
    total = 0
    reasons: list[str] = []
    if archive_bytes > MAX_ARCHIVE_BYTES:
        data.update(
            status="incomplete",
            reason=f"archive exceeds {MAX_ARCHIVE_BYTES} bytes; contents not parsed",
        )
        return data
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            for member in tar:
                name = _member_name(member.name)
                if name is None:
                    data["skipped"].append(
                        {
                            "member": member.name[:512],
                            "kind": _kind_name(member),
                            "reason": "unsafe name",
                        }
                    )
                    reasons.append("unsafe archive member name")
                    continue
                if member.isdir():
                    data["directories"].append(name)
                    continue
                if not member.isfile():
                    data["skipped"].append(
                        {"member": name, "kind": _kind_name(member), "reason": "not a regular file"}
                    )
                    reasons.append("encountered a non-regular member")
                    continue
                if member.size < 0 or member.size > MAX_FILE_BYTES:
                    data["skipped"].append(
                        {
                            "member": name,
                            "kind": "regular",
                            "size": member.size,
                            "reason": "file limit",
                        }
                    )
                    reasons.append("regular file exceeds per-file limit")
                    continue
                if total + member.size > MAX_TOTAL_BYTES:
                    data["skipped"].append(
                        {
                            "member": name,
                            "kind": "regular",
                            "size": member.size,
                            "reason": "total limit",
                        }
                    )
                    reasons.append("regular files exceed total limit")
                    continue
                stream = tar.extractfile(member)
                if stream is None:
                    data["skipped"].append(
                        {
                            "member": name,
                            "kind": "regular",
                            "size": member.size,
                            "reason": "no body",
                        }
                    )
                    reasons.append("regular file has no readable body")
                    continue
                content = stream.read(member.size + 1)
                if len(content) != member.size:
                    data["skipped"].append(
                        {
                            "member": name,
                            "kind": "regular",
                            "size": member.size,
                            "reason": "short body",
                        }
                    )
                    reasons.append("regular file body was shorter than its header")
                    continue
                ref = journal.put_artifact(content)
                data["files"].append(
                    {
                        "member": name,
                        "bytes": len(content),
                        "sha256": ref["sha256"],
                        "artifact": ref,
                    }
                )
                total += len(content)
    except (tarfile.TarError, OSError, ValueError) as exc:
        data.update(status="unavailable", reason=f"invalid archive: {_short_error(exc)}")
        return data
    data["regular_bytes"] = total
    if reasons:
        data.update(status="incomplete", reason="; ".join(dict.fromkeys(reasons)))
    return data


def record_snapshot(
    journal: EvidenceJournal,
    container: str,
    requested_path: str,
    *,
    component: str,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Capture one path and append an explicit captured, incomplete, or unavailable record."""
    captured_at = utc_now()
    data: dict[str, Any]
    if not requested_path.startswith("/") or "\x00" in requested_path:
        data = {
            "component": component,
            "requested_path": requested_path,
            "capture_id": uuid4().hex,
            "status": "unavailable",
            "reason": "snapshot path must be absolute and contain no NUL",
        }
    else:
        parent, name = posixpath.split(requested_path)
        if not name or name in {".", ".."}:
            data = {
                "component": component,
                "requested_path": requested_path,
                "capture_id": uuid4().hex,
                "status": "unavailable",
                "reason": "snapshot path has no file name",
            }
            data["captured_at"] = captured_at
            return journal.append("snapshot", data, source="host_docker_archive")
        try:
            result = subprocess.run(
                [
                    DOCKER,
                    "exec",
                    "--user",
                    "10001:10001",
                    container,
                    "/usr/bin/tar",
                    "-C",
                    parent,
                    "-cf",
                    "-",
                    name,
                ],
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            result = None
            data = {
                "component": component,
                "requested_path": requested_path,
                "capture_id": uuid4().hex,
                "status": "unavailable",
                "reason": f"host archive capture exceeded {timeout} seconds",
            }
        except OSError as exc:
            result = None
            data = {
                "component": component,
                "requested_path": requested_path,
                "capture_id": uuid4().hex,
                "status": "unavailable",
                "reason": _short_error(exc),
            }
        else:
            if result.returncode != 0:
                detail = result.stderr.decode("utf-8", errors="replace").strip()[:1024]
                data = {
                    "component": component,
                    "requested_path": requested_path,
                    "capture_id": uuid4().hex,
                    "status": "unavailable",
                    "reason": f"host archive read failed with exit {result.returncode}: {detail}",
                }
            else:
                data = _data_from_archive(
                    journal,
                    result.stdout,
                    component=component,
                    requested_path=requested_path,
                    captured_at=captured_at,
                    archive_bytes=len(result.stdout),
                    archive_sha256=sha256_bytes(result.stdout),
                )
    data["captured_at"] = captured_at
    return journal.append("snapshot", data, source="host_docker_archive")


class HostSnapshotter(threading.Thread):
    """Periodically snapshot workspace and, once assigned, native trajectory."""

    def __init__(
        self,
        journal: EvidenceJournal,
        container: str,
        *,
        trajectory_path: Callable[[], str | None] | None = None,
        interval: float = 0.5,
        capture_timeout: float = 4.0,
        max_ticks: int = 1200,
    ):
        super().__init__(daemon=True, name="m0-host-snapshotter")
        self.journal = journal
        self.container = container
        self.trajectory_path = trajectory_path
        self.interval = interval
        self.capture_timeout = capture_timeout
        self.max_ticks = max_ticks
        self.errors: list[dict[str, str]] = []
        self._stop_event = threading.Event()
        self._ticks = 0
        self._lock = threading.Lock()

    def _trajectory(self) -> str | None:
        if self.trajectory_path is None:
            return None
        try:
            path = self.trajectory_path()
        except Exception as exc:
            self.errors.append({"component": "trajectory_path", "error": _short_error(exc)})
            return None
        return path if isinstance(path, str) and path else None

    def capture_once(self, *, final: bool = False) -> None:
        """Capture both components synchronously; also used for the final attempt."""
        targets: list[tuple[str, str]] = [("workspace", WORKSPACE)]
        trajectory = self._trajectory()
        if trajectory:
            targets.append(("trajectory", trajectory))
        for component, path in targets:
            try:
                record_snapshot(
                    self.journal,
                    self.container,
                    path,
                    component=component,
                    timeout=self.capture_timeout,
                )
            except Exception as exc:
                self.errors.append(
                    {
                        "component": component,
                        "phase": "final" if final else "periodic",
                        "error": _short_error(exc),
                    }
                )

    def run(self) -> None:
        while not self._stop_event.is_set() and self._ticks < self.max_ticks:
            self.capture_once()
            self._ticks += 1
            if self.errors:
                break
            if self._stop_event.wait(self.interval):
                break
        if not self._stop_event.is_set() and self._ticks >= self.max_ticks:
            try:
                self.journal.append(
                    "observation_gap",
                    {
                        "component": "periodic_snapshots",
                        "reason": "snapshot tick budget reached",
                        "ticks": self._ticks,
                    },
                    source="host_snapshotter",
                )
            except Exception as exc:
                self.errors.append({"component": "snapshotter", "error": _short_error(exc)})

    def stop_and_join(self, timeout: float = 12.0) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=timeout)
        if self.is_alive():
            self.errors.append({"component": "snapshotter", "error": "capture thread did not stop"})


__all__ = [
    "HostSnapshotter",
    "MAX_ARCHIVE_BYTES",
    "MAX_FILE_BYTES",
    "MAX_TOTAL_BYTES",
    "record_snapshot",
]
