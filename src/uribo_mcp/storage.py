"""``uribo-mcp storage``: show what takes space and, on request, trim it (design D14).

CLI only; nothing here is exposed through MCP so the model never holds a delete tool.
``storage`` is read-only.  ``storage prune`` prints a plan and the amount it would
free unless ``--apply`` is given; with ``--apply`` it takes ``sync.lock`` first and
refuses (exit 2) when a sync owns it.

Course material is never deleted automatically.  The only cache files that go are
*orphans* (no ``attachments.local_path`` points at them) whose bytes are identical to
a file that is still referenced.  Files are never merged by linking: the course
client rewrites an existing path in place, which would change every linked name.

``storage archive --before YYYY{H1|H2} --to DIR`` *moves* (not deletes) the material of
old courses that are no longer synced to another folder, and ``storage restore --from DIR``
brings it back.  What was moved is recorded only in ``DIR/archive-manifest.json``: the next
sync rewrites ``attachments.metadata_json`` wholesale, so nothing is kept there.
"""

from __future__ import annotations

import filecmp
import hashlib
import json
import os
import re
import shutil
import sqlite3
import unicodedata
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from filelock import FileLock, Timeout

from uribo_mcp.config import Settings
from uribo_mcp.db import database
from uribo_mcp.repository import _BEST_SYLLABUS_ROWID, _loads_object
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

MANIFEST_NAME = "archive-manifest.json"
MANIFEST_VERSION = 1
ARCHIVE_FILES_DIR = "files"
CUTOFF_PATTERN = re.compile(r"([0-9]{4})(H[12])")
# Which half of the year a term belongs to (design H2).  Anything else has no half.
HALF_BY_TERM = {
    "前期": 1,
    "第1クォーター": 1,
    "第2クォーター": 1,
    "1Q": 1,
    "2Q": 1,
    "後期": 2,
    "第3クォーター": 2,
    "第4クォーター": 2,
    "3Q": 2,
    "4Q": 2,
}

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
        if entry.size == 0:
            continue  # empty files are all "identical", yet they are markers (``.keep``), not copies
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


def _courses_with_syllabus_term(conn: sqlite3.Connection, columns: str) -> dict[int, dict[str, Any]]:
    """``courses`` rows by id, each with the syllabus' 開講区分 as ``syllabus_term``.

    The syllabus is joined the way ``list_courses`` joins it (same year and
    timetable code, a fetched page first), so that ``effective_term`` follows
    design D6 here too: the course's own term, the syllabus, then the idnumber.
    ``columns`` are ``courses`` columns written as ``c.name``.
    """
    try:
        cursor = conn.execute(
            f"SELECT {columns}, s.fields_json AS syl_fields FROM courses c "
            f"LEFT JOIN syllabi s ON s.rowid = ({_BEST_SYLLABUS_ROWID.format(alias='c')})"
        )
    except sqlite3.OperationalError:  # a database from before the syllabus tables
        cursor = conn.execute(f"SELECT {columns}, NULL AS syl_fields FROM courses c")
    courses: dict[int, dict[str, Any]] = {}
    for row in cursor:
        course = dict(row)
        fields = _loads_object(course.pop("syl_fields")).get("fields")
        course["syllabus_term"] = fields.get("開講区分") if isinstance(fields, dict) else None
        courses[int(course["id"])] = course
    return courses


def _term_fields(course: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any]:
    if course is None:
        return {"academic_year": None, "term": None, "term_estimated": False}
    return effective_term(course).to_dict()


def storage_report(settings: Settings) -> dict[str, Any]:
    db_path = settings.paths.db_path
    with _read_db(db_path) as conn:
        scan = scan_cache(settings.paths.cache_dir, conn)
        courses: dict[int, dict[str, Any]] = {}
        if conn is not None:
            courses = _courses_with_syllabus_term(
                conn, "c.id, c.course_name, c.idnumber, c.academic_year, c.term, c.course_code"
            )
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
    is kept.  ``*.out`` and ``scheduler.log`` over 1 MiB are renamed to ``<name>.1``; their
    size here is the size of the old ``<name>.1`` that the rename overwrites (0 when there is none).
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
            # The renamed file keeps its bytes; what is freed is the old ``.1`` it overwrites.
            previous = path.with_name(path.name + ".1")
            rotate.append((path, 0 if previous.is_symlink() else _size(previous)))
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


