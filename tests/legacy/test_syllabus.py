"""Public syllabus pages (design D11): the parser, and the fetch step of the Uribo-net sync.

Every page is synthetic.  Nothing here reaches the network: the fetch step takes a fake
session, and the Uribo-net pages are a stub of ``fetch_uribo_pages``.
"""

from __future__ import annotations

import json

import pytest
import requests

from uribo_mcp import live
from uribo_mcp import sync as sync_module
from uribo_mcp.auth import CookieVault
from uribo_mcp.config import load_settings
from uribo_mcp.db import database
from uribo_mcp.legacy import syllabus as syllabus_module
from uribo_mcp.legacy.syllabus import (
    MAX_SYLLABUS_REQUESTS,
    fetch_syllabus,
    parse_syllabus,
    syllabus_url,
    valid_key,
)
from uribo_mcp.legacy.uribo import KeijiSnapshot, UriboPageError
from uribo_mcp.live import UriboPages
from uribo_mcp.sync import _syllabus_pause as real_syllabus_pause

# design/recon live.md §5: the synthetic example of a real page.  Its closing tags are
# broken on purpose (``<td …>成績入力担当</th>``) and the text is UTF-8.
LIVE_EXAMPLE = """\
<html><head><meta http-equiv="Content-Type" content="text/html; charset=UTF-8"><title>神戸大学 シラバス</title></head><body>
<table><tr><td align="right">&lt;&lt;　最終更新日：2026年1月1日　&gt;&gt;</td></tr></table>
<table><tr><td class="gaibu-syllabus-title">基本情報</td></tr><tr><td><table border="1">
  <tr><td class="gaibu-syllabus-kihon">科目分類</td><td>専門科目</td>
      <td class="gaibu-syllabus-kihon">開講年次</td><td>1 ･ 2 年</td></tr>
  <tr><td class="gaibu-syllabus-kihon">時間割コード</td><td>3X999</td>
      <td class="gaibu-syllabus-kihon">開講区分</td><td>後期</td></tr>
  <tr><td class="gaibu-syllabus-kihon">開講科目名</td><td>科目X</td>
      <td class="gaibu-syllabus-kihon">曜日・時限等</td><td>木3 (対面)</td></tr>
  <tr><td class="gaibu-syllabus-kihon">成績入力担当</th><td>教員A</td>
      <td class="gaibu-syllabus-kihon">単位数</th><td>2.0</td></tr>
</table></td></tr></table>
<table><tr><td class="gaibu-syllabus-detail">■授業のテーマ</td></tr><tr><td class="gaibu-syllabus">テーマ本文</td></tr></table>
<a name="tanto"><table><tr><td class="gaibu-syllabus-title">担当教員一覧</td></tr><tr><td><table>
  <tr><td class="gaibu-syllabus-detail">教員</td><td class="gaibu-syllabus-detail">所属</td></tr>
  <tr><td class="gaibu-syllabus">教員A</td><td class="gaibu-syllabus">研究科B</td></tr></table></td></tr></table></a>
</body></html>
"""


def utf8_response(body: str, status: int = 200) -> requests.Response:
    """A response as the server sends it: UTF-8 bytes, ``Content-Type`` without a charset."""
    response = requests.Response()
    response.status_code = status
    response._content = body.encode("utf-8")
    response.headers["Content-Type"] = "text/html"
    # What the HTTP adapter does: no charset in a text/* type means ISO-8859-1 to ``requests``.
    response.encoding = requests.utils.get_encoding_from_headers(response.headers)
    return response


class RecordingSession:
    """A stand-in for ``requests.Session``: records each call and what it would have sent."""

    def __init__(self, answer=None) -> None:
        self.cookies = requests.cookies.RequestsCookieJar()
        self.calls: list[dict] = []
        self.answer = answer or (lambda url: utf8_response("", 404))

    def get(self, url: str, **kwargs):
        self.calls.append({"url": url, "kwargs": kwargs, "cookies": list(self.cookies)})
        response = self.answer(url)
        if isinstance(response, Exception):
            raise response
        self.cookies.set("JSESSIONID", "server-set")  # a Set-Cookie must not ride on the next GET
        return response


