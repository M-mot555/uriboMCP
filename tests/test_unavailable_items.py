"""Regression tests for issue #23.

Items the sync marked ``available=0`` (deleted, unpublished, dropped course)
must not surface in the read tools, and ``get_deadlines`` must accept
timezone-aware ISO 8601 bounds without raising ``TypeError``.
All data below is synthetic.
"""

import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest

from uribo_mcp.config import load_settings
from uribo_mcp.db import database
from uribo_mcp.repository import Repository
from uribo_mcp.server import JST, build_server, tool_get_deadlines, tool_get_today

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=JST)


def _seed(settings, *, deadline: str = "2026-12-20T23:59") -> None:
    with database(settings.paths.db_path) as conn:
        repository = Repository(conn)
        for source_id, title in (("assignment/C1/live", "live"), ("assignment/C1/gone", "gone")):
            repository.upsert_item(
                {
                    "source": "beef",
                    "source_id": source_id,
                    "category": "assignment",
                    "title": title,
                    "course_name": "解析学",
                    "deadline": deadline,
                }
            )
        for source_id, title in (("ann/C1/live", "ann-live"), ("ann/C1/gone", "ann-gone")):
            repository.upsert_item(
                {
                    "source": "beef",
                    "source_id": source_id,
                    "category": "announcement",
                    "title": title,
                    "course_name": "解析学",
                }
            )
        conn.execute(
            "UPDATE items SET available=0 WHERE source_id IN ('assignment/C1/gone','ann/C1/gone')"
        )
        conn.commit()


def _titles(items) -> list[str]:
    return sorted(item["title"] for item in items)


def test_get_deadlines_excludes_unavailable_items(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings)
    result = tool_get_deadlines(settings, now=NOW)
    assert _titles(result["deadlines"]) == ["live"]
    assert result["count"] == 1


def test_get_today_excludes_unavailable_items(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings)
    result = tool_get_today(settings, now=NOW)
    assert _titles(result["actions"]) == ["live"]
    assert _titles(result["due_today"]) == ["live"]


def _call(settings, name: str, arguments: dict) -> dict:
    server = build_server(settings)
    result = asyncio.run(server.call_tool(name, arguments))
    if isinstance(result, dict):
        return result
    if isinstance(result, tuple):  # (content blocks, structured content)
        content, structured = result
        if isinstance(structured, dict):
            return structured
        result = content
    return json.loads(result[0].text)


def test_get_unread_excludes_unavailable_items(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings)
    result = _call(settings, "get_unread", {})
    assert "gone" not in _titles(result["items"])
    assert "ann-gone" not in _titles(result["items"])
    assert {"live", "ann-live"} <= set(_titles(result["items"]))


def test_get_course_excludes_unavailable_items(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings)
    result = _call(settings, "get_course", {"course_name": "解析学"})
    assert _titles(result["open_actionable"]) == ["live"]
    assert _titles(result["announcements"]) == ["ann-live"]


def test_get_deadlines_accepts_timezone_aware_date_from(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings)
    result = tool_get_deadlines(
        settings, date_from="2026-12-10T00:00:00+09:00", date_to="2026-12-31", now=NOW
    )
    assert _titles(result["deadlines"]) == ["live"]


def test_get_deadlines_accepts_utc_z_date_from(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings)
    # 2026-12-20T14:00Z is 23:00 JST; the 23:59 JST deadline is still inside.
    inside = tool_get_deadlines(
        settings, date_from="2026-12-20T14:00:00Z", date_to="2026-12-31", now=NOW
    )
    assert _titles(inside["deadlines"]) == ["live"]
    # 2026-12-20T15:00Z is 2026-12-21 00:00 JST; the deadline is already past.
    after = tool_get_deadlines(
        settings, date_from="2026-12-20T15:00:00Z", date_to="2026-12-31", now=NOW
    )
    assert after["deadlines"] == []


