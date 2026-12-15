"""Database-neutral compatibility queries from the original dashboard.

No Flask/FastAPI state is used: every operation receives an explicit DB
connection.  The host schema only needs the legacy ``items``, ``timetable``,
``course_notes``, ``preferences`` and ``scrape_log`` tables.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from uribo_mcp.config import DEFAULT_FRESHNESS_HOURS

from .common import (
    ACTIONABLE_CATEGORIES,
    CATEGORY_LABELS,
    clean,
    is_actionable_open,
    is_done_effective,
    parse_datetime,
    row_metadata,
)

SOURCE_META = {
    "beef": {"label": "BEEF+", "full": "LMS (BEEF+)", "mark": "oklch(0.72 0.115 212)"},
    "moodle": {"label": "BEEF", "full": "LMS BEEF (Moodle)", "mark": "oklch(0.66 0.100 160)"},
    "venture": {"label": "venture", "full": "venture", "mark": "oklch(0.60 0.015 250)"},
    "csi": {"label": "学部", "full": "システム情報学部サイト", "mark": "oklch(0.55 0.020 250)"},
    "uribo": {"label": "うりぼー", "full": "教務システム", "mark": "oklch(0.70 0.020 250)"},
    "mail": {"label": "メール", "full": "大学メール", "mark": "oklch(0.65 0.018 250)"},
    "newsnet": {"label": "News", "full": "ニュースネット", "mark": "oklch(0.50 0.018 250)"},
}
CATEGORY_META = {key: {"key": {"assignment": "kadai", "announcement": "info", "material": "info"}.get(key, key), "label": label} for key, label in CATEGORY_LABELS.items()}
PERIODS = [{"p": n, "start": start, "end": end} for n, start, end in [(1, "08:50", "10:20"), (2, "10:40", "12:10"), (3, "13:20", "14:50"), (4, "15:10", "16:40"), (5, "16:50", "18:20")]]
DOW_JP = ["月", "火", "水", "木", "金", "土", "日"]


def parse_dt(value: str | None) -> datetime | None: return parse_datetime(value)
def source_meta(source: str) -> dict[str, str]: return SOURCE_META.get(source, {"label": "?", "full": "不明なソース", "mark": "oklch(0.55 0.02 250)"})
def category_meta(category: str) -> dict[str, str]: return CATEGORY_META.get(category, {"key": "info", "label": "その他"})
def importance_key(value: str | None) -> str: return value if value in {"action_required", "relevant", "info"} else "uncat"


def map_item(row, *, include_body: bool = False) -> dict[str, Any]:
    category, source, imp = category_meta(row["category"]), source_meta(row["source"]), importance_key(row["importance"])
    body = row["body"] or ""; result = {"id": row["id"], "source": row["source"], "source_label": source["label"], "source_full": source["full"], "source_mark": source["mark"], "category": row["category"], "cat_key": category["key"], "cat_label": category["label"], "importance": imp, "title": row["title"], "summary": clean(body)[:64] + ("…" if len(clean(body)) > 64 else ""), "course_name": row["course_name"], "url": row["url"], "published_at": row["published_at"], "deadline": row["deadline"], "is_read": bool(row["is_read"]), "is_done": is_done_effective(row["is_done"], row_metadata(row), category=row["category"]), "is_actionable": row["category"] in ACTIONABLE_CATEGORIES, "cluster_id": row["cluster_id"], "alts": []}
    if include_body: result["body"] = body
    return result


def get_actions(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM items WHERE available=1 AND category IN ('assignment','test','survey') AND is_done=0 AND deadline IS NOT NULL ORDER BY deadline").fetchall()
    return [map_item(row, include_body=True) for row in rows if is_actionable_open(row["category"], row["is_done"], row["deadline"], row["metadata_json"])]


def get_feed(conn, now: datetime | None = None, *, limit: int = 100) -> list[dict]:
    rows = conn.execute("SELECT * FROM items WHERE available=1 ORDER BY COALESCE(published_at,created_at) DESC LIMIT ?", (limit,)).fetchall()
    return [map_item(row) for row in rows]


def get_inbox(conn, now: datetime | None = None) -> list[dict]:
    """Return newest items with alternate members of a dedup cluster attached."""
    rows = conn.execute("SELECT * FROM items WHERE available=1 ORDER BY COALESCE(published_at,created_at) DESC, id DESC").fetchall()
    by_cluster: dict[int, list] = {}
    for row in rows:
        if row["cluster_id"] is not None: by_cluster.setdefault(row["cluster_id"], []).append(row)
    result = []
    seen: set[int] = set()
    for row in rows:
        cluster_id = row["cluster_id"]
        if cluster_id is not None and cluster_id in seen: continue
        if cluster_id is not None: seen.add(cluster_id)
        item = map_item(row)
        item["alts"] = [map_item(other) for other in by_cluster.get(cluster_id, []) if other["id"] != row["id"]]
        result.append(item)
    return result


def count_unread(conn, now: datetime | None = None) -> int:
    return conn.execute("SELECT COUNT(*) FROM items WHERE available=1 AND is_read=0").fetchone()[0]


def get_item(conn, item_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone(); return map_item(row, include_body=True) if row else None


def set_read(conn, item_id: int, value: bool) -> bool:
    cur = conn.execute("UPDATE items SET is_read=? WHERE id=?", (int(value), item_id)); conn.commit(); return cur.rowcount > 0


def set_done(conn, item_id: int, value: bool) -> bool:
    cur = conn.execute("UPDATE items SET is_done=? WHERE id=?", (int(value), item_id)); conn.commit(); return cur.rowcount > 0


def filter_sources(conn) -> list[dict[str, str]]:
    return [source_meta(row[0]) | {"source": row[0]} for row in conn.execute("SELECT DISTINCT source FROM items ORDER BY source")]


def filter_categories(conn) -> list[dict[str, str]]:
    return [category_meta(row[0]) | {"category": row[0]} for row in conn.execute("SELECT DISTINCT category FROM items ORDER BY category")]


def _period_start(period: int) -> str | None:
    return next((p["start"] for p in PERIODS if p["p"] == period), None)


def _class_sessions(conn, first: date, last: date) -> list:
    """Uribo-net class-cancellation cells between two dates (inclusive)."""
    try:
        return conn.execute(
            "SELECT * FROM class_sessions WHERE date BETWEEN ? AND ? ORDER BY date, period, course_code",
            (first.isoformat(), last.isoformat()),
        ).fetchall()
    except sqlite3.OperationalError:  # a database without the v2 tables
        return []


def _timetable_code(idnumber: str | None) -> str | None:
    """Timetable code inside a BEEF+ idnumber (characters 5-9, e.g. 3X007)."""
    text = str(idnumber or "")
    return text[4:9] if len(text) >= 9 else None


def _session_for(sessions: list, day: date, period: int, idnumber: str | None):
    """The class_sessions cell of a timetable slot: same date and code, same period first."""
    code = _timetable_code(idnumber)
    if not code:
        return None
    candidates = [s for s in sessions if s["date"] == day.isoformat() and s["course_code"] == code]
    same_period = [s for s in candidates if s["period"] == period]
    return (same_period or candidates or [None])[0]


def class_change_entries(sessions: list) -> list[dict]:
    """Cells whose status is not kaiko, as listed in get_today/get_week ``class_changes``."""
    from .uribo import KYUKO_LABELS

    out = []
    for s in sessions:
        if s["status"] == "kaiko":
            continue
        day = date.fromisoformat(s["date"])
        try:
            instructors = json.loads(s["instructors_json"] or "[]")
        except ValueError:
            instructors = []
        out.append({
            "date": s["date"], "weekday": DOW_JP[day.weekday()], "period": s["period"],
            "start": _period_start(s["period"]), "course_code": s["course_code"],
            "course_name": s["course_name"], "status": s["status"],
            "status_label": KYUKO_LABELS.get(s["status"], s["status"]), "room": s["room"],
            "instructors": instructors,
        })
    return out


def get_class_changes(conn, first: date, last: date) -> list[dict]:
    return class_change_entries(_class_sessions(conn, first, last))


def get_timetable_today(conn, now: datetime) -> list[dict]:
    """Today's timetable; ``room`` falls back to Uribo-net's class_sessions when empty.

    ``status`` is the class_sessions status of the slot (``kaiko``, ``kyuko``,
    ``hoko``, ``kyoshitsu``, ``jishu``) or ``None`` when Uribo-net has no cell.
    """
    today = now.date()
    dow = now.weekday() + 1; rows = conn.execute("SELECT period, course_name, room, idnumber FROM timetable WHERE day_of_week=? ORDER BY period", (dow,)).fetchall()
    sessions = _class_sessions(conn, today, today)
    out = []
    for row in rows:
        session = _session_for(sessions, today, row["period"], row["idnumber"])
        room = row["room"] or (session["room"] if session else None)
        out.append({"period": row["period"], "start": _period_start(row["period"]), "course_name": row["course_name"], "course_names": [row["course_name"]], "room": room, "has_class": True, "status": session["status"] if session else None})
    return out


def get_timetable_week(conn, now: datetime) -> dict[str, Any]:
    """This week's grid (Mon-Sat) plus ``class_changes`` for Mon-Sun.

    A cell's ``room`` falls back to class_sessions when the timetable has none,
    and ``state`` names the class_sessions status when it is not ``kaiko``.
    ``class_changes`` also lists make-up classes in slots the timetable leaves
    empty, which no cell shows.
    """
    monday = now.date() - timedelta(days=now.weekday())
    days = [{"dow": DOW_JP[i], "date_label": f"{(monday + timedelta(days=i)).month}/{(monday + timedelta(days=i)).day}", "is_today": monday + timedelta(days=i) == now.date(), "dow_num": i + 1} for i in range(6)]
    rows = conn.execute("SELECT day_of_week,period,course_name,room,idnumber FROM timetable ORDER BY day_of_week,period").fetchall()
    lookup = {(r["day_of_week"], r["period"]): r for r in rows}
    sessions = _class_sessions(conn, monday, monday + timedelta(days=6))

    def cell(d: dict, period: int) -> dict:
        r = lookup.get((d["dow_num"], period))
        session = _session_for(sessions, monday + timedelta(days=d["dow_num"] - 1), period, r["idnumber"]) if r else None
        room = (r["room"] or (session["room"] if session else None)) if r else None
        state = session["status"] if session and session["status"] != "kaiko" else ""
        return {"has_class": r is not None, "course_name": r["course_name"] if r else None, "course_names": [r["course_name"]] if r else [], "room": room, "is_today": d["is_today"], "state": state, "badge": None, "has_note": False, "note_preview": None}

    grid = [{"period": p["p"], "start": p["start"], "cells": [cell(d, p["p"]) for d in days]} for p in PERIODS]
    return {"days": days, "grid": grid, "class_count": len(lookup), "class_changes": class_change_entries(sessions)}


def get_preference(conn, key: str, default: str | None = None) -> str | None:
    try: row = conn.execute("SELECT value FROM user_preferences WHERE key=?", (key,)).fetchone()
    except Exception: row = conn.execute("SELECT value FROM preferences WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_preference(conn, key: str, value: str) -> None:
    try: conn.execute("INSERT INTO user_preferences(key,value,updated_at) VALUES (?,?,datetime('now')) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=datetime('now')", (key, value))
    except Exception: conn.execute("INSERT INTO preferences(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    conn.commit()


def get_calendar_items(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM items WHERE available=1 AND (deadline IS NOT NULL OR category='event')").fetchall(); return [map_item(row) for row in rows]


def _normalize_course(name: str | None) -> str:
    import re
    return re.sub(r"\s+", "", re.sub(r"^[0-9A-Za-z]+\s+", "", name or ""))


def _note(row) -> dict: return {"id": row["id"], "course_name": row["course_name"], "title": row["title"], "content": row["content"] or "", "created_at": row["created_at"], "updated_at": row["updated_at"]}
def get_course_notes(conn, course_names: list[str]) -> list[dict]:
    names = {_normalize_course(x) for x in course_names}; return [_note(row) for row in conn.execute("SELECT * FROM course_notes ORDER BY created_at DESC,id DESC") if _normalize_course(row["course_name"]) in names]
def get_all_notes(conn) -> list[dict]: return [_note(row) for row in conn.execute("SELECT * FROM course_notes ORDER BY created_at DESC,id DESC")]
def add_course_note(conn, course_name: str, title: str, content: str | None) -> dict:
    cursor = conn.execute("INSERT INTO course_notes(course_name,title,content) VALUES(?,?,?)", (course_name,title,content)); conn.commit(); return _note(conn.execute("SELECT * FROM course_notes WHERE id=?", (cursor.lastrowid,)).fetchone())
def update_course_note(conn, note_id: int, title: str, content: str | None) -> bool:
    cursor = conn.execute("UPDATE course_notes SET title=?,content=?,updated_at=datetime('now') WHERE id=?", (title,content,note_id)); conn.commit(); return cursor.rowcount > 0
def delete_course_note(conn, note_id: int) -> bool:
    cursor = conn.execute("DELETE FROM course_notes WHERE id=?", (note_id,)); conn.commit(); return cursor.rowcount > 0


def get_course_related(conn, course_names: list[str], *, announcement_limit: int = 10) -> dict[str, Any]:
    names = {_normalize_course(x) for x in course_names}; rows = [r for r in conn.execute("SELECT * FROM items WHERE available=1 AND course_name IS NOT NULL") if _normalize_course(r["course_name"]) in names]
    open_items = [map_item(r) for r in rows if is_actionable_open(r["category"], r["is_done"], r["deadline"], r["metadata_json"])]
    open_items.sort(key=lambda x: x["deadline"] or "")
    announcements = [map_item(r) for r in rows if r["category"] in {"announcement", "event", "material"}][:announcement_limit]
    links = [{"course_name": r["course_name"], "url": f"https://beefplus.center.kobe-u.ac.jp/lms/course?idnumber={r['idnumber']}"} for r in conn.execute("SELECT DISTINCT course_name,idnumber FROM timetable WHERE idnumber IS NOT NULL") if _normalize_course(r["course_name"]) in names]
    links += [{"course_name": r["course_name"], "url": r["source_url"], "lms": "BEEF (Moodle)"} for r in conn.execute("SELECT course_name,source_url FROM courses WHERE source='moodle' AND available=1 AND source_url IS NOT NULL") if _normalize_course(r["course_name"]) in names]
    return {"open_actionable": open_items, "announcements": announcements, "notes": get_course_notes(conn, course_names), "course_links": links, "total": len(open_items) + len(announcements)}


def _age_hours(
    last_ok_at: str | None, now: datetime, threshold: float
) -> tuple[float | None, bool]:
    """Return ``(age_hours, stale)`` for one source.

    ``age_hours`` is ``None`` (and the source is stale) when there is no
    successful run.  ``age_hours`` is rounded to two decimals for display;
    ``stale`` compares the exact age with the threshold (equal is not stale).
    """
    last_ok = parse_dt(last_ok_at)
    if last_ok is None:
        return None, True
    if last_ok.tzinfo is None:
        last_ok = last_ok.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    hours = (now - last_ok).total_seconds() / 3600
    return round(hours, 2), hours > threshold


def _freshness_fields(conn, source: str, now: datetime, thresholds: dict[str, float]) -> dict[str, Any]:
    threshold = float(
        thresholds.get(source, thresholds.get("default", DEFAULT_FRESHNESS_HOURS["default"]))
    )
    # MAX(run_at) WHERE status='ok' uses idx_scrape_log_source (design D12).
    row = conn.execute(
        "SELECT MAX(run_at) FROM scrape_log WHERE source=? AND status='ok'", (source,)
    ).fetchone()
    last_ok_at = row[0] if row else None
    age_hours, stale = _age_hours(last_ok_at, now, threshold)
    return {
        "last_ok_at": last_ok_at,
        "age_hours": age_hours,
        "stale": stale,
        "stale_after_hours": threshold,
    }


def get_source_health(
    conn,
    *,
    freshness_hours: dict[str, float] | None = None,
    enabled_sources: Iterable[str] | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """Latest ``scrape_log`` row per source, plus freshness fields (D12, F-4).

    The legacy keys (``source``, ``status``, ``new_items``, ``error_message``,
    ``run_at``) keep their meaning.  ``last_ok_at`` is the newest ``status='ok'``
    row, so an error as the latest row does not hide the last success.
    ``age_hours`` is ``None`` when a source never succeeded, and such a source
    is stale.  Enabled sources without any row are listed too (stale=true).
    Sources that are not enabled stay in the list with ``enabled=false``;
    ``health_summary`` keeps them out of its ``stale`` count.  When
    ``enabled_sources`` is ``None`` every recorded source counts as enabled and
    no extra rows are added.
    """
    thresholds = DEFAULT_FRESHNESS_HOURS if freshness_hours is None else freshness_hours
    enabled = None if enabled_sources is None else list(dict.fromkeys(enabled_sources))
    current = now or datetime.now(UTC)
    result: list[dict] = []
    seen: set[str] = set()
    rows = conn.execute(
        "SELECT source,status,new_items,error_message,run_at FROM scrape_log "
        "ORDER BY run_at DESC, id DESC"
    ).fetchall()
    for row in rows:
        source = row["source"]
        if source in seen:
            continue
        seen.add(source)
        result.append(
            dict(row)
            | _freshness_fields(conn, source, current, thresholds)
            | {"enabled": enabled is None or source in enabled}
        )
    for source in sorted(set(enabled or ()) - seen):
        result.append(
            {
                "source": source,
                "status": None,
                "new_items": 0,
                "error_message": None,
                "run_at": None,
            }
            | _freshness_fields(conn, source, current, thresholds)
            | {"enabled": True}
        )
    return result


def health_summary(health: list[dict], now: datetime | None = None) -> dict[str, int]:
    return {
        "ok": sum(x.get("status") == "ok" for x in health),
        "error": sum(x.get("status") == "error" for x in health),
        "total": len(health),
        "stale": sum(bool(x.get("stale")) and x.get("enabled") is not False for x in health),
    }
