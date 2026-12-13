"""Contain developer validation commands, including their descendant processes.

The launcher waits for a pipe token before starting the command, so assignment
to the Windows job happens before any descendants can be created.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import subprocess
import sys


_LAUNCHER = (
    "import subprocess,sys;"
    "token=sys.stdin.buffer.read(1);"
    "sys.exit(subprocess.call(sys.argv[1:],stdin=subprocess.DEVNULL)"
    " if token==b'1' else 125)"
)


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
    )]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class WindowsValidationJob:
    """Own a non-inheritable job handle; close terminates all assigned processes."""

    def __init__(self):
        if sys.platform != "win32":
            raise RuntimeError("Windows validation job requires Windows")
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        api.CreateJobObjectW.restype = wintypes.HANDLE
        api.SetInformationJobObject.argtypes = (
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        api.SetInformationJobObject.restype = wintypes.BOOL
        api.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        api.OpenProcess.restype = wintypes.HANDLE
        api.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        api.AssignProcessToJobObject.restype = wintypes.BOOL
        api.CloseHandle.argtypes = (wintypes.HANDLE,)
        api.CloseHandle.restype = wintypes.BOOL
        self.api = api
        self.handle = api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
            if not api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits),
                                               ctypes.sizeof(limits)):
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            self.close()
            raise

    def assign(self, pid):
        # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        process = self.api.OpenProcess(0x0100 | 0x0001, False, pid)
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.api.AssignProcessToJobObject(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.api.CloseHandle(process)

    def close(self):
        if self.handle:
            if not self.api.CloseHandle(self.handle):
                raise ctypes.WinError(ctypes.get_last_error())
            self.handle = None


def run_contained(command, *, cwd, env, stdout, stderr, timeout, check=False,
                  job_factory=WindowsValidationJob, popen=subprocess.Popen):
    """Return a CompletedProcess or raise, closing the job on every exit path.

    If job assignment fails (e.g. incompatible enclosing job), do not launch
    the requested command. No global taskkill or process-name matching.
    """
    job = job_factory()
    child = None
    try:
        child = popen([sys.executable, "-c", _LAUNCHER, *command],
                      cwd=cwd, env=env, stdout=stdout, stderr=stderr,
                      stdin=subprocess.PIPE)
        job.assign(child.pid)
        child.stdin.write(b"1")
        child.stdin.close()
        returncode = child.wait(timeout=timeout)
        if check and returncode:
            raise subprocess.CalledProcessError(returncode, command)
        return subprocess.CompletedProcess(command, returncode)
    finally:
        try:
            job.close()
        finally:
            if child is not None:
                if child.stdin is not None and not child.stdin.closed:
                    child.stdin.close()
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=10)
