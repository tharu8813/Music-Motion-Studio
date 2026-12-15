"""Small, bounded-output subprocess runner for export metadata probes."""
from __future__ import annotations

from concurrent.futures import CancelledError
import logging
import subprocess
from threading import Event, Thread
from time import monotonic, sleep

from app.utils.subprocess_utils import hidden_process_kwargs
from app.utils.native_staging_owner import record_scoped_process


LOGGER = logging.getLogger(__name__)


def _reap_probe(process: subprocess.Popen) -> None:
    """Retain caller ownership until the child has actually stopped."""
    warned = False
    while process.poll() is None:
        try:
            process.kill()
            process.wait(timeout=3.0)
        except (OSError, subprocess.TimeoutExpired):
            # A failed kill/wait can race with normal exit. Verify rather than
            # letting the caller release staging while the child is still alive.
            pass
        if process.poll() is not None:
            break
        if not warned:
            LOGGER.error("Probe PID %s shutdown unconfirmed; retaining ownership and retrying", process.pid)
            warned = True
        sleep(0.25)


def run_probe(arguments: list[str], *, cancel_event: Event, timeout: float = 180,
              output_limit: int = 65536) -> subprocess.CompletedProcess:
    """Drain both pipes, retain bounded tails, and reap on cancellation/timeout."""
    if cancel_event.is_set():
        raise CancelledError()
    buffers = [bytearray(), bytearray()]

    def drain(pipe, buffer):
        with pipe:
            while chunk := pipe.read(4096):
                buffer.extend(chunk)
                if len(buffer) > output_limit:
                    del buffer[:-output_limit]

    with subprocess.Popen(arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          **hidden_process_kwargs()) as process:
        started = []
        try:
            record_scoped_process(process, "probe")
            readers = [Thread(target=drain, args=(pipe, buffer), daemon=True)
                       for pipe, buffer in zip((process.stdout, process.stderr), buffers)]
            for reader in readers:
                reader.start()
                started.append(reader)
            deadline = monotonic() + timeout
            while process.poll() is None:
                if cancel_event.is_set():
                    raise CancelledError()
                if monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(arguments, timeout)
                cancel_event.wait(0.05)
            if cancel_event.is_set():
                raise CancelledError()
        finally:
            _reap_probe(process)
            # Never close or unwind the Popen context while a reader owns a
            # pipe. Only join readers whose start succeeded.
            warned = False
            for reader in started:
                while True:
                    reader.join(timeout=1.0)
                    if not reader.is_alive():
                        break
                    if not warned:
                        LOGGER.warning("Probe output reader still active; retaining pipe ownership")
                        warned = True
        return subprocess.CompletedProcess(arguments, process.returncode,
                                           bytes(buffers[0]), bytes(buffers[1]))
