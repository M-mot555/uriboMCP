"""``uribo-mcp storage``: show what takes space and, on request, trim it (design D14).

CLI only; nothing here is exposed through MCP so the model never holds a delete tool.
``storage`` is read-only.  ``storage prune`` prints a plan and the amount it would
free unless ``--apply`` is given; with ``--apply`` it takes ``sync.lock`` first and
refuses (exit 2) when a sync owns it.

Course material is never deleted automatically.  The only cache files that go are
*orphans* (no ``attachments.local_path`` points at them) whose bytes are identical to
a file that is still referenced.  Files are never merged by linking: the course
client rewrites an existing path in place, which would change every linked name.
"""

from __future__ import annotations

import filecmp
import hashlib
import os
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from uribo_mcp.config import Settings
from uribo_mcp.db import database
from uribo_mcp.terms import effective_term

SYNC_JOB_DAYS = 30
SCRAPE_LOG_DAYS = 90
ITEM_REVISION_DAYS = 365
JOB_LOG_DAYS = 30
LOG_ROTATE_BYTES = 1024 * 1024
ROTATED_LOG_NAMES = ("scheduler.log",)
ROTATED_LOG_SUFFIX = ".out"
JOB_LOG_NAME = re.compile(r"[0-9a-f]{32}\.log")
HASH_CHUNK = 1024 * 1024

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2


# --- scanning the cache -------------------------------------------------------------------------


@dataclass
class CacheFile:
    path: Path
    size: int
    referenced: bool = False
    attachment_id: int | None = None
    course_id: int | None = None
    sha256: str | None = None  # only filled for files that share a size with another file


@dataclass
class CacheScan:
    root: Path
    files: list[CacheFile] = field(default_factory=list)
    groups: list[list[CacheFile]] = field(default_factory=list)  # identical bytes, 2+ files
    orphans: list[CacheFile] = field(default_factory=list)
    identical_orphans: list[tuple[CacheFile, CacheFile]] = field(default_factory=list)  # (orphan, twin)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _walk_files(root: Path) -> Iterator[tuple[Path, int]]:
    """Regular files under ``root`` (symlinks are neither followed nor counted)."""
    if not root.is_dir():
        return
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                if path.is_symlink():
                    continue
                yield path, path.stat().st_size
            except OSError:
                continue


def _referenced_paths(conn: sqlite3.Connection | None) -> dict[str, tuple[int, int | None]]:
    """Resolved ``local_path`` -> (attachment id, course id) for every attachment row."""
    if conn is None:
        return {}
    referenced: dict[str, tuple[int, int | None]] = {}
    rows = conn.execute(
        "SELECT id, course_id, local_path FROM attachments "
        "WHERE local_path IS NOT NULL AND local_path != '' ORDER BY id"
    )
    for row in rows:
        try:
            key = str(Path(row["local_path"]).resolve())
        except (OSError, ValueError):
            continue
        referenced.setdefault(key, (int(row["id"]), row["course_id"]))
    return referenced


def _course_from_path(root: Path, path: Path) -> int | None:
    """``<cache>/attachments/<course id>/...`` -> course id."""
    parts = path.relative_to(root).parts
    if len(parts) >= 3 and parts[0] == "attachments" and parts[1].isdigit():
        return int(parts[1])
    return None


def scan_cache(cache_dir: Path, conn: sqlite3.Connection | None) -> CacheScan:
    root = cache_dir.resolve()
    scan = CacheScan(root=root)
    referenced = _referenced_paths(conn)
    for path, size in _walk_files(root):
        entry = CacheFile(path=path, size=size)
        hit = referenced.get(str(path))
        if hit is not None:
            entry.referenced = True
            entry.attachment_id, entry.course_id = hit
        else:
            entry.course_id = _course_from_path(root, path)
        scan.files.append(entry)

    by_size: dict[int, list[CacheFile]] = defaultdict(list)
    for entry in scan.files:
        by_size[entry.size].append(entry)
    by_hash: dict[tuple[int, str], list[CacheFile]] = defaultdict(list)
    for same_size in by_size.values():
        if len(same_size) < 2:
            continue
        for entry in same_size:
            try:
                entry.sha256 = _sha256(entry.path)
            except OSError:
                continue
            by_hash[(entry.size, entry.sha256)].append(entry)

    scan.orphans = [entry for entry in scan.files if not entry.referenced]
    for group in by_hash.values():
        if len(group) < 2:
            continue
        scan.groups.append(group)
        twin = next((entry for entry in group if entry.referenced), None)
        if twin is not None:
            scan.identical_orphans.extend((entry, twin) for entry in group if not entry.referenced)
    return scan