def _acquire_sync_lock(settings: Settings) -> FileLock | None:
    """Take ``sync.lock`` without waiting; ``None`` when a sync (or another command) owns it."""
    lock = FileLock(str(settings.paths.lock_path))
    settings.paths.lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return None
    return lock


def _lock_refusal(settings: Settings) -> str:
    return f"a sync is running ({settings.paths.lock_path}); nothing was changed"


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

    Selecting nothing means a plan of orphans + logs + history (``--vacuum`` is always opt-in),
    but ``apply`` then needs an explicit target: it is refused, exit 2, and nothing changes.
    """
    now = now or datetime.now(UTC)
    if not (orphans or logs or history or vacuum):
        if apply:
            return (
                {
                    "apply": True,
                    "refused": True,
                    "reason": (
                        "--apply needs at least one target; choose from --orphans, --logs, --history, "
                        "--vacuum (run without --apply to see the plan for orphans, logs and history); "
                        "nothing was changed"
                    ),
                    "actions": [],
                    "db_before": None,
                    "db_after": None,
                },
                EXIT_REFUSED,
            )
        orphans = logs = history = True
    lock: FileLock | None = None
    if apply:
        lock = _acquire_sync_lock(settings)
        if lock is None:
            return (
                {
                    "apply": True,
                    "refused": True,
                    "reason": _lock_refusal(settings),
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


# --- `storage archive` / `storage restore` -------------------------------------------------------


def _term_rank(academic_year: int | None, term: str | None) -> int | None:
    """Position of a term on a timeline of halves, or ``None`` when it cannot be placed.

    前期 and the first/second quarter are the first half (H1), 後期 and the third/fourth
    quarter the second (H2); anything else (通年, 集中, ...) has no place (design H2).
    """
    if academic_year is None or not term:
        return None
    half = HALF_BY_TERM.get("".join(unicodedata.normalize("NFKC", term).split()))
    if half is None:
        return None
    return academic_year * 2 + half - 1


def _refusal(action: str, apply: bool, reason: str, **extra: Any) -> tuple[dict[str, Any], int]:
    payload: dict[str, Any] = {
        "action": action,
        "apply": apply,
        "refused": True,
        "reason": reason,
        "cutoff": None,
        "dir": None,
        "courses": [],
        "files": 0,
        "bytes": 0,
        "moved": 0,
        "failed": [],
    }
    payload.update(extra)
    return payload, EXIT_REFUSED


def _is_inside(path: Path, root: Path) -> bool:
    return root in path.parents


def _relative_parts(text: Any) -> tuple[str, ...] | None:
    """A manifest path as parts, or ``None`` unless it is a plain relative path with no ``..``."""
    if not isinstance(text, str) or not text:
        return None
    if "\\" in text:  # manifests are written with "/"; a backslash is another OS's separator
        return None
    pure = PurePosixPath(text)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts) or ":" in text:
        return None
    return pure.parts


def _copy_file(source: Path, destination: Path) -> None:
    """Copy through a ``.part`` name so a half-written file never has the final name."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    try:
        shutil.copyfile(source, partial)
        try:
            shutil.copystat(source, partial)
        except OSError:
            pass  # a drive that cannot keep timestamps is still a good copy
        os.replace(partial, destination)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def _prune_empty_dirs(start: Path, stop: Path) -> None:
    """Remove ``start`` and its parents while they are empty, never ``stop`` or above."""
    current = start
    while current != stop and stop in current.parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _discard(path: Path, stop: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return
    _prune_empty_dirs(path.parent, stop)


def _load_manifest(directory: Path) -> dict[str, Any]:
    """The archive's record file, or an empty one; ``ValueError`` when it cannot be trusted."""
    path = directory / MANIFEST_NAME
    if not path.exists():
        return {"version": MANIFEST_VERSION, "entries": {}}
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path} cannot be read: {exc}") from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("version") != MANIFEST_VERSION
        or not isinstance(manifest.get("entries"), dict)
    ):
        raise ValueError(f"{path} is not an archive manifest this version understands")
    return manifest


