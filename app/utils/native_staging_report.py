"""Read-only logical-size inventory for native export recovery diagnostics."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import stat
from tempfile import gettempdir

from app.utils.temp_cleanup import inspect_stale_native_jobs, NATIVE_TEMP_PREFIXES
from app.utils.native_staging_owner import native_staging_job_id


@dataclass(frozen=True)
class StagingUsage:
    logical_bytes: int
    files: int
    complete: bool
    entries_examined: int


def measure_staging_usage(directory: Path, *, max_entries: int = 10000,
                          max_depth: int = 32) -> StagingUsage:
    """Count regular file lengths; never read contents or follow known links.

    Best-effort metadata snapshot, not allocated or reclaimable disk space.
    Hard links count once per pathname. Inaccessible, linked, special or
    truncated trees are marked incomplete. Concurrent changes can race any
    pathname-based metadata scan; no result is suitable as deletion authority.
    """
    if max_entries < 1 or max_depth < 0:
        raise ValueError("Invalid staging inventory limits")
    total = files = examined = 0
    complete = True
    pending = [(directory, 0)]
    while pending:
        folder, depth = pending.pop()
        try:
            info = folder.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                complete = False
                continue
            for child in folder.iterdir():
                if examined >= max_entries:
                    return StagingUsage(total, files, False, examined)
                examined += 1
                try:
                    info = child.lstat()
                except OSError:
                    complete = False
                    continue
                if (stat.S_ISLNK(info.st_mode)
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    complete = False
                elif stat.S_ISREG(info.st_mode):
                    total += info.st_size
                    files += 1
                elif stat.S_ISDIR(info.st_mode) and depth < max_depth:
                    pending.append((child, depth + 1))
                else:
                    complete = False
        except OSError:
            complete = False
    return StagingUsage(total, files, complete, examined)


def build_native_staging_report(*, max_age_days: float = 2.0, root: Path | None = None,
                                max_entries: int = 10000) -> dict:
    """Return a bounded size estimate for the observed stale job groups."""
    root = root if root is not None else Path(gettempdir())
    remaining = max_entries
    if remaining < 1:
        raise ValueError("Invalid staging inventory limit")
    result = {
        "schema": 1,
        "root": str(root),
        "read_only": True,
        "deletion_authorized": False,
        "size_basis": "logical_file_lengths_not_reclaimable_space",
        "scope": "observed_system_temp_jobs_only",
        "jobs": [],
        "observed_logical_bytes": 0,
        "observed_size_complete": True,
    }
    # An unreadable root is not evidence that there are no stale jobs.
    try:
        root_info = root.lstat()
        if (not stat.S_ISDIR(root_info.st_mode)
                or getattr(root_info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError("Not a regular directory")
        # Verify enumeration, without collecting an unbounded list here.
        next(iter(root.iterdir()), None)
    except OSError:
        result["observed_size_complete"] = False
        result["root_unavailable"] = True
        return result
    for job in inspect_stale_native_jobs(max_age_days, root):
        row = {"job_id": job.job_id, "status": job.status, "members": [],
               "logical_bytes": 0, "size_complete": True}
        for member in job.members:
            usage = (measure_staging_usage(member.directory, max_entries=remaining)
                     if remaining else StagingUsage(0, 0, False, 0))
            remaining -= usage.entries_examined
            row["members"].append({
                "directory": str(member.directory), "stale": member.stale,
                "owner": member.owner, "worker": member.worker,
                "children": dict(member.children), "logical_bytes": usage.logical_bytes,
                "files": usage.files, "size_complete": usage.complete,
            })
            row["logical_bytes"] += usage.logical_bytes
            row["size_complete"] &= usage.complete
        result["jobs"].append(row)
        result["observed_logical_bytes"] += row["logical_bytes"]
        result["observed_size_complete"] &= row["size_complete"]
    return result


def manual_review_candidates(report: dict) -> tuple[tuple[Path, str], ...]:
    """List observed folders for manual inspection, never for automatic removal."""
    candidates = []
    if report.get("root_unavailable"):
        return ()
    for job in report.get("jobs", ()):
        job_id = job.get("job_id")
        if (not job_id or job.get("status") != "no_running_recorded_process_observed"
                or not job.get("size_complete")):
            continue
        members = job.get("members", ())
        if not members or not all(member.get("stale") and member.get("size_complete")
                                  for member in members):
            continue
        candidates.extend((Path(member["directory"]), job_id) for member in members)
    return tuple(candidates)


def validate_manual_review_directory(report: dict, directory: Path, job_id: str,
                                     *, root: Path | None = None) -> bool:
    """Check a freshly observed direct child before opening it in Explorer.

    This is not a deletion authorization or an atomic ownership check.
    """
    root = root if root is not None else Path(gettempdir())
    if (directory.parent != root or not directory.name.startswith(NATIVE_TEMP_PREFIXES)
            or (directory, job_id) not in manual_review_candidates(report)):
        return False
    try:
        for path in (root, directory):
            info = path.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return False
        return native_staging_job_id(directory) == job_id
    except OSError:
        return False