# --- reading the database -----------------------------------------------------------------------


@contextmanager
def _read_db(db_path: Path) -> Iterator[sqlite3.Connection | None]:
    """A read-only connection, or ``None`` when there is no database yet (nothing is created)."""
    if not db_path.is_file():
        yield None
        return
    with database(db_path, readonly=True) as conn:
        yield conn


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def db_info(db_path: Path, conn: sqlite3.Connection | None) -> dict[str, int]:
    info = {
        "bytes": _size(db_path),
        "wal_bytes": _size(db_path.with_name(db_path.name + "-wal")),
        "page_count": 0,
        "freelist_count": 0,
    }
    if conn is not None:
        info["page_count"] = int(conn.execute("PRAGMA page_count").fetchone()[0])
        info["freelist_count"] = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    return info


def _table_counts(conn: sqlite3.Connection | None) -> dict[str, int]:
    if conn is None:
        return {}
    names = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        )
    ]
    counts = {}
    for name in names:
        quoted = '"' + name.replace('"', '""') + '"'
        counts[name] = int(conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
    return counts


def _log_files(log_dir: Path) -> list[tuple[Path, int]]:
    return list(_walk_files(log_dir))


# --- `storage` (display) ------------------------------------------------------------------------


def _term_fields(course: sqlite3.Row | None) -> dict[str, Any]:
    if course is None:
        return {"academic_year": None, "term": None, "term_estimated": False}
    return effective_term(course).to_dict()


def storage_report(settings: Settings) -> dict[str, Any]:
    db_path = settings.paths.db_path
    with _read_db(db_path) as conn:
        scan = scan_cache(settings.paths.cache_dir, conn)
        courses = {}
        if conn is not None:
            for row in conn.execute(
                "SELECT id, course_name, idnumber, academic_year, term FROM courses"
            ):
                courses[int(row["id"])] = row
        info = db_info(db_path, conn)
        tables = _table_counts(conn)

    by_course: dict[int | None, dict[str, Any]] = {}
    by_term: dict[tuple[Any, ...], dict[str, Any]] = {}
    by_kind: dict[str, dict[str, Any]] = {}
    for entry in scan.files:
        course = courses.get(entry.course_id) if entry.course_id is not None else None
        term = _term_fields(course)

        slot = by_course.setdefault(
            entry.course_id,
            {
                "course_id": entry.course_id,
                "course_name": course["course_name"] if course is not None else None,
                **term,
                "bytes": 0,
                "files": 0,
            },
        )
        slot["bytes"] += entry.size
        slot["files"] += 1

        key = (term["academic_year"], term["term"], term["term_estimated"])
        slot = by_term.setdefault(key, {**term, "bytes": 0, "files": 0})
        slot["bytes"] += entry.size
        slot["files"] += 1

        ext = entry.path.suffix.lower() or "(none)"
        slot = by_kind.setdefault(ext, {"ext": ext, "bytes": 0, "files": 0})
        slot["bytes"] += entry.size
        slot["files"] += 1

    def largest(rows):
        return sorted(rows, key=lambda row: (-row["bytes"], str(row.get("course_id", row.get("ext", "")))))

    log_files = _log_files(settings.paths.jobs_log_dir)
    return {
        "cache": {"bytes": sum(e.size for e in scan.files), "files": len(scan.files)},
        "by_course": largest(by_course.values()),
        "by_term": sorted(
            by_term.values(),
            key=lambda row: (row["academic_year"] is None, row["academic_year"] or 0, row["term"] or ""),
        ),
        "by_kind": largest(by_kind.values()),
        "duplicates": {
            "groups": len(scan.groups),
            "redundant_bytes": sum(group[0].size * (len(group) - 1) for group in scan.groups),
            "orphan_identical": {
                "files": len(scan.identical_orphans),
                "bytes": sum(orphan.size for orphan, _twin in scan.identical_orphans),
            },
        },
        "orphans": {"files": len(scan.orphans), "bytes": sum(e.size for e in scan.orphans)},
        "db": info,
        "logs": {"files": len(log_files), "bytes": sum(size for _path, size in log_files)},
        "tables": tables,
    }


# --- `storage prune` ----------------------------------------------------------------------------


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _plan_logs(
    log_dir: Path, conn: sqlite3.Connection | None, now: datetime
) -> tuple[list[tuple[Path, int]], list[tuple[Path, int]]]:
    """(job logs to delete, logs to rotate).

    A job log is deleted ``JOB_LOG_DAYS`` after its job finished (``sync_jobs.finished_at``);
    a log whose job row is gone is judged by its mtime; a log whose job has not finished
    is kept.  ``*.out`` and ``scheduler.log`` over 1 MiB are renamed to ``<name>.1``.
    """
    finished: dict[str, Any] = {}
    if conn is not None:
        finished = {row["id"]: row["finished_at"] for row in conn.execute("SELECT id, finished_at FROM sync_jobs")}
    cutoff = now - timedelta(days=JOB_LOG_DAYS)
    delete: list[tuple[Path, int]] = []
    rotate: list[tuple[Path, int]] = []
    if not log_dir.is_dir():
        return delete, rotate
    for path in sorted(log_dir.iterdir()):
        if path.is_symlink() or not path.is_file():
            continue
        size = _size(path)
        if JOB_LOG_NAME.fullmatch(path.name):
            if path.stem in finished:
                ended = _parse_time(finished[path.stem])
            else:
                ended = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            if ended is not None and ended < cutoff:
                delete.append((path, size))
        elif (path.name in ROTATED_LOG_NAMES or path.name.endswith(ROTATED_LOG_SUFFIX)) and size > LOG_ROTATE_BYTES:
            rotate.append((path, size))
    return delete, rotate


def _scrape_log_keep_ids(conn: sqlite3.Connection) -> list[int]:
    """Per source: the newest row and the newest ``ok`` row (F-4 reads both)."""
    keep: set[int] = set()
    for (source,) in conn.execute("SELECT DISTINCT source FROM scrape_log").fetchall():
        for extra in ("", "AND status = 'ok'"):
            row = conn.execute(
                f"SELECT id FROM scrape_log WHERE source = ? {extra} "
                "ORDER BY julianday(run_at) DESC, id DESC LIMIT 1",
                (source,),
            ).fetchone()
            if row is not None:
                keep.add(int(row[0]))
    return sorted(keep)


def _history_statements(conn: sqlite3.Connection, now: datetime) -> list[tuple[str, str, str, list[Any]]]:
    """(kind, count SQL, delete SQL, params) for each table trimmed by ``--history``."""

    def cutoff(days: int) -> str:
        return (now - timedelta(days=days)).isoformat()

    keep = _scrape_log_keep_ids(conn)
    holes = ",".join("?" for _ in keep) or "NULL"
    scrape_where = f"julianday(run_at) < julianday(?) AND id NOT IN ({holes})"
    scrape_params: list[Any] = [cutoff(SCRAPE_LOG_DAYS), *keep]
    jobs_where = "finished_at IS NOT NULL AND julianday(finished_at) < julianday(?)"
    revisions_where = "julianday(detected_at) < julianday(?)"
    return [
        ("sync_jobs", f"SELECT COUNT(*) FROM sync_jobs WHERE {jobs_where}",
         f"DELETE FROM sync_jobs WHERE {jobs_where}", [cutoff(SYNC_JOB_DAYS)]),
        ("scrape_log", f"SELECT COUNT(*) FROM scrape_log WHERE {scrape_where}",
         f"DELETE FROM scrape_log WHERE {scrape_where}", scrape_params),
        ("item_revisions", f"SELECT COUNT(*) FROM item_revisions WHERE {revisions_where}",
         f"DELETE FROM item_revisions WHERE {revisions_where}", [cutoff(ITEM_REVISION_DAYS)]),
    ]


def _vacuum(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        conn.isolation_level = None  # VACUUM cannot run inside a transaction
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def _delete_identical_orphan(scan: CacheScan, orphan: CacheFile, twin: CacheFile) -> str | None:
    """Remove one orphan after re-checking it byte for byte; returns an error text or ``None``."""
    try:
        if scan.root not in orphan.path.parents:
            return "outside the cache directory"
        if orphan.path.is_symlink() or not orphan.path.is_file():
            return "no longer a regular file"
        if twin.path.is_symlink() or not twin.path.is_file():
            return "the identical referenced file is gone"
        if not filecmp.cmp(orphan.path, twin.path, shallow=False):
            return "no longer identical to the referenced file"
        orphan.path.unlink()
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def prune(
    settings: Settings,
    *,
    orphans: bool = False,
    logs: bool = False,
    history: bool = False,
    vacuum: bool = False,
    apply: bool = False,
    now: datetime | None = None,
) -> tuple[dict[str, Any], int]:
    """Plan (or with ``apply``, run) the selected trims; returns ``(json, exit code)``.

    Selecting nothing means orphans + logs + history (``--vacuum`` is always opt-in).
    """
    now = now or datetime.now(UTC)
    if not (orphans or logs or history or vacuum):
        orphans = logs = history = True
    lock: FileLock | None = None
    if apply:
        lock = FileLock(str(settings.paths.lock_path))
        try:
            settings.paths.lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock.acquire(timeout=0)
        except Timeout:
            return (
                {
                    "apply": True,
                    "refused": True,
                    "reason": f"a sync is running ({settings.paths.lock_path}); nothing was changed",
                    "actions": [],
                    "db_before": None,
                    "db_after": None,
                },
                EXIT_REFUSED,
            )
    try:
        return _prune_locked(
            settings, orphans=orphans, logs=logs, history=history, vacuum=vacuum, apply=apply, now=now
        )
    finally:
        if lock is not None:
            lock.release()


def _prune_locked(
    settings: Settings,
    *,
    orphans: bool,
    logs: bool,
    history: bool,
    vacuum: bool,
    apply: bool,
    now: datetime,
) -> tuple[dict[str, Any], int]:
    db_path = settings.paths.db_path
    failed: list[dict[str, str]] = []
    actions: list[dict[str, Any]] = []

    with _read_db(db_path) as conn:
        before = db_info(db_path, conn)
        scan = scan_cache(settings.paths.cache_dir, conn) if orphans else None
        log_delete, log_rotate = _plan_logs(settings.paths.jobs_log_dir, conn, now) if logs else ([], [])
        statements = _history_statements(conn, now) if history and conn is not None else []
        planned_rows = {
            kind: int(conn.execute(count_sql, params).fetchone()[0])
            for kind, count_sql, _delete_sql, params in statements
        } if conn is not None else {}

    if scan is not None:
        removed = [(o, t) for o, t in scan.identical_orphans]
        deleted_bytes = sum(o.size for o, _t in removed)
        count = len(removed)
        if apply:
            count = deleted_bytes = 0
            for orphan, twin in removed:
                error = _delete_identical_orphan(scan, orphan, twin)
                if error is None:
                    count += 1
                    deleted_bytes += orphan.size
                else:
                    failed.append({"kind": "orphan_identical_files", "path": str(orphan.path), "error": error})
        actions.append({"kind": "orphan_identical_files", "count": count, "bytes": deleted_bytes})

    if logs:
        for kind, rows in (("job_logs", log_delete), ("rotated_logs", log_rotate)):
            count, freed = len(rows), sum(size for _path, size in rows)
            if apply:
                count = freed = 0
                for path, size in rows:
                    try:
                        if kind == "job_logs":
                            path.unlink()
                        else:
                            os.replace(path, path.with_name(path.name + ".1"))
                        count += 1
                        freed += size
                    except OSError as exc:
                        failed.append({"kind": kind, "path": str(path), "error": f"{type(exc).__name__}: {exc}"})
            actions.append({"kind": kind, "count": count, "bytes": freed})

    if history:
        for kind, _count_sql, delete_sql, params in statements:
            count = planned_rows.get(kind, 0)
            if apply:
                count = 0
                try:
                    with database(db_path) as writer:
                        count = max(writer.execute(delete_sql, params).rowcount, 0)
                        writer.commit()
                except sqlite3.Error as exc:
                    failed.append({"kind": kind, "error": f"{type(exc).__name__}: {exc}"})
            actions.append({"kind": kind, "count": count, "bytes": None})

    if vacuum:
        estimate = before["freelist_count"] * (before["bytes"] // before["page_count"] if before["page_count"] else 0)
        if apply and db_path.is_file():
            try:
                _vacuum(db_path)
            except sqlite3.Error as exc:
                failed.append({"kind": "vacuum", "error": f"{type(exc).__name__}: {exc}"})
            actions.append({"kind": "vacuum", "count": 1, "bytes": None})
        else:
            actions.append({"kind": "vacuum", "count": 1, "bytes": estimate})

    after = None
    if apply:
        with _read_db(db_path) as conn:
            after = db_info(db_path, conn)
        for action in actions:
            if action["kind"] == "vacuum" and action["bytes"] is None:
                action["bytes"] = max(before["bytes"] + before["wal_bytes"] - after["bytes"] - after["wal_bytes"], 0)

    payload = {
        "apply": apply,
        "actions": actions,
        "db_before": before,
        "db_after": after,
        "failed": failed,
    }
    return payload, (EXIT_FAILED if failed else EXIT_OK)


__all__ = ["prune", "scan_cache", "storage_report"]
