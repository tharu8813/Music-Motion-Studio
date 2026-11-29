"""Read-only process identity hints for private native export staging.

An owner record is diagnostic, not an authorization to delete files. Child
processes may outlive their parent and an abrupt stop may omit a marker.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
from pathlib import Path
import stat
import time

LOGGER = logging.getLogger(__name__)
OWNER_FILE = ".mms-owner.json"
WORKER_FILE = ".mms-worker.json"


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


def record_native_staging_process(directory: Path, *, worker_pid: int | None = None) -> None:
    """Best-effort exclusive marker in a directory newly owned by the caller."""
    name = OWNER_FILE if worker_pid is None else WORKER_FILE
    pid = os.getpid() if worker_pid is None else worker_pid
    try:
        identity, _ = _windows_process_identity(pid)
        payload = {
            "schema": 1,
            "directory": directory.name,
            "role": "owner" if worker_pid is None else "worker",
            "pid": pid,
            "creation_filetime": identity,
            "recorded_unix_ns": time.time_ns(),
        }
        # No replace: an incomplete marker remains unknown and is not trusted.
        with (directory / name).open("x", encoding="utf-8") as writer:
            json.dump(payload, writer, separators=(",", ":"))
            writer.flush()
            os.fsync(writer.fileno())
    except (OSError, ValueError, TypeError):
        LOGGER.warning("Cannot record native staging process: %s", directory, exc_info=True)


def observe_native_staging_process(directory: Path, *, worker: bool = False) -> str:
    """Conservatively classify a marker; never assert that a directory is safe."""
    path = directory / (WORKER_FILE if worker else OWNER_FILE)
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 4096
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return "unknown"
        with path.open("rb") as reader:
            raw = reader.read(4097)
        if len(raw) > 4096:
            return "unknown"
        data = json.loads(raw)
        if (not isinstance(data, dict) or data.get("schema") != 1
                or data.get("directory") != directory.name
                or data.get("role") != ("worker" if worker else "owner")
                or type(data.get("pid")) is not int or not 0 < data["pid"] <= 0xFFFFFFFF
                or type(data.get("creation_filetime")) is not int or data["creation_filetime"] <= 0
                or type(data.get("recorded_unix_ns")) is not int or data["recorded_unix_ns"] <= 0):
            return "unknown"
        identity, state = _windows_process_identity(data["pid"])
        if identity is not None and identity != data["creation_filetime"]:
            return "pid_reused"
        if identity == data["creation_filetime"]:
            return state
        return "not_observed" if state == "not_observed" else "unknown"
    except (OSError, ValueError, TypeError):
        return "unknown"