def test_get_deadlines_date_to_in_utc_uses_the_jst_date(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed(settings, deadline="2026-12-21T10:00")
    # 2026-12-20T20:00Z is 2026-12-21 05:00 JST, so the bound is the end of 12-21 JST.
    result = tool_get_deadlines(
        settings, date_from="2026-12-20", date_to="2026-12-20T20:00:00Z", now=NOW
    )
    assert _titles(result["deadlines"]) == ["live"]


def test_get_deadlines_handles_timezone_aware_stored_deadline(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    # 14:59Z is 23:59 JST on 12-20.
    _seed(settings, deadline="2026-12-20T14:59:00+00:00")
    result = tool_get_deadlines(
        settings, date_from="2026-12-20", date_to="2026-12-20", now=NOW
    )
    assert _titles(result["deadlines"]) == ["live"]


URIBO_HOST = "kym22-web.ofc.kobe-u.ac.jp"
URIBO_AUTH_ERROR = """<html><head><title>認証エラー</title>
<script>function logout(){ location.href = "/Shibboleth.sso/Logout"; }</script></head>
<body onload="logout();"><center>ログアウトします。</center></body></html>"""
# A signed-in page (header logout link) that is not the notice board: no genre table.
URIBO_NO_GENRE_TABLE = """<html><head><title>掲示板</title></head><body>
<a id="portallogout" href="portal.do?page=logout&ssoLoginRedirect=true&ssoLogoutPage=/Shibboleth.sso/Logout">ログアウト</a>
<p>只今メンテナンス中です。</p></body></html>"""
URIBO_TOP = """<html><head><title>ポータル</title></head><body>
<a id="portallogout" href="portal.do?page=logout&ssoLoginRedirect=true&ssoLogoutPage=/Shibboleth.sso/Logout">ログアウト</a>
</body></html>"""


class _UriboBrowser:
    """Serves the top page, then ``notice`` for the notice board; ``top`` may be the error page."""

    def __init__(self, *, top: str, notice: str) -> None:
        self.top, self.notice = top, notice
        self.current_url = "data:,"
        self.page_source = ""

    def set_page_load_timeout(self, seconds) -> None:
        pass

    def get(self, url: str) -> None:
        self.current_url = url
        self.page_source = self.notice if "_flowId=" in url else self.top

    def execute_script(self, script: str) -> None:
        pass

    def add_cookie(self, cookie) -> None:
        pass

    def get_cookies(self) -> list[dict]:
        return [{"name": "JSESSIONID", "value": "v", "domain": URIBO_HOST}]

    def delete_all_cookies(self) -> None:
        pass

    def quit(self) -> None:
        pass


@pytest.mark.parametrize(
    "top, notice",
    [
        (URIBO_TOP, URIBO_AUTH_ERROR),
        (URIBO_AUTH_ERROR, URIBO_AUTH_ERROR),
        (URIBO_TOP, URIBO_NO_GENRE_TABLE),
    ],
    ids=["notice-auth-error", "top-auth-error", "no-genre-table"],
)
def test_uribo_zero_guard_keeps_rows_available(tmp_path: Path, monkeypatch, top, notice) -> None:
    """A sign-in error or a page without the genre table must not read as 0 notices."""
    import dataclasses

    from uribo_mcp import live
    from uribo_mcp.auth import CookieVault
    from uribo_mcp.sync import synchronize

    settings = load_settings(root=tmp_path)
    settings = dataclasses.replace(
        settings, sync=dataclasses.replace(settings.sync, request_interval_seconds=0)
    )
    with database(settings.paths.db_path) as conn:
        Repository(conn).upsert_item(
            {
                "source": "uribo",
                "source_id": "keiji/4/4/100",
                "category": "announcement",
                "title": "掲示A",
            }
        )
    CookieVault(settings.paths.credentials_dir).save(
        "uribo", [{"name": "JSESSIONID", "value": "v", "domain": URIBO_HOST}]
    )
    monkeypatch.setattr(
        live, "make_chrome_driver", lambda **kwargs: _UriboBrowser(top=top, notice=notice)
    )
    monkeypatch.setattr(live, "_login_once", lambda driver, start, host: None)

    results = synchronize(settings, scope="uribo")

    with database(settings.paths.db_path) as conn:
        row = conn.execute(
            "SELECT available FROM items WHERE source_id='keiji/4/4/100'"
        ).fetchone()
    assert row["available"] == 1
    assert results["uribo"]["status"] == "error"


def test_issue_23_reproduction_script_semantics(tmp_path: Path) -> None:
    """The exact scenario from the issue: missing item, then a +09:00 bound."""
    settings = load_settings(root=tmp_path)
    with database(settings.paths.db_path) as conn:
        repository = Repository(conn)
        repository.upsert_item(
            {
                "source": "beef",
                "source_id": "assignment/c1/1",
                "category": "assignment",
                "title": "Test",
                "deadline": "2026-12-20T23:59",
            }
        )
        repository.mark_items_missing(source="beef", seen_source_ids=[])
    assert tool_get_deadlines(settings, now=NOW)["count"] == 0
    tool_get_deadlines(settings, date_from="2026-12-10T00:00:00+09:00", now=NOW)