def _write_manifest(directory: Path, manifest: dict[str, Any]) -> None:
    """Replace the record file in one step so a crash leaves the old or the new, never half."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / MANIFEST_NAME
    partial = path.with_name(path.name + ".part")
    try:
        partial.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(partial, path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def _entry_order(item: tuple[str, Any]) -> tuple[int, str]:
    key = item[0]
    return (int(key), key) if key.isdigit() else (1 << 62, key)


@dataclass
class _Candidate:
    attachment_id: int
    course_id: int
    stored_path: str  # exactly what attachments.local_path holds
    source: Path
    rel: str  # POSIX path below the cache directory
    size: int


@dataclass
class _ArchivePlan:
    candidates: list[_Candidate] = field(default_factory=list)
    courses: dict[int, dict[str, Any]] = field(default_factory=dict)
    excluded: dict[str, int] = field(default_factory=dict)
    failed: list[dict[str, Any]] = field(default_factory=list)


def _plan_archive(cache_root: Path, conn: sqlite3.Connection | None, cutoff_rank: int) -> _ArchivePlan:
    """Cache files of unavailable courses whose term lies strictly before the cutoff."""
    plan = _ArchivePlan()
    if conn is None:
        return plan
    courses = _courses_with_syllabus_term(
        conn, "c.id, c.course_name, c.idnumber, c.academic_year, c.term, c.course_code, c.available"
    )
    attachments = conn.execute(
        "SELECT id, course_id, local_path FROM attachments "
        "WHERE local_path IS NOT NULL AND local_path != '' ORDER BY id"
    ).fetchall()

    resolved: dict[int, Path] = {}
    users: dict[str, int] = defaultdict(int)
    for row in attachments:
        try:
            path = Path(row["local_path"]).resolve()
        except (OSError, ValueError):
            continue
        resolved[int(row["id"])] = path
        users[str(path)] += 1

    excluded_courses: dict[str, set[int]] = defaultdict(set)
    for row in attachments:
        attachment_id = int(row["id"])
        course = courses.get(int(row["course_id"])) if row["course_id"] is not None else None
        path = resolved.get(attachment_id)
        if course is None or path is None or not _is_inside(path, cache_root):
            continue
        try:
            if Path(row["local_path"]).is_symlink() or not path.is_file():
                continue
            size = path.stat().st_size
        except OSError:
            continue

        course_id = int(course["id"])
        term = effective_term(course)
        if course["available"] != 0:
            excluded_courses["available"].add(course_id)
            continue
        rank = _term_rank(term.academic_year, term.term)
        if rank is None:
            excluded_courses["term_unknown"].add(course_id)
            continue
        if rank >= cutoff_rank:
            excluded_courses["not_older"].add(course_id)
            continue
        if users[str(path)] > 1:
            plan.failed.append(
                {
                    "kind": "shared_file",
                    "attachment_id": attachment_id,
                    "path": str(path),
                    "error": "several attachments use this file; left in place",
                }
            )
            continue

        plan.candidates.append(
            _Candidate(
                attachment_id=attachment_id,
                course_id=course_id,
                stored_path=row["local_path"],
                source=path,
                rel=path.relative_to(cache_root).as_posix(),
                size=size,
            )
        )
        slot = plan.courses.setdefault(
            course_id,
            {
                "course_id": course_id,
                "course_name": course["course_name"],
                **term.to_dict(),
                "files": 0,
                "bytes": 0,
            },
        )
        slot["files"] += 1
        slot["bytes"] += size
    plan.excluded = {reason: len(ids) for reason, ids in sorted(excluded_courses.items())}
    return plan


def _undo_archive(
    conn: sqlite3.Connection,
    candidate: _Candidate,
    destination: Path,
    destination_dir: Path,
    manifest: dict[str, Any],
    *,
    database_changed: bool,
) -> None:
    """Put one half-finished move back the way it was (the original file was never removed)."""
    if database_changed:
        try:
            conn.execute(
                "UPDATE attachments SET local_path=? WHERE id=? AND local_path=?",
                (candidate.stored_path, candidate.attachment_id, str(destination)),
            )
            conn.commit()
        except sqlite3.Error:
            pass
    manifest["entries"].pop(str(candidate.attachment_id), None)
    try:
        _write_manifest(destination_dir, manifest)
    except OSError:
        pass
    _discard(destination, destination_dir)


def _archive_one(
    conn: sqlite3.Connection,
    candidate: _Candidate,
    destination_dir: Path,
    manifest: dict[str, Any],
    now: datetime,
) -> str | None:
    """Copy -> verify sha256 -> record -> point the row at the copy -> delete the original.

    Returns an error text (the original is then still where it was) or ``None``.
    """
    key = str(candidate.attachment_id)
    if key in manifest["entries"]:
        return "this attachment already has an entry in the archive manifest; left in place"
    destination = destination_dir / ARCHIVE_FILES_DIR / key / candidate.source.name
    try:
        expected = _sha256(candidate.source)
        _copy_file(candidate.source, destination)
        if _sha256(destination) != expected:
            _discard(destination, destination_dir)
            return "sha256 of the copy does not match the original; the original was kept"
    except OSError as exc:
        _discard(destination, destination_dir)
        return f"{type(exc).__name__}: {exc}"

    manifest["entries"][key] = {
        "attachment_id": candidate.attachment_id,
        "course_id": candidate.course_id,
        "original_rel": candidate.rel,
        "original_path": str(candidate.source),
        "archived_rel": destination.relative_to(destination_dir).as_posix(),
        "sha256": expected,
        "size_bytes": candidate.size,
        "archived_at": now.isoformat(),
    }
    try:
        _write_manifest(destination_dir, manifest)
    except OSError as exc:
        _undo_archive(conn, candidate, destination, destination_dir, manifest, database_changed=False)
        return f"the manifest could not be written ({type(exc).__name__}: {exc}); the original was kept"

    try:
        changed = conn.execute(
            "UPDATE attachments SET local_path=? WHERE id=? AND local_path=?",
            (str(destination), candidate.attachment_id, candidate.stored_path),
        ).rowcount
        conn.commit()
    except sqlite3.Error as exc:
        _undo_archive(conn, candidate, destination, destination_dir, manifest, database_changed=False)
        return f"{type(exc).__name__}: {exc}"
    if changed != 1:
        _undo_archive(conn, candidate, destination, destination_dir, manifest, database_changed=False)
        return "the attachment's local_path changed while archiving; the original was kept"

    try:
        candidate.source.unlink()
    except OSError as exc:
        _undo_archive(conn, candidate, destination, destination_dir, manifest, database_changed=True)
        return f"the original could not be removed ({type(exc).__name__}: {exc}); it was kept"
    return None


def archive(
    settings: Settings,
    *,
    before: str,
    to: Path,
    apply: bool = False,
    now: datetime | None = None,
) -> tuple[dict[str, Any], int]:
    """Move the cache files of old, no-longer-synced courses to ``to`` (design D14).

    A course qualifies when it has ``available = 0`` and its ``effective_term`` is strictly
    before ``before`` (``YYYYH1`` / ``YYYYH2``); a course whose term is unknown never does.
    Without ``apply`` only the plan is printed.  Returns ``(json, exit code)``.
    """
    now = now or datetime.now(UTC)
    match = CUTOFF_PATTERN.fullmatch(str(before).strip().upper())
    if match is None:
        return _refusal("archive", apply, f"--before must look like 2025H2 (YYYYH1 or YYYYH2), not {before!r}")
    cutoff = f"{match.group(1)}{match.group(2)}"
    cutoff_rank = int(match.group(1)) * 2 + int(match.group(2)[1]) - 1

    cache_root = settings.paths.cache_dir.resolve()
    destination_dir = Path(to).expanduser()
    resolved_dir = destination_dir.resolve()
    where = {"cutoff": cutoff, "dir": str(destination_dir)}
    if resolved_dir == cache_root or _is_inside(resolved_dir, cache_root):
        return _refusal("archive", apply, "DIR must be outside the cache folder; nothing was changed", **where)
    if destination_dir.exists() and not destination_dir.is_dir():
        return _refusal("archive", apply, f"{destination_dir} is not a folder; nothing was changed", **where)

    lock: FileLock | None = None
    if apply:
        lock = _acquire_sync_lock(settings)
        if lock is None:
            return _refusal("archive", apply, _lock_refusal(settings), **where)
    try:
        # The resolved folder is what lands in attachments.local_path and the manifest: a relative path would
        # be read against whatever directory the server or the next command happens to run in.
        return _archive_locked(settings, cache_root, resolved_dir, where, cutoff, cutoff_rank, apply, now)
    finally:
        if lock is not None:
            lock.release()


def _archive_locked(
    settings: Settings,
    cache_root: Path,
    destination_dir: Path,
    where: dict[str, Any],
    cutoff: str,
    cutoff_rank: int,
    apply: bool,
    now: datetime,
) -> tuple[dict[str, Any], int]:
    db_path = settings.paths.db_path
    manifest: dict[str, Any] | None = None
    if apply:
        try:
            manifest = _load_manifest(destination_dir)
        except ValueError as exc:
            return _refusal("archive", apply, f"{exc}; nothing was changed", **where)

    moved = 0
    failed: list[dict[str, Any]] = []
    context = database(db_path) if apply and db_path.is_file() else _read_db(db_path)
    with context as conn:
        plan = _plan_archive(cache_root, conn, cutoff_rank)
        failed.extend(plan.failed)
        if apply and conn is not None and manifest is not None:
            for candidate in plan.candidates:
                error = _archive_one(conn, candidate, destination_dir, manifest, now)
                if error is None:
                    moved += 1
                else:
                    failed.append(
                        {
                            "kind": "archive",
                            "attachment_id": candidate.attachment_id,
                            "path": str(candidate.source),
                            "error": error,
                        }
                    )

    payload = {
        "action": "archive",
        "apply": apply,
        **where,
        "courses": [plan.courses[course_id] for course_id in sorted(plan.courses)],
        "files": len(plan.candidates),
        "bytes": sum(candidate.size for candidate in plan.candidates),
        "moved": moved,
        "excluded_courses": plan.excluded,
        "failed": failed,
    }
    return payload, (EXIT_FAILED if failed else EXIT_OK)


@dataclass
class _Entry:
    attachment_id: int
    course_id: int | None
    archived: Path
    target: Path
    sha256: str
    size: int


def _parse_entry(
    key: str, raw: Any, source_dir: Path, cache_root: Path
) -> tuple[_Entry | None, str | None]:
    """One manifest entry as paths inside the two folders it may touch, or why it is unusable."""
    if not isinstance(raw, dict) or not key.isdigit():
        return None, "malformed manifest entry"
    archived_parts = _relative_parts(raw.get("archived_rel"))
    original_parts = _relative_parts(raw.get("original_rel"))
    digest = raw.get("sha256")
    if archived_parts is None or original_parts is None or not isinstance(digest, str) or not digest:
        return None, "malformed manifest entry"
    archived = source_dir.joinpath(*archived_parts)
    target = cache_root.joinpath(*original_parts)
    try:
        if not _is_inside(archived.resolve(), source_dir.resolve()):
            return None, "archived path leaves the archive folder"
        if not _is_inside(target.resolve(), cache_root):
            return None, "original path leaves the cache folder"
    except (OSError, ValueError):
        return None, "unreadable path in manifest entry"
    course_id = raw.get("course_id")
    size = raw.get("size_bytes")
    return (
        _Entry(
            attachment_id=int(key),
            course_id=course_id if isinstance(course_id, int) else None,
            archived=archived,
            target=target,
            sha256=digest,
            size=size if isinstance(size, int) else 0,
        ),
        None,
    )


def _restore_one(
    conn: sqlite3.Connection,
    entry: _Entry,
    source_dir: Path,
    cache_root: Path,
    manifest: dict[str, Any],
) -> tuple[bool, str | None]:
    """Verify the archived copy -> copy it back -> point the row at it -> drop the archive copy.

    Returns ``(restored, error)``; with an error before the row is changed nothing was altered.
    """
    created = False
    try:
        if entry.archived.is_symlink() or not entry.archived.is_file():
            return False, "the archived copy is missing"
        if _sha256(entry.archived) != entry.sha256:
            return False, "the archived copy does not match its recorded sha256; nothing was changed"
        if entry.target.exists() or entry.target.is_symlink():
            if entry.target.is_symlink() or not entry.target.is_file() or _sha256(entry.target) != entry.sha256:
                return False, "a different file already exists at the original path; nothing was changed"
        else:
            _copy_file(entry.archived, entry.target)
            created = True
            if _sha256(entry.target) != entry.sha256:
                _discard(entry.target, cache_root)
                return False, "sha256 of the restored copy does not match; the archived copy was kept"
    except OSError as exc:
        if created:
            _discard(entry.target, cache_root)
        return False, f"{type(exc).__name__}: {exc}"

    try:
        changed = conn.execute(
            "UPDATE attachments SET local_path=? WHERE id=?", (str(entry.target), entry.attachment_id)
        ).rowcount
        conn.commit()
    except sqlite3.Error as exc:
        if created:
            _discard(entry.target, cache_root)
        return False, f"{type(exc).__name__}: {exc}"
    if changed != 1:
        if created:
            _discard(entry.target, cache_root)
        return False, "the attachment row no longer exists; the archived copy was kept"

    try:
        entry.archived.unlink()
    except OSError as exc:
        return True, f"restored, but the archived copy could not be removed ({type(exc).__name__}: {exc})"
    _prune_empty_dirs(entry.archived.parent, source_dir)
    manifest["entries"].pop(str(entry.attachment_id), None)
    try:
        _write_manifest(source_dir, manifest)
    except OSError as exc:
        return True, f"restored, but the manifest could not be updated ({type(exc).__name__}: {exc})"
    return True, None


def restore(
    settings: Settings,
    *,
    source: Path,
    apply: bool = False,
) -> tuple[dict[str, Any], int]:
    """Bring everything listed in ``source``'s ``archive-manifest.json`` back to its original path."""
    source_dir = Path(source).expanduser()
    where = {"dir": str(source_dir)}
    if not (source_dir / MANIFEST_NAME).is_file():
        return _refusal("restore", apply, f"there is no {MANIFEST_NAME} in {source_dir}; nothing was changed", **where)

    lock: FileLock | None = None
    if apply:
        lock = _acquire_sync_lock(settings)
        if lock is None:
            return _refusal("restore", apply, _lock_refusal(settings), **where)
    try:
        # Read the record only now: an archive or restore that held the lock may have just rewritten it.
        try:
            manifest = _load_manifest(source_dir)
        except ValueError as exc:
            return _refusal("restore", apply, f"{exc}; nothing was changed", **where)
        return _restore_locked(settings, source_dir, manifest, apply)
    finally:
        if lock is not None:
            lock.release()


