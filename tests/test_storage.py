"""`uribo-mcp storage` and `storage prune` (design D14) on a synthetic cache and database."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from filelock import FileLock

from uribo_mcp import cli, storage
from uribo_mcp.config import load_settings
from uribo_mcp.db import database

NOW = datetime(2026, 12, 16, 3, 0, 0, tzinfo=UTC)


def days_ago(days: float) -> str:
    return (NOW - timedelta(days=days)).isoformat()


@pytest.fixture
def settings(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(f'[paths]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    loaded = load_settings(config, root=tmp_path)
    loaded.ensure_directories()
    with database(loaded.paths.db_path):
        pass
    return loaded


def add_course(settings, idnumber, name, *, academic_year=None, term=None):
    with database(settings.paths.db_path) as conn:
        cursor = conn.execute(
            "INSERT INTO courses(source, idnumber, course_name, academic_year, term) "
            "VALUES ('beef', ?, ?, ?, ?)",
            (idnumber, name, academic_year, term),
        )
        conn.commit()
        assert cursor.lastrowid is not None
        return cursor.lastrowid


def add_file(settings, course_id, attachment_id, name, data: bytes, *, reference=True) -> Path:
    folder = settings.paths.cache_dir / "attachments" / str(course_id) / str(attachment_id)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    if reference:
        with database(settings.paths.db_path) as conn:
            conn.execute(
                "INSERT INTO attachments(id, course_id, stable_key, file_name, local_path) "
                "VALUES (?, ?, ?, ?, ?)",
                (attachment_id, course_id, f"k{attachment_id}", name, str(path)),
            )
            conn.commit()
    return path


def rows(settings, table, where="1=1"):
    with database(settings.paths.db_path, readonly=True) as conn:
        return conn.execute(f"SELECT * FROM {table} WHERE {where}").fetchall()


def snapshot(settings):
    """mtime + size of every file under data/, and the row count of every table."""
    files = {
        str(p.relative_to(settings.paths.data_dir)): (p.stat().st_mtime_ns, p.stat().st_size)
        for p in settings.paths.data_dir.rglob("*")
        if p.is_file() and p.name != "sync.lock"
    }
    with database(settings.paths.db_path, readonly=True) as conn:
        tables = storage._table_counts(conn)
    return files, tables


def set_mtime(path, days_old):
    stamp = NOW.timestamp() - days_old * 86400
    os.utime(path, (stamp, stamp))


def actions(payload):
    return {action["kind"]: action for action in payload["actions"]}


# --- display ------------------------------------------------------------------------------------


def test_report_counts_the_cache_by_course_term_kind_and_duplicates(settings):
    stated = add_course(settings, "20263X0992001", "Stated", academic_year=2025, term="前期")
    guessed = add_course(settings, "20263X0993001", "Guessed")  # idnumber -> 2026 第1クォーター
    add_file(settings, stated, 1, "a.pdf", b"A" * 100)
    add_file(settings, stated, 2, "copy.pdf", b"A" * 100)  # referenced duplicate
    add_file(settings, guessed, 3, "b.PDF", b"B" * 50)
    add_file(settings, guessed, 4, "orphan.pdf", b"B" * 50, reference=False)  # identical orphan
    add_file(settings, guessed, 5, "lonely.txt", b"unique", reference=False)  # orphan, no twin
    (settings.paths.jobs_log_dir / "x.log").write_bytes(b"12345")

    report = storage.storage_report(settings)

    assert report["cache"] == {"bytes": 100 + 100 + 50 + 50 + 6, "files": 5}
    by_course = {row["course_id"]: row for row in report["by_course"]}
    assert (by_course[stated]["bytes"], by_course[stated]["files"]) == (200, 2)
    assert by_course[stated]["course_name"] == "Stated"
    assert by_course[stated]["term_estimated"] is False
    assert (by_course[guessed]["academic_year"], by_course[guessed]["term"]) == (2026, "第1クォーター")
    assert by_course[guessed]["term_estimated"] is True
    assert {(r["academic_year"], r["term"], r["term_estimated"]): r["bytes"] for r in report["by_term"]} == {
        (2025, "前期", False): 200,
        (2026, "第1クォーター", True): 106,
    }
    assert {row["ext"]: row["files"] for row in report["by_kind"]} == {".pdf": 4, ".txt": 1}
    assert report["duplicates"] == {
        "groups": 2,
        "redundant_bytes": 150,
        "orphan_identical": {"files": 1, "bytes": 50},
    }
    assert report["orphans"] == {"files": 2, "bytes": 56}
    assert report["logs"] == {"files": 1, "bytes": 5}
    assert report["tables"]["courses"] == 2 and report["tables"]["attachments"] == 3
    assert set(report["db"]) == {"bytes", "wal_bytes", "page_count", "freelist_count"}
    assert report["db"]["bytes"] > 0 and report["db"]["page_count"] > 0


def test_report_on_an_empty_install_creates_nothing(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(f'[paths]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    fresh = load_settings(config, root=tmp_path)

    report = storage.storage_report(fresh)

    assert report["cache"] == {"bytes": 0, "files": 0}
    assert report["tables"] == {} and report["db"]["bytes"] == 0
    assert not fresh.paths.db_path.exists()  # a plain look must not create the database


def test_the_cache_walk_does_not_follow_or_count_symlinks(settings, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big.bin").write_bytes(b"x" * 1000)
    (settings.paths.cache_dir / "link").symlink_to(outside, target_is_directory=True)
    (settings.paths.cache_dir / "file-link").symlink_to(outside / "big.bin")

    assert storage.storage_report(settings)["cache"] == {"bytes": 0, "files": 0}


# --- prune: nothing changes without --apply ------------------------------------------------------


def seed_everything(settings):
    """One of every trimmable thing, so a plan has something to say."""
    course = add_course(settings, "20263X0992001", "Course")
    add_file(settings, course, 1, "kept.pdf", b"K" * 64)
    add_file(settings, course, 2, "twin.pdf", b"K" * 64, reference=False)
    old_log = settings.paths.jobs_log_dir / ("a" * 32 + ".log")
    old_log.write_text("old", encoding="utf-8")
    set_mtime(old_log, 90)
    big = settings.paths.jobs_log_dir / "scheduler.log"
    big.write_bytes(b"s" * (storage.LOG_ROTATE_BYTES + 1))
    with database(settings.paths.db_path) as conn:
        conn.execute(
            "INSERT INTO sync_jobs(id, scope, status, finished_at) VALUES ('j-old', 'all', 'completed', ?)",
            (days_ago(60),),
        )
        conn.execute(
            "INSERT INTO scrape_log(source, status, run_at) VALUES ('beef', 'ok', ?), ('beef', 'ok', ?)",
            (days_ago(400), days_ago(200)),
        )
        conn.execute(
            "INSERT INTO item_revisions(source, source_id, change_type, detected_at) "
            "VALUES ('beef', 's', 'created', ?)",
            (days_ago(500),),
        )
        conn.commit()


def test_without_apply_neither_files_nor_database_change(settings):
    seed_everything(settings)
    cache_before = {p: p.stat().st_mtime_ns for p in settings.paths.cache_dir.rglob("*") if p.is_file()}
    before = snapshot(settings)

    payload, code = storage.prune(settings, orphans=True, logs=True, history=True, vacuum=True, now=NOW)

    assert code == 0 and payload["apply"] is False and payload["db_after"] is None
    plan = actions(payload)
    assert (plan["orphan_identical_files"]["count"], plan["orphan_identical_files"]["bytes"]) == (1, 64)
    assert plan["job_logs"]["count"] == 1 and plan["rotated_logs"]["count"] == 1
    assert (plan["sync_jobs"]["count"], plan["scrape_log"]["count"], plan["item_revisions"]["count"]) == (1, 1, 1)
    assert plan["vacuum"]["count"] == 1
    assert snapshot(settings) == before
    assert {p: p.stat().st_mtime_ns for p in settings.paths.cache_dir.rglob("*") if p.is_file()} == cache_before


def test_cli_without_apply_prints_the_plan_and_changes_nothing(settings, capsys, tmp_path):
    seed_everything(settings)
    before = snapshot(settings)
    config = tmp_path / "config.toml"

    assert cli.main(["--config", str(config), "--root", str(tmp_path), "storage", "prune"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["apply"] is False
    assert actions(payload)["orphan_identical_files"]["count"] == 1
    assert "vacuum" not in actions(payload)  # never implied
    assert snapshot(settings) == before


def test_cli_storage_prints_the_report(settings, capsys, tmp_path):
    seed_everything(settings)
    config = tmp_path / "config.toml"

    assert cli.main(["--config", str(config), "--root", str(tmp_path), "storage"]) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["cache"]["files"] == 2 and report["orphans"]["files"] == 1


# --- prune --orphans -----------------------------------------------------------------------------


def test_only_orphans_identical_to_a_referenced_file_are_deleted(settings):
    course = add_course(settings, "20263X0992001", "Course")
    kept = add_file(settings, course, 1, "kept.pdf", b"same bytes")
    twin = add_file(settings, course, 2, "twin.pdf", b"same bytes", reference=False)
    same_size = add_file(settings, course, 3, "other.pdf", b"diff bytes", reference=False)  # same length
    unique = add_file(settings, course, 4, "unique.pdf", b"nothing like it", reference=False)
    pair_a = add_file(settings, course, 5, "pair-a.pdf", b"only orphans", reference=False)
    pair_b = add_file(settings, course, 6, "pair-b.pdf", b"only orphans", reference=False)
    referenced_copy = add_file(settings, course, 7, "kept-copy.pdf", b"same bytes")

    payload, code = storage.prune(settings, orphans=True, apply=True, now=NOW)

    assert code == 0 and payload["failed"] == []
    assert not twin.exists()
    for survivor in (kept, same_size, unique, pair_a, pair_b, referenced_copy):
        assert survivor.exists(), survivor.name
    assert actions(payload)["orphan_identical_files"] == {
        "kind": "orphan_identical_files",
        "count": 1,
        "bytes": len(b"same bytes"),
    }
    assert len(rows(settings, "attachments")) == 2  # the database is untouched


def test_an_orphan_that_changed_after_the_scan_is_kept_and_reported(settings):
    course = add_course(settings, "20263X0992001", "Course")
    add_file(settings, course, 1, "kept.pdf", b"same bytes")
    twin = add_file(settings, course, 2, "twin.pdf", b"same bytes", reference=False)
    with database(settings.paths.db_path, readonly=True) as conn:
        scan = storage.scan_cache(settings.paths.cache_dir, conn)
    (orphan, referenced), = scan.identical_orphans
    twin.write_bytes(b"edited later")

    error = storage._delete_identical_orphan(scan, orphan, referenced)

    assert error and "identical" in error
    assert twin.exists()


def test_a_referenced_file_is_never_deleted_even_when_it_is_a_duplicate(settings):
    course = add_course(settings, "20263X0992001", "Course")
    first = add_file(settings, course, 1, "a.pdf", b"dup")
    second = add_file(settings, course, 2, "b.pdf", b"dup")

    payload, _code = storage.prune(settings, orphans=True, apply=True, now=NOW)

    assert first.exists() and second.exists()
    assert actions(payload)["orphan_identical_files"]["count"] == 0
    assert storage.storage_report(settings)["duplicates"]["redundant_bytes"] == 3  # shown only


def test_a_cache_file_outside_attachments_is_judged_by_content_not_by_folder(settings):
    course = add_course(settings, "20263X0992001", "Course")
    add_file(settings, course, 1, "kept.pdf", b"payload")
    stray = settings.paths.cache_dir / "stray.pdf"
    stray.write_bytes(b"payload")

    storage.prune(settings, orphans=True, apply=True, now=NOW)

    assert not stray.exists()


def test_a_file_that_a_symlink_points_at_is_not_removed_through_the_link(settings, tmp_path):
    course = add_course(settings, "20263X0992001", "Course")
    add_file(settings, course, 1, "kept.pdf", b"payload")
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"payload")
    (settings.paths.cache_dir / "link.pdf").symlink_to(outside)

    storage.prune(settings, orphans=True, apply=True, now=NOW)

    assert outside.exists() and (settings.paths.cache_dir / "link.pdf").is_symlink()


# --- prune --logs --------------------------------------------------------------------------------


def test_job_logs_are_judged_by_the_job_row_then_by_mtime(settings):
    logs = settings.paths.jobs_log_dir

    def make(name, *, mtime_days):
        path = logs / name
        path.write_text("log", encoding="utf-8")
        set_mtime(path, mtime_days)
        return path

    ended_long_ago = make("1" * 32 + ".log", mtime_days=1)  # row says 45 days: old although mtime is new
    ended_recently = make("2" * 32 + ".log", mtime_days=90)  # row says 2 days: new although mtime is old
    still_running = make("3" * 32 + ".log", mtime_days=90)  # no finished_at: not over yet
    no_row_old = make("4" * 32 + ".log", mtime_days=45)  # row gone (--history): mtime decides
    no_row_new = make("5" * 32 + ".log", mtime_days=5)
    odd_name = make("notes.log", mtime_days=400)  # not a job log: never deleted
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO sync_jobs(id, scope, status, finished_at) VALUES (?, 'all', 'completed', ?)",
            [("1" * 32, days_ago(45)), ("2" * 32, days_ago(2)), ("3" * 32, None)],
        )
        conn.commit()

    payload, code = storage.prune(settings, logs=True, apply=True, now=NOW)

    assert code == 0
    assert not ended_long_ago.exists() and not no_row_old.exists()
    for kept in (ended_recently, still_running, no_row_new, odd_name):
        assert kept.exists(), kept.name
    assert actions(payload)["job_logs"]["count"] == 2


def test_big_out_files_and_scheduler_log_move_to_dot_one_once(settings):
    logs = settings.paths.jobs_log_dir
    big_out = logs / "task.out"
    big_out.write_bytes(b"o" * (storage.LOG_ROTATE_BYTES + 10))
    small_out = logs / "small.out"
    small_out.write_bytes(b"o" * 10)
    scheduler = logs / "scheduler.log"
    scheduler.write_bytes(b"n" * (storage.LOG_ROTATE_BYTES + 1))
    (logs / "scheduler.log.1").write_bytes(b"previous generation")

    payload, _code = storage.prune(settings, logs=True, apply=True, now=NOW)

    assert not big_out.exists() and (logs / "task.out.1").stat().st_size == storage.LOG_ROTATE_BYTES + 10
    assert small_out.exists()
    assert not scheduler.exists() and (logs / "scheduler.log.1").stat().st_size == storage.LOG_ROTATE_BYTES + 1
    assert actions(payload)["rotated_logs"]["count"] == 2


# --- prune --history -----------------------------------------------------------------------------


def test_history_keeps_the_newest_and_the_newest_ok_scrape_log_per_source(settings):
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO scrape_log(id, source, status, run_at) VALUES (?, ?, ?, ?)",
            [
                (1, "beef", "ok", days_ago(400)),  # old, not the newest ok -> goes
                (2, "beef", "ok", days_ago(200)),  # newest ok -> stays although old
                (3, "beef", "error", days_ago(150)),  # newest row -> stays although old
                (4, "beef", "error", days_ago(160)),  # old error, neither newest -> goes
                (5, "csi", "error", days_ago(300)),  # the only row of its source -> stays
                (6, "uribo", "ok", days_ago(100)),  # old, but the newest ok and newest row -> stays
                (7, "uribo", "error", days_ago(95)),  # old; newest row -> stays
                (8, "uribo", "error", days_ago(120)),  # old, neither -> goes
            ],
        )
        conn.commit()

    payload, code = storage.prune(settings, history=True, apply=True, now=NOW)

    assert code == 0
    assert sorted(row["id"] for row in rows(settings, "scrape_log")) == [2, 3, 5, 6, 7]
    assert actions(payload)["scrape_log"]["count"] == 3


def test_a_newer_scrape_log_row_ends_the_protection_of_the_older_ones(settings):
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO scrape_log(id, source, status, run_at) VALUES (?, 'beef', ?, ?)",
            [(1, "ok", days_ago(200)), (2, "error", days_ago(150)), (3, "ok", days_ago(10))],
        )
        conn.commit()

    storage.prune(settings, history=True, apply=True, now=NOW)

    assert [row["id"] for row in rows(settings, "scrape_log")] == [3]


def test_history_removes_old_finished_jobs_and_old_revisions_only(settings):
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO sync_jobs(id, scope, status, finished_at) VALUES (?, 'all', ?, ?)",
            [
                ("old", "completed", days_ago(31)),
                ("recent", "completed", days_ago(29)),
                ("running", "running", None),
                ("old-zulu", "failed", (NOW - timedelta(days=40)).strftime("%Y-%m-%d %H:%M:%S")),
            ],
        )
        conn.executemany(
            "INSERT INTO item_revisions(source, source_id, change_type, detected_at) VALUES ('beef', ?, 'c', ?)",
            [("old", days_ago(366)), ("recent", days_ago(364))],
        )
        conn.commit()

    payload, _code = storage.prune(settings, history=True, apply=True, now=NOW)

    assert sorted(r["id"] for r in rows(settings, "sync_jobs")) == ["recent", "running"]
    assert [r["source_id"] for r in rows(settings, "item_revisions")] == ["recent"]
    assert actions(payload)["sync_jobs"]["count"] == 2


# --- the lock and VACUUM -------------------------------------------------------------------------


def test_apply_exits_2_and_changes_nothing_while_sync_lock_is_held(settings, capsys, tmp_path):
    seed_everything(settings)
    before = snapshot(settings)
    config = tmp_path / "config.toml"

    with FileLock(str(settings.paths.lock_path)):
        code = cli.main(["--config", str(config), "--root", str(tmp_path), "storage", "prune", "--apply"])

    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] is True and "sync is running" in payload["reason"]
    assert snapshot(settings) == before
    assert len(list(settings.paths.cache_dir.rglob("twin.pdf"))) == 1


def test_a_plan_without_apply_does_not_need_the_lock(settings):
    seed_everything(settings)
    with FileLock(str(settings.paths.lock_path)):
        _payload, code = storage.prune(settings, now=NOW)
    assert code == 0


def test_apply_releases_the_lock_when_it_is_done(settings):
    storage.prune(settings, apply=True, now=NOW)
    with FileLock(str(settings.paths.lock_path)).acquire(timeout=0):
        pass


def test_vacuum_reports_the_size_before_and_after(settings):
    padding = "x" * 2000
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO item_revisions(source, source_id, change_type, before_json, detected_at) "
            "VALUES ('beef', ?, 'c', ?, ?)",
            [(str(n), padding, days_ago(500)) for n in range(400)],
        )
        conn.commit()

    plan, _ = storage.prune(settings, history=True, vacuum=True, now=NOW)
    assert plan["db_after"] is None
    assert plan["db_before"]["bytes"] > 0

    payload, code = storage.prune(settings, history=True, vacuum=True, apply=True, now=NOW)

    assert code == 0 and payload["failed"] == []
    before, after = payload["db_before"], payload["db_after"]
    assert before["bytes"] > 500_000
    assert after["bytes"] < before["bytes"] // 2
    assert after["freelist_count"] == 0 and after["wal_bytes"] == 0
    assert actions(payload)["item_revisions"]["count"] == 400
    assert actions(payload)["vacuum"]["bytes"] == before["bytes"] + before["wal_bytes"] - after["bytes"]
    assert sqlite3.connect(settings.paths.db_path).execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_choosing_nothing_selects_orphans_logs_and_history_but_not_vacuum(settings):
    seed_everything(settings)

    payload, _code = storage.prune(settings, now=NOW)

    assert set(actions(payload)) == {
        "orphan_identical_files", "job_logs", "rotated_logs", "sync_jobs", "scrape_log", "item_revisions",
    }


def test_choosing_only_vacuum_leaves_files_and_rows_alone(settings):
    seed_everything(settings)
    before = snapshot(settings)

    payload, _code = storage.prune(settings, vacuum=True, apply=True, now=NOW)

    assert set(actions(payload)) == {"vacuum"}
    files, tables = snapshot(settings)
    assert tables == before[1]
    assert {k: v for k, v in files.items() if not k.startswith("uribo.db")} == {
        k: v for k, v in before[0].items() if not k.startswith("uribo.db")
    }


def test_storage_never_links_files():
    source = Path(storage.__file__).read_text(encoding="utf-8")
    assert "os.link" not in source and "hardlink" not in source