# ------------------------------------------------------------------- parser
def test_live_example_is_read_from_utf8_bytes_without_a_charset() -> None:
    session = RecordingSession(lambda url: utf8_response(LIVE_EXAMPLE))
    fetched = fetch_syllabus(session, 2026, "15", "3X999")
    assert fetched.http_status == 200 and isinstance(fetched.content, bytes)
    assert "テーマ本文" not in utf8_response(LIVE_EXAMPLE).text  # requests would guess ISO-8859-1

    page = parse_syllabus(fetched.content)

    assert page.fields["単位数"] == "2.0"  # after a broken closing tag
    assert page.fields["成績入力担当"] == "教員A"
    assert page.fields["曜日・時限等"] == "木3 (対面)"
    assert page.fields["開講区分"] == "後期"
    assert page.fields["時間割コード"] == "3X999"
    assert page.fields["授業のテーマ"] == "テーマ本文"
    assert page.instructors == [{"name": "教員A", "affiliation": "研究科B"}]
    assert page.last_updated == "2026-01-01"
    assert page.to_json_value()["fields"]["単位数"] == "2.0"


def test_detail_sections_keep_line_breaks_entities_and_their_own_text() -> None:
    page = parse_syllabus(
        """<html><body>
<p>最終更新日：2025年12月5日</p>
<table><tr><td class="gaibu-syllabus-detail">■到達目標</td></tr>
<tr><td class="gaibu-syllabus">第1文。<br>第2文 &amp; 第3文。<br /><br /><br />末尾</td></tr></table>
<table><tr><td class="gaibu-syllabus-detail">■成績評価方法</td></tr>
<tr><td class="gaibu-syllabus"><table><tr><td>試験 60%</td></tr><tr><td>課題 40%</td></tr></table></td></tr></table>
<table><tr><td class="gaibu-syllabus-detail">■教科書</td></tr><tr><td class="gaibu-syllabus">なし</td></tr></table>
</body></html>
<div>ページの外の文字</div>"""
    )
    assert list(page.fields) == ["到達目標", "成績評価方法", "教科書"]
    assert page.fields["到達目標"] == "第1文。\n第2文 & 第3文。\n\n末尾"
    assert page.fields["成績評価方法"] == "試験 60%\n課題 40%"
    assert page.fields["教科書"] == "なし"  # the last field stops at </body>
    assert page.last_updated == "2025-12-05"
    assert page.instructors == []


def test_a_page_that_is_not_a_syllabus_reads_as_empty() -> None:
    for body in (b"", b"<html><body>404 Not Found</body></html>", "<h1>Forbidden</h1>"):
        page = parse_syllabus(body)
        assert (page.fields, page.instructors, page.last_updated) == ({}, [], None)


def test_invalid_utf8_bytes_do_not_raise() -> None:
    page = parse_syllabus(LIVE_EXAMPLE.encode("utf-8")[:-1] + b"\xff\xfe")
    assert page.fields["単位数"] == "2.0"


# --------------------------------------------------------------- the request
def test_the_url_follows_the_public_static_page_form() -> None:
    assert syllabus_url(2026, "15", "3X999") == (
        "https://kym22-web.ofc.kobe-u.ac.jp/kobe_syllabus/2026/15/data/2026_3X999.html"
    )


@pytest.mark.parametrize(
    "key",
    [
        (2026, "../x", "3X999"),
        (2026, "15", "3X999/../../a"),
        (2026, "15", "3X999?x=1"),
        (2026, "15", ""),
        (2026, "", "3X999"),
        (2026, "15", "3X 999"),
        (None, "15", "3X999"),
        ("2026", "15", "3X999"),
        (1, "15", "3X999"),
    ],
)
def test_a_key_that_could_change_the_url_is_refused(key) -> None:
    assert valid_key(*key) is False
    with pytest.raises(ValueError):
        syllabus_url(*key)


