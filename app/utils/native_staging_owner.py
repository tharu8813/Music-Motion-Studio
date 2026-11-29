"""Read-only process identity hints for private native export staging.

An owner record is diagnostic, not an authorization to delete files. Child
processes may outlive their parent and an abrupt stop may omit a marker.
"""
from __future__ import annotations

import ctypes
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4
import json
import logging
import os
import re
from pathlib import Path
import stat
import time

LOGGER = logging.getLogger(__name__)
OWNER_FILE = ".mms-owner.json"
WORKER_FILE = ".mms-worker.json"
CHILD_PREFIX = ".mms-child-"
_CHILD_SCOPE: ContextVar[tuple[Path, str] | None] = ContextVar("native_child_scope", default=None)


@contextmanager
def native_child_scope(directory: Path, job_id: str):
    """Associate synchronous process launches with a private staging root.

    Context is local to the calling thread/task. Executor threads do not
    inherit it automatically; uninstrumented launches are not covered.
    """
    with use_native_child_scope((directory, job_id)):
        yield


def current_native_child_scope() -> tuple[Path, str] | None:
    """Snapshot only the diagnostic association, not the caller's full context."""
    return _CHILD_SCOPE.get()


@contextmanager
def use_native_child_scope(scope: tuple[Path, str] | None):
    """Install the snapshot temporarily, including explicitly unscoped work."""
    token = _CHILD_SCOPE.set(scope)
    try:
        yield
    finally:
        _CHILD_SCOPE.reset(token)


def record_scoped_process(process, role: str) -> None:
    """Read PID only within a diagnostic scope; never block rendering on it."""
    if _CHILD_SCOPE.get() is None:
        return
    try:
        pid = process.pid
        if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            raise ValueError("Invalid child PID")
        record_scoped_child(pid, role)
    except Exception:
        LOGGER.warning("Cannot record scoped child process identity", exc_info=True)


def record_scoped_child(pid: int, role: str) -> None:
    """Best-effort diagnostic record, without command line or source paths."""
    scope = _CHILD_SCOPE.get()
    if scope is None:
        return
    directory, job_id = scope
    try:
        if role not in ("ffmpeg", "probe") or not _valid_job_id(job_id):
            raise ValueError("Invalid native child record")
        identity, _ = _windows_process_identity(pid)
        payload = {
            "schema": 2, "directory": directory.name, "role": role,
            "pid": pid, "creation_filetime": identity,
            "recorded_unix_ns": time.time_ns(), "job_id": job_id,
        }
        with (directory / (CHILD_PREFIX + uuid4().hex + ".json")).open("x", encoding="utf-8") as writer:
            json.dump(payload, writer, separators=(",", ":"))
            writer.flush()
            os.fsync(writer.fileno())
    except (OSError, ValueError, TypeError):
        LOGGER.warning("Cannot record native child process: %s", directory, exc_info=True)



def _windows_process_identity(pid: int) -> tuple[int | None, str]:
    """Return a Windows creation FILETIME and observed liveness, or unknown."""
    if os.name != "nt" or type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
        return None, "unknown"
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel.OpenProcess
    open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_process.restype = wintypes.HANDLE
    close_handle = kernel.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    get_times = kernel.GetProcessTimes
    get_times.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    get_times.restype = wintypes.BOOL
    wait = kernel.WaitForSingleObject
    wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    wait.restype = wintypes.DWORD
    # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, never terminate access.
    handle = open_process(0x00101000, False, pid)
    if not handle:
        return None, "not_observed" if ctypes.get_last_error() == 87 else "unknown"
    try:
        created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not get_times(handle, ctypes.byref(created), ctypes.byref(exited),
                         ctypes.byref(kernel_time), ctypes.byref(user_time)):
            return None, "unknown"
        identity = (created.dwHighDateTime << 32) | created.dwLowDateTime
        state = {0: "exited", 258: "running"}.get(wait(handle, 0), "unknown")
        return identity, state
    finally:
        close_handle(handle)


