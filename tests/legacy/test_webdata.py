"""Regression tests for Wave1 review SUGGESTION 2 (issue #23 follow-up).

``get_feed``, ``count_unread`` and ``get_calendar_items`` in
``uribo_mcp.legacy.webdata`` must skip the items a sync marked
``available=0``, like the other read queries already do.
All data below is synthetic.
"""

from pathlib import Path

from uribo_mcp.config import load_settings
from uribo_mcp.db import database
from uribo_mcp.legacy import webdata
from uribo_mcp.repository import Repository

_ITEMS = (
    ("ann/C1/live", "live-announcement", "announcement", None),
    ("ann/C1/gone", "gone-announcement", "announcement", None),
    ("assignment/C1/live", "live-assignment", "assignment", "2026-12-20T23:59"),
    ("assignment/C1/gone", "gone-assignment", "assignment", "2026-12-21T23:59"),
    ("event/C1/live", "live-event", "event", None),
    ("event/C1/gone", "gone-event", "event", None),
)


def _seed(settings) -> None:
    with database(settings.paths.db_path) as conn:
        repository = Repository(conn)
        for source_id, title, category, deadline in _ITEMS:
            repository.upsert_item(
                {
                    "source": "beef",
                    "source_id": source_id,
                    "category": category,
                    "title": title,
                    "course_name": "解析学",
                    "deadline": deadline,
                }
            )
        conn.execute("UPDATE items SET available=0 WHERE source_id LIKE '%/gone'")
        conn.commit()


def test_get_feed_excludes_unavailable_items(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings)
    with database(settings.paths.db_path, readonly=True) as conn:
        titles = sorted(item["title"] for item in webdata.get_feed(conn))
    assert titles == ["live-announcement", "live-assignment", "live-event"]


def test_count_unread_excludes_unavailable_items(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings)
    with database(settings.paths.db_path, readonly=True) as conn:
        assert webdata.count_unread(conn) == 3


def test_get_calendar_items_excludes_unavailable_items(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings)
    with database(settings.paths.db_path, readonly=True) as conn:
        titles = sorted(item["title"] for item in webdata.get_calendar_items(conn))
    assert titles == ["live-assignment", "live-event"]