def _restore_locked(
    settings: Settings, source_dir: Path, manifest: dict[str, Any], apply: bool
) -> tuple[dict[str, Any], int]:
    db_path = settings.paths.db_path
    cache_root = settings.paths.cache_dir.resolve()
    failed: list[dict[str, Any]] = []
    entries: list[_Entry] = []
    for key, raw in sorted(manifest["entries"].items(), key=_entry_order):
        entry, problem = _parse_entry(key, raw, source_dir, cache_root)
        if entry is None:
            failed.append({"kind": "restore", "attachment_id": int(key) if key.isdigit() else None, "error": problem})
            continue
        if not apply and (entry.archived.is_symlink() or not entry.archived.is_file()):
            failed.append(
                {"kind": "restore", "attachment_id": entry.attachment_id, "path": str(entry.archived),
                 "error": "the archived copy is missing"}
            )
            continue
        entries.append(entry)

    moved = 0
    context = database(db_path) if apply and db_path.is_file() else _read_db(db_path)
    with context as conn:
        names: dict[int, Any] = {}
        if conn is not None:
            names = {int(r["id"]): r["course_name"] for r in conn.execute("SELECT id, course_name FROM courses")}
        if apply:
            if conn is None:
                failed.extend(
                    {"kind": "restore", "attachment_id": e.attachment_id, "error": "there is no database"}
                    for e in entries
                )
            else:
                for entry in entries:
                    restored, error = _restore_one(conn, entry, source_dir, cache_root, manifest)
                    moved += int(restored)
                    if error is not None:
                        failed.append(
                            {"kind": "restore", "attachment_id": entry.attachment_id,
                             "path": str(entry.target), "error": error}
                        )

    courses: dict[int | None, dict[str, Any]] = {}
    for entry in entries:
        slot = courses.setdefault(
            entry.course_id,
            {"course_id": entry.course_id, "course_name": names.get(entry.course_id), "files": 0, "bytes": 0},
        )
        slot["files"] += 1
        slot["bytes"] += entry.size
    payload = {
        "action": "restore",
        "apply": apply,
        "cutoff": None,
        "dir": str(source_dir),
        "courses": sorted(courses.values(), key=lambda row: (row["course_id"] is None, row["course_id"] or 0)),
        "files": len(entries),
        "bytes": sum(entry.size for entry in entries),
        "moved": moved,
        "failed": failed,
    }
    return payload, (EXIT_FAILED if failed else EXIT_OK)


__all__ = ["archive", "prune", "restore", "scan_cache", "storage_report"]