def test_the_request_carries_no_cookie_and_follows_no_redirect() -> None:
    session = RecordingSession(lambda url: utf8_response(LIVE_EXAMPLE))
    session.cookies.set("JSESSIONID", "leftover")  # even a polluted jar is emptied afterwards
    fetch_syllabus(session, 2026, "15", "3X999")
    fetch_syllabus(session, 2026, "15", "3X998")
    first, second = session.calls
    assert first["cookies"] != [] and second["cookies"] == []  # the 2nd GET did not inherit
    for call in session.calls:
        kwargs = call["kwargs"]
        assert set(kwargs["headers"]) == {"User-Agent"}
        assert "cookies" not in kwargs and "auth" not in kwargs
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] > 0
    assert len(session.cookies) == 0


def test_a_new_session_has_no_cookie_and_sends_none() -> None:
    session = syllabus_module.new_session()
    assert len(session.cookies) == 0
    prepared = session.prepare_request(requests.Request("GET", syllabus_url(2026, "15", "3X999")))
    assert "Cookie" not in prepared.headers and "Authorization" not in prepared.headers


def test_a_non_200_answer_gives_no_content() -> None:
    session = RecordingSession(lambda url: utf8_response("<html>not here</html>", 404))
    fetched = fetch_syllabus(session, 2026, "15", "3X999")
    assert (fetched.http_status, fetched.content) == (404, None)


# ------------------------------------------------------------ the sync step
def portfolio_page(courses: list[tuple[int, str, str]]) -> str:
    rows = "".join(
        f'<tr><td></td><td><a href="/campusweb/campussquare.do?_flowExecutionKey=_cT_kT'
        f"&amp;_eventId=detailRishu&amp;nendo={year}&amp;jikanwariShozokuCd={shozoku}"
        f'&amp;jikanwariCd={code}">科目{code}</a></td><td class="menu"></td><td>月1</td></tr>'
        for year, shozoku, code in courses
    )
    return (
        '<html><body><form name="SearchForm"><select id="gakkiKbnCd" name="gakkiKbnCd">'
        '<option value="6" selected="selected">第4クォーター</option></select></form>'
        '<table class="list_tbl"><thead><tr><th></th><th>科目</th><th></th><th>曜日・時限</th></tr>'
        f"</thead><tbody>{rows}</tbody></table></body></html>"
    )


class Harness:
    def __init__(self, settings, monkeypatch) -> None:
        self.settings = settings
        self.session = RecordingSession()
        self.pauses: list[float] = []
        self.pages = UriboPages(keiji_top="<html>top</html>")
        monkeypatch.setattr(sync_module, "_syllabus_session", lambda: self.session)
        monkeypatch.setattr(
            sync_module,
            "_syllabus_pause",
            lambda s: self.pauses.append(s.sync.request_interval_seconds),
        )
        monkeypatch.setattr(live, "fetch_uribo_pages", lambda settings, **kw: self.pages)
        monkeypatch.setattr(
            "uribo_mcp.legacy.uribo.collect_keiji", lambda top, genres: KeijiSnapshot(complete=True)
        )

    def sees(self, *courses: tuple[int, str, str]) -> None:
        self.pages.portfolio = portfolio_page(list(courses))

    def sync(self) -> dict:
        return sync_module._sync_uribo(self.settings)

    @property
    def urls(self) -> list[str]:
        return [call["url"] for call in self.session.calls]

    def rows(self) -> dict[tuple, tuple]:
        with database(self.settings.paths.db_path) as conn:
            return {
                (r["academic_year"], r["shozoku_code"], r["course_code"]): (
                    r["http_status"],
                    r["last_updated"],
                    r["fields_json"],
                )
                for r in conn.execute("SELECT * FROM syllabi")
            }