def record_native_staging_process(directory: Path, *, worker_pid: int | None = None,
                                  job_id: str | None = None) -> None:
    """Best-effort exclusive marker in a directory newly owned by the caller."""
    name = OWNER_FILE if worker_pid is None else WORKER_FILE
    pid = os.getpid() if worker_pid is None else worker_pid
    try:
        identity, _ = _windows_process_identity(pid)
        if job_id is not None and not _valid_job_id(job_id):
            raise ValueError("Invalid native staging job identifier")
        payload = {
            "schema": 2 if job_id is not None else 1,
            "directory": directory.name,
            "role": "owner" if worker_pid is None else "worker",
            "pid": pid,
            "creation_filetime": identity,
            "recorded_unix_ns": time.time_ns(),
        }
        if job_id is not None:
            payload["job_id"] = job_id
        # No replace: an incomplete marker remains unknown and is not trusted.
        with (directory / name).open("x", encoding="utf-8") as writer:
            json.dump(payload, writer, separators=(",", ":"))
            writer.flush()
            os.fsync(writer.fileno())
    except (OSError, ValueError, TypeError):
        LOGGER.warning("Cannot record native staging process: %s", directory, exc_info=True)


def _valid_job_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def _read_marker(directory: Path, *, worker: bool = False,
                 child_path: Path | None = None) -> dict | None:
    path = child_path if child_path is not None else directory / (WORKER_FILE if worker else OWNER_FILE)
    roles = ("ffmpeg", "probe") if child_path is not None else (("worker",) if worker else ("owner",))
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 4096
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return None
        with path.open("rb") as reader:
            raw = reader.read(4097)
        if len(raw) > 4096:
            return None
        data = json.loads(raw)
        if (not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] not in (1, 2)
                or data.get("directory") != directory.name
                or data.get("role") not in roles
                or (child_path is not None and data["schema"] != 2)
                or type(data.get("pid")) is not int or not 0 < data["pid"] <= 0xFFFFFFFF
                or type(data.get("creation_filetime")) is not int or data["creation_filetime"] <= 0
                or (data["schema"] == 2 and not _valid_job_id(data.get("job_id")))
                or type(data.get("recorded_unix_ns")) is not int or data["recorded_unix_ns"] <= 0):
            return None
        return data
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def native_staging_job_id(directory: Path) -> str | None:
    """Return a validated correlation hint, never evidence of ownership."""
    data = _read_marker(directory)
    return data["job_id"] if data is not None and data["schema"] == 2 else None


def observe_native_staging_process(directory: Path, *, worker: bool = False) -> str:
    """Conservatively classify a marker; never assert that a directory is safe."""
    data = _read_marker(directory, worker=worker)
    if data is None:
        return "unknown"
    if worker and data["schema"] == 2 and native_staging_job_id(directory) != data["job_id"]:
        return "unknown"
    return _observe_identity(data)


def _observe_identity(data: dict) -> str:
    try:
        identity, state = _windows_process_identity(data["pid"])
        if identity is not None and identity != data["creation_filetime"]:
            return "pid_reused"
        if identity == data["creation_filetime"]:
            return state
        return "not_observed" if state == "not_observed" else "unknown"
    except (OSError, ValueError, TypeError):
        return "unknown"


def observe_native_staging_children(directory: Path) -> dict[str, int]:
    """Summarize up to 256 recorded children; not a complete process inventory."""
    counts: dict[str, int] = {}
    job_id = native_staging_job_id(directory)
    try:
        seen = 0
        for path in directory.iterdir():
            if not (path.name.startswith(CHILD_PREFIX) and path.name.endswith(".json")):
                continue
            seen += 1
            if seen > 256:
                counts["truncated"] = 1
                break
            data = _read_marker(directory, child_path=path)
            state = (_observe_identity(data) if data is not None and job_id is not None
                     and data["job_id"] == job_id else "unknown")
            counts[state] = counts.get(state, 0) + 1
    except OSError:
        counts["scan_unknown"] = 1
    return counts