@pytest.fixture
def harness(tmp_path, monkeypatch) -> Harness:
    return Harness(load_settings(root=tmp_path), monkeypatch)


def test_a_course_is_requested_once_across_syncs_even_when_the_page_is_404(harness) -> None:
    harness.sees((2026, "15", "3X999"))
    first = harness.sync()
    second = harness.sync()
    assert harness.urls == [syllabus_url(2026, "15", "3X999")]  # one GET for two syncs
    assert harness.rows() == {(2026, "15", "3X999"): (404, None, "{}")}  # the 404 was recorded
    assert first["syllabi"]["http_errors"] == 1 and second["syllabi"]["fetched"] == 0


def test_a_fetched_page_is_stored_and_not_requested_again(harness) -> None:
    harness.session.answer = lambda url: utf8_response(LIVE_EXAMPLE)
    harness.sees((2026, "15", "3X999"))
    result = harness.sync()
    harness.sync()
    assert len(harness.urls) == 1 and result["syllabi"]["ok"] == 1
    status, last_updated, fields_json = harness.rows()[(2026, "15", "3X999")]
    assert (status, last_updated) == (200, "2026-01-01")
    stored = json.loads(fields_json)
    assert stored["fields"]["単位数"] == "2.0"
    assert stored["instructors"] == [{"name": "教員A", "affiliation": "研究科B"}]


def test_one_sync_requests_at_most_twenty_pages(harness) -> None:
    assert MAX_SYLLABUS_REQUESTS == 20
    codes = [(2026, "15", f"3X{n:03d}") for n in range(25)]
    harness.sees(*codes)
    first = harness.sync()
    assert len(harness.urls) == 20 and first["syllabi"]["pending"] == 5
    assert harness.urls == [syllabus_url(*key) for key in codes[:20]]
    second = harness.sync()  # the rest follows on the next sync, never the same ones again
    assert harness.urls[20:] == [syllabus_url(*key) for key in codes[20:]]
    assert second["syllabi"]["fetched"] == 5 and second["syllabi"]["pending"] == 0
    assert len(harness.rows()) == 25


def test_requests_are_spaced_by_the_configured_interval(harness, monkeypatch) -> None:
    harness.sees((2026, "15", "3X001"), (2026, "15", "3X002"), (2026, "15", "3X003"))
    harness.sync()
    assert harness.settings.sync.request_interval_seconds >= 3
    assert harness.pauses == [harness.settings.sync.request_interval_seconds] * 3
    slept: list[float] = []
    monkeypatch.setattr(sync_module.time, "sleep", slept.append)
    real_syllabus_pause(harness.settings)
    assert slept == [harness.settings.sync.request_interval_seconds]


def test_no_cookie_is_sent_even_when_a_uribo_cookie_is_stored(harness) -> None:
    CookieVault(harness.settings.paths.credentials_dir).save(
        "uribo", [{"name": "JSESSIONID", "value": "uribo-secret-value", "domain": "kym22-web.ofc.kobe-u.ac.jp"}]
    )
    harness.sees((2026, "15", "3X001"), (2026, "15", "3X002"))
    harness.sync()
    assert len(harness.session.calls) == 2
    for call in harness.session.calls:
        assert call["cookies"] == []  # nothing in the jar when the request is made
        assert set(call["kwargs"]["headers"]) == {"User-Agent"}
        assert "cookies" not in call["kwargs"] and "auth" not in call["kwargs"]
        assert "uribo-secret-value" not in repr(call)


def test_only_courses_seen_in_this_fetch_are_requested(harness) -> None:
    """A row left from an earlier term (not on the portfolio now) is not fetched."""
    with database(harness.settings.paths.db_path) as conn:
        conn.execute(
            "INSERT INTO registered_courses(academic_year, shozoku_code, course_code) VALUES (2025, '20', '2U001')"
        )
        conn.commit()
    harness.sees((2026, "15", "3X999"))
    harness.sync()
    assert harness.urls == [syllabus_url(2026, "15", "3X999")]
    with database(harness.settings.paths.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM registered_courses").fetchone()[0] == 2  # row kept
    assert set(harness.rows()) == {(2026, "15", "3X999")}


def test_nothing_is_requested_when_the_portfolio_was_not_read(harness) -> None:
    with database(harness.settings.paths.db_path) as conn:
        conn.execute(
            "INSERT INTO registered_courses(academic_year, shozoku_code, course_code) VALUES (2026, '15', '3X999')"
        )
        conn.commit()
    harness.pages.portfolio = None
    harness.pages.portfolio_failures = ["portfolio: the page failed"]
    with pytest.raises(UriboPageError):
        harness.sync()
    harness.pages.portfolio = "<html>not the portfolio</html>"
    harness.pages.portfolio_failures = []
    with pytest.raises(UriboPageError):
        harness.sync()
    assert harness.urls == []


def test_a_network_error_stores_nothing_and_is_retried_next_time(harness) -> None:
    harness.sees((2026, "15", "3X001"), (2026, "15", "3X002"))
    harness.session.answer = lambda url: requests.ConnectionError("down")
    result = harness.sync()  # a syllabus problem is not a sync error
    assert result["syllabi"]["network_error"] == "ConnectionError"
    assert len(harness.urls) == 1  # the batch stops at the first network error
    assert harness.rows() == {}
    harness.session.answer = lambda url: utf8_response("", 404)
    harness.sync()
    assert len(harness.urls) == 3 and len(harness.rows()) == 2


def test_the_syllabus_step_runs_even_when_another_uribo_part_failed(harness) -> None:
    harness.sees((2026, "15", "3X999"))
    harness.pages.kyuko_failures = ["kyuko: a week failed"]
    with pytest.raises(UriboPageError, match="a week failed"):
        harness.sync()
    assert set(harness.rows()) == {(2026, "15", "3X999")}


def test_a_key_that_is_not_safe_for_a_url_is_never_requested(harness) -> None:
    harness.sees((2026, "15", "3X999"), (2026, "15", "A/../B"), (2026, "..", "3X998"))
    harness.sync()
    assert harness.urls == [syllabus_url(2026, "15", "3X999")]


@pytest.mark.parametrize("status", [500, 503, 302, 301, 403])
def test_only_200_and_404_settle_a_course_any_other_status_is_retried(harness, status) -> None:
    """A server hiccup on one day must not leave the term's syllabus empty for good (RW3 S9)."""
    harness.sees((2026, "15", "3X001"), (2026, "15", "3X002"))
    harness.session.answer = lambda url: utf8_response("<html>busy</html>", status)
    first = harness.sync()
    assert harness.rows() == {}  # nothing stored: neither 5xx nor 3xx is an answer about the page
    assert len(harness.urls) == 2 and first["syllabi"]["retry_later"] == 2
    assert first["syllabi"]["http_errors"] == 0 and first["syllabi"]["network_error"] is None

    harness.session.answer = lambda url: utf8_response("", 404)  # the next sync asks again
    second = harness.sync()
    assert len(harness.urls) == 4 and second["syllabi"]["retry_later"] == 0
    assert set(harness.rows()) == {(2026, "15", "3X001"), (2026, "15", "3X002")}
    third = harness.sync()
    assert len(harness.urls) == 4 and third["syllabi"]["fetched"] == 0  # settled now


def test_a_retried_status_still_counts_against_the_twenty_page_limit(harness) -> None:
    codes = [(2026, "15", f"3X{n:03d}") for n in range(25)]
    harness.sees(*codes)
    harness.session.answer = lambda url: utf8_response("", 503)
    first = harness.sync()
    assert len(harness.urls) == 20 and first["syllabi"]["retry_later"] == 20
    assert first["syllabi"]["pending"] == 5
    assert harness.session.calls and all(call["cookies"] == [] for call in harness.session.calls)
