"""Uribo-net: URL allow-list, sign-in error handling and notice completeness.

Browsers are fakes; no university page is opened.  Page HTML is synthetic
and keeps only the structure of the real screens.
"""

from __future__ import annotations

import dataclasses
import functools

import pytest

from uribo_mcp import live
from uribo_mcp.auth import CookieVault
from uribo_mcp.config import load_settings
from uribo_mcp.db import database
from uribo_mcp.errors import AuthenticationRequired
from uribo_mcp.legacy.uribo import UriboPageError
from uribo_mcp.repository import Repository

HOST = "kym22-web.ofc.kobe-u.ac.jp"
BASE = f"https://{HOST}"
DO = f"{BASE}/campusweb/campussquare.do"
TOP = f"{BASE}/campusweb/"
KEIJI = f"{DO}?_flowId=KJW0001100-flow"
KEY = "_cTEST-0000_kTEST-0001"

ALLOWED = [
    TOP,
    f"{BASE}/favicon.ico",
    KEIJI,
    f"{DO}?_flowId=KHW0001100-flow",
    f"{DO}?_flowId=JPW0001000-flow",
    f"{DO}?_flowExecutionKey={KEY}&_eventId=dispKeijiListGenre&keijitype=4&genrecd=3",
    f"{DO}?_flowExecutionKey={KEY}&_eventId_linkSearch=_eventId_linkSearch&shozokuCode=15"
    "&gakunen=&kyokanCode=&day=20261221&dispData=all&dispType=koma",
]

REFUSED = [
    f"{DO}?_flowExecutionKey={KEY}&_eventId=displayMidoku&keijitype=4&genrecd=4&seqNo=1",
    f"{DO}?_flowExecutionKey={KEY}&_eventId=confirm&keijitype=4&genrecd=3&seqNo=1",
    f"{DO}?_flowExecutionKey={KEY}&_eventId=detailRishu&nendo=2026&jikanwariShozokuCd=15"
    "&jikanwariCd=3X999",
    f"{DO}?_flowExecutionKey={KEY}&_eventId=syllabus",
    f"{DO}?_flowId=RSW0001000-flow",
    f"{DO}?_flowId=SIW0001200-flow",
    f"{DO}?_flowId=ENW3002000-flow",
    # Variations around the allowed forms.
    f"{DO}?_flowId=KJW0001100-flow&_eventId=confirm",
    f"{DO}?_flowId=KJW0001100-flow&_flowId=RSW0001000-flow",
    f"{DO}?_eventId=dispKeijiListGenre&keijitype=4&genrecd=3",
    f"{DO}?_flowExecutionKey={KEY}&_eventId=dispKeijiListGenre&keijitype=4&genrecd=3&seqNo=1",
    f"{DO}?_flowExecutionKey={KEY}&_eventId_linkSearch=x&_eventId=confirm",
    f"{DO}?_flowExecutionKey={KEY}&_eventId_getMidoku=1",
    f"{TOP}?page=logout",
    f"{BASE}/campusweb/portal.do?page=logout&ssoLogoutPage=/Shibboleth.sso/Logout",
    f"http://{HOST}/campusweb/",
    "https://knossos.center.kobe-u.ac.jp/campusweb/",
    # The host must match as written: no userinfo, no port, no path parameters (RW3 S2).
    f"https://user@{HOST}/campusweb/",
    f"https://user:pw@{HOST}/campusweb/",
    f"https://{HOST}:8443/campusweb/",
    f"https://{HOST}:443/campusweb/",
    f"https://{HOST.upper()}/campusweb/",
    f"{BASE}/campusweb/campussquare.do;x?_flowId=KJW0001100-flow",
    f"{BASE}/campusweb/;jsessionid=x",
]


class _Recorder:
    def __init__(self) -> None:
        self.opened: list[str] = []

    def get(self, url: str) -> None:
        self.opened.append(url)

    def execute_script(self, script: str) -> None:
        pass


@pytest.mark.parametrize("url", ALLOWED)
def test_guarded_get_opens_the_five_read_only_forms(url: str) -> None:
    driver = _Recorder()
    live.guarded_get(driver, url)
    assert driver.opened == [url]


@pytest.mark.parametrize("url", REFUSED)
def test_guarded_get_refuses_other_events_and_flows(url: str) -> None:
    driver = _Recorder()
    paced: list[bool] = []
    with pytest.raises(PermissionError):
        live.guarded_get(driver, url, before=lambda: paced.append(True))
    assert driver.opened == [] and paced == []


@pytest.mark.parametrize(
    "url, shown",
    [
        (f"https://alice:s3cretpw@{HOST}/campusweb/?SAMLRequest=zzz", f"{HOST}/campusweb/"),
        (f"https://alice@{HOST}:8443/campusweb/", f"{HOST}:8443/campusweb/"),
        (f"https://:onlypw@{HOST}/campusweb/", f"{HOST}/campusweb/"),
        (f"https://alice:s3cretpw@{HOST}:notaport/campusweb/", f"{HOST}/campusweb/"),
    ],
)
def test_a_refused_url_is_shown_without_user_info_or_query(url: str, shown: str) -> None:
    with pytest.raises(PermissionError) as caught:
        live.guarded_get(_Recorder(), url)
    message = str(caught.value)
    assert message.endswith(shown), message
    for secret in ("alice", "s3cretpw", "onlypw", "SAMLRequest"):
        assert secret not in message, message
    assert live._url_label(url) == shown


# ------------------------------------------------------------------ fake site
AUTH_ERROR = """<html><head><title>認証エラー</title>
<script>function logout(){ location.href = "/Shibboleth.sso/Logout"; }</script></head>
<body onload="logout();"><center>ログアウトします。</center></body></html>"""

HEADER = (
    '<div id="system-menu-logout"><a id="portallogout" '
    'href="portal.do?page=logout&ssoLoginRedirect=true&ssoLogoutPage=/Shibboleth.sso/Logout">'
    "ログアウト</a></div>"
)
TOP_PAGE = f"<html><head><title>ポータル</title></head><body>{HEADER}<p>トップ</p></body></html>"


def _genre_row(keijitype: str, genrecd: str, name: str, count: str) -> str:
    href = (
        f"campussquare.do?_flowExecutionKey={KEY}&_eventId=dispKeijiListGenre"
        f"&keijitype={keijitype}&genrecd={genrecd}"
    )
    return f'<tr><td>&nbsp;&nbsp;<a href="{href}">{name}</a></td><td align="center"><font>{count}</font></td></tr>'


def keiji_top(counts: dict[str, int]) -> str:
    rows = "".join(
        _genre_row(*key.split("/"), f"ジャンル{key}", f"{count}件") for key, count in counts.items()
    )
    return f"""<html><head><title>掲示板</title></head><body>{HEADER}
<table border="1" class="normal sp-table-none">
<tr><th class="keiji-input">ジャンル</th><th class="keiji-input">件数</th></tr>
<tr><td><a href="campussquare.do?_flowExecutionKey={KEY}&_eventId=displayOshirase">お知らせ掲示板</a></td><td>-</td></tr>
{rows}
</table>
<table border="1" class="normal sp-table-break4"><thead><tr>
<th>掲載日時</th><th>表題</th><th>返信<br>未読</th><th>ジャンル</th><th>所属</th><th>氏名</th><th>掲示期間</th>
</tr></thead><tbody></tbody></table>
</body></html>"""


def genre_page(key: str, seqs: list[int]) -> str:
    keijitype, genrecd = key.split("/")
    rows = "".join(
        f"""<tr><td>ジャンル{key}</td><td><a href="campussquare.do?_flowExecutionKey=_cG_kG&_eventId=confirm&keijitype={keijitype}&genrecd={genrecd}&seqNo={seq}">掲示{seq}</a></td>
<td>-</td><td>2026/12/01から<br>2027/03/31まで</td><td>2026/12/01 10:00:00</td></tr>"""
        for seq in seqs
    )
    return f"""<html><head><title>掲示板</title></head><body>{HEADER}
<table border="1" class="normal sp-table-break4"><thead><tr>
<th>ジャンル</th><th>表題</th><th>返信<br>未読</th><th>掲示期間</th><th>掲載日時</th>
</tr></thead><tbody>{rows}</tbody></table></body></html>"""


def kyuko_page(monday: tuple[int, int, int], first_cell: str = "<td></td>") -> str:
    """A class-cancellation week with one 1限 cell on Monday (see test_class_sessions)."""
    from datetime import date, timedelta

    start = date(*monday)
    following = (start + timedelta(days=7)).strftime("%Y%m%d")
    heads = "".join(
        f'<th class="kyuko-date-jigen"{" colspan=2" if offset == 0 else ""}>'
        f"{(start + timedelta(days=offset)).month}月{(start + timedelta(days=offset)).day}日</th>"
        for offset in range(7)
    )
    link = (
        f'<a href="campussquare.do?_flowExecutionKey={KEY}&_eventId_linkSearch=_eventId_linkSearch'
        f'&shozokuCode=15&gakunen=&kyokanCode=&day={following}&dispData=all&dispType=koma">週&gt;&gt;</a>'
    )
    return (
        f"<html><body>{HEADER}{link}<table class=\"kyuko-kyukohoko\"><tr><th></th>{heads}<th></th></tr>"
        f'<tr><th class="kyuko-date-jigen">1限</th>{first_cell}{"<td></td>" * 7}<th>1限</th></tr>'
        "</table></body></html>"
    )


# The cancellation that the sync tests below seed as kyuko/20261214/1/3X999.
CANCELLED_CELL = '<td class="kyuko-kyuko"><table><tr><td>3X999<br>教室A<br>教員A<br><br>科目X</td></tr></table></td>'


PORTFOLIO_PAGE = (
    f'<html><body>{HEADER}<select name="gakkiKbnCd"><option selected>第4クォーター</option></select>'
    '<table class="list_tbl"><thead><tr><th>科目</th><th>曜日・時限</th></tr></thead></table></body></html>'
)


class FakeSite:
    """What Uribo-net answers; ``signed_in`` flips when the fake login works."""

    def __init__(
        self,
        *,
        signed_in: bool = True,
        expired: str = "page",
        login_works: bool = False,
        counts: dict[str, int] | None = None,
        genres: dict[str, str] | None = None,
    ) -> None:
        self.signed_in = signed_in
        self.expired = expired  # page | logout_url | other_host
        self.login_works = login_works
        self.counts = counts if counts is not None else {"4/3": 2, "4/4": 1}
        self.genres = genres if genres is not None else {
            "4/3": genre_page("4/3", [501, 502]),
            "4/4": genre_page("4/4", [601]),
        }

    def answer(self, url: str) -> tuple[str, str]:
        if url.endswith("/favicon.ico"):
            return url, ""
        if not self.signed_in:
            if self.expired == "logout_url":
                return f"{BASE}/Shibboleth.sso/Logout", "<html><body></body></html>"
            if self.expired == "other_host":
                return "https://knossos.center.kobe-u.ac.jp/auth/realms/x/login", "<html></html>"
            return url, AUTH_ERROR
        if url == TOP:
            return url, TOP_PAGE
        if url == KEIJI:
            return url, keiji_top(self.counts)
        if url == f"{DO}?_flowId=KHW0001100-flow":
            return url, kyuko_page((2026, 12, 14), CANCELLED_CELL)
        if "_eventId_linkSearch" in url and "day=20261221" in url:
            return url, kyuko_page((2026, 12, 21))
        if url == f"{DO}?_flowId=JPW0001000-flow":
            return url, PORTFOLIO_PAGE
        if "dispKeijiListGenre" in url:
            key = url.split("keijitype=")[1].split("&")[0] + "/" + url.split("genrecd=")[1]
            return url, self.genres.get(key, AUTH_ERROR)
        raise AssertionError(f"unexpected URL {url}")


class FakeBrowser:
    def __init__(self, site: FakeSite, events: list[str]) -> None:
        self.site = site
        self.events = events
        self.current_url = "data:,"
        self.page_source = ""
        self.opened: list[str] = []
        self.cookies: list[dict] = []
        self.closed = False

    def set_page_load_timeout(self, seconds) -> None:
        pass

    def get(self, url: str) -> None:
        self.opened.append(url)
        self.events.append(f"get {url}")
        self.current_url, self.page_source = self.site.answer(url)

    def execute_script(self, script: str) -> None:
        pass

    def add_cookie(self, cookie: dict) -> None:
        self.cookies.append(cookie)

    def get_cookies(self) -> list[dict]:
        return list(self.cookies)

    def execute_cdp_cmd(self, command: str, params: dict) -> None:
        assert command == "Network.clearBrowserCookies"
        self.events.append("clear cookies")
        self.cookies.clear()

    def delete_all_cookies(self) -> None:
        self.cookies.clear()

    def quit(self) -> None:
        self.closed = True


@pytest.fixture
def harness(tmp_path, monkeypatch):
    settings = load_settings(root=tmp_path)
    events: list[str] = []
    sleeps: list[float] = []
    logins: list[str] = []

    def make(site: FakeSite, *, saved_cookies: bool = True):
        if saved_cookies:
            CookieVault(settings.paths.credentials_dir).save(
                "uribo", [{"name": "JSESSIONID", "value": "v", "domain": HOST}]
            )
        browser = FakeBrowser(site, events)

        def fake_login(driver, start_url, expected_host):
            logins.append(start_url)
            events.append("login")
            assert expected_host == HOST
            if site.login_works:
                site.signed_in = True

        monkeypatch.setattr(live, "_login_once", fake_login)
        monkeypatch.setattr(
            live,
            "fetch_uribo_pages",
            functools.partial(
                live.fetch_uribo_pages, driver_factory=lambda: browser, sleep=sleeps.append
            ),
        )
        return browser

    return settings, make, events, logins, sleeps


# ----------------------------------------------------------- sign-in handling
@pytest.mark.parametrize("expired", ["page", "logout_url", "other_host"])
def test_auth_error_at_top_clears_cookies_and_logs_in_once(harness, expired) -> None:
    settings, make, events, logins, _ = harness
    browser = make(FakeSite(signed_in=False, expired=expired, login_works=False))
    with pytest.raises(AuthenticationRequired):
        live.fetch_uribo_pages(settings)
    assert len(logins) == 1
    assert events.index("clear cookies") < events.index("login")
    assert browser.closed
    assert KEIJI not in browser.opened  # stopped before the notice board


def test_login_that_fixes_the_session_continues(harness) -> None:
    settings, make, events, logins, _ = harness
    browser = make(FakeSite(signed_in=False, login_works=True))
    pages = live.fetch_uribo_pages(settings)
    assert len(logins) == 1
    assert events.index("clear cookies") < events.index("login")
    assert set(pages.keiji_genres) == {"4/3", "4/4"} and pages.failures == []
    assert browser.opened[-3:][0] == KEIJI


def test_without_saved_cookies_one_login_only(harness) -> None:
    settings, make, _, logins, _ = harness
    make(FakeSite(signed_in=False, expired="other_host"), saved_cookies=False)
    with pytest.raises(AuthenticationRequired):
        live.fetch_uribo_pages(settings)
    assert len(logins) == 1


def test_valid_cookies_need_no_login_and_requests_are_paced(harness) -> None:
    settings, make, _, logins, sleeps = harness
    browser = make(FakeSite())
    pages = live.fetch_uribo_pages(settings)
    assert logins == []
    # favicon (cookie injection), top, two class-cancellation weeks, the
    # portfolio, notice board, two genres.
    assert len(browser.opened) == 8 and pages.requests == 7
    assert sleeps == [settings.sync.request_interval_seconds] * 7  # between all 8 opens, favicon included
    assert all("_eventId=confirm" not in url for url in browser.opened)


def test_notice_board_sign_in_error_is_a_page_error(harness) -> None:
    settings, make, _, logins, _ = harness
    site = FakeSite()
    browser = make(site)
    original = site.answer
    site.answer = lambda url: (url, AUTH_ERROR) if url == KEIJI else original(url)
    # The notice board fails on its own: no genre is opened, nothing of it is
    # returned, and the sync reports the error (the other screens still read).
    pages = live.fetch_uribo_pages(settings)
    assert pages.keiji_top == "" and pages.keiji_genres == {}
    assert any("UriboPageError" in failure for failure in pages.failures)
    assert not any("dispKeijiListGenre" in url for url in browser.opened)
    assert logins == [] and browser.closed
    from uribo_mcp.sync import _sync_uribo

    with pytest.raises(UriboPageError, match="keiji"):
        _sync_uribo(settings)


def test_genre_pages_are_capped(harness) -> None:
    settings, make, _, _, _ = harness
    counts = {f"4/{n}": 1 for n in range(1, 9)}
    browser = make(FakeSite(counts=counts, genres={k: genre_page(k, [1]) for k in counts}))
    pages = live.fetch_uribo_pages(settings)
    assert len(pages.keiji_genres) == live.MAX_KEIJI_GENRE_PAGES
    assert sum("dispKeijiListGenre" in url for url in browser.opened) == 6


# --------------------------------------------------------- sync completeness
def _seed(settings, rows: list[tuple[str, str]]) -> None:
    with database(settings.paths.db_path) as conn:
        repository = Repository(conn)
        for source_id, category in rows:
            repository.upsert_item(
                {"source": "uribo", "source_id": source_id, "category": category, "title": source_id}
            )


def _available(settings) -> dict[str, int]:
    with database(settings.paths.db_path) as conn:
        return {
            row["source_id"]: row["available"]
            for row in conn.execute("SELECT source_id, available FROM items WHERE source='uribo'")
        }


def _no_interval(settings):
    return dataclasses.replace(
        settings, sync=dataclasses.replace(settings.sync, request_interval_seconds=0)
    )


def test_complete_read_hides_only_missing_keiji_rows(harness) -> None:
    from uribo_mcp.sync import _sync_uribo

    settings, make, _, _, _ = harness
    _seed(settings, [("keiji/4/3/400", "announcement"), ("kyuko/20261214/1/3X999", "class_change")])
    make(FakeSite())
    result = _sync_uribo(settings)
    assert result["complete"] is True and result["unavailable"] == 1
    assert _available(settings) == {
        "keiji/4/3/400": 0,
        "kyuko/20261214/1/3X999": 1,
        "keiji/4/3/501": 1,
        "keiji/4/3/502": 1,
        "keiji/4/4/601": 1,
    }


def test_short_genre_skips_mark_missing(harness) -> None:
    from uribo_mcp.sync import _sync_uribo

    settings, make, _, _, _ = harness
    _seed(settings, [("keiji/4/3/400", "announcement")])
    # The start screen says 3 notices in 4/3, the list shows 2.
    make(FakeSite(counts={"4/3": 3, "4/4": 1}))
    result = _sync_uribo(settings)
    assert result["complete"] is False and result["unavailable"] == 0
    assert result["shortfalls"] == ["4/3: read 2 of 3"]
    assert _available(settings)["keiji/4/3/400"] == 1
    assert _available(settings)["keiji/4/3/501"] == 1


def test_failed_genre_keeps_rows_and_reports_error(harness) -> None:
    from uribo_mcp.sync import _sync_uribo

    settings, make, _, _, _ = harness
    _seed(settings, [("keiji/4/3/400", "announcement")])
    make(FakeSite(genres={"4/3": genre_page("4/3", [501, 502]), "4/4": AUTH_ERROR}))
    with pytest.raises(UriboPageError, match="4/4"):
        _sync_uribo(settings)
    available = _available(settings)
    assert available["keiji/4/3/400"] == 1 and available["keiji/4/3/501"] == 1


def test_sync_status_is_ok_when_only_counts_fall_short(harness) -> None:
    from uribo_mcp.sync import synchronize

    settings, make, _, _, _ = harness
    make(FakeSite(counts={"4/3": 3, "4/4": 1}))
    results = synchronize(_no_interval(settings), scope="uribo")
    assert results["uribo"]["status"] == "ok" and results["uribo"]["complete"] is False


def test_genre_table_without_genre_links_is_not_complete(harness) -> None:
    """A genre table that lists no genre must not hide the stored notices (RW3 S1)."""
    from uribo_mcp.sync import _sync_uribo

    settings, make, _, _, _ = harness
    _seed(settings, [(f"keiji/4/3/{n}", "announcement") for n in (1, 2, 3)])
    make(FakeSite(counts={}, genres={}))  # headings 「ジャンル」「件数」 and no genre link
    result = _sync_uribo(settings)
    assert result["complete"] is False and result["unavailable"] == 0
    assert result["shortfalls"] == ["keiji: no genre link was read from the genre table"]
    assert set(_available(settings).values()) == {1}


# ------------------------------------------------------------ request interval
def _timeline(events: list[str]) -> list[str]:
    return [e.split()[0] for e in events if e.startswith(("get ", "sleep "))]


@pytest.mark.parametrize("start", ["saved_valid", "saved_rejected", "no_cookies"])
def test_no_two_uribo_fetches_are_closer_than_the_interval(harness, monkeypatch, start) -> None:
    """Favicon, the login's own page and the top page after it are paced too (RW3 S3)."""
    settings, make, events, _, _ = harness
    site = FakeSite(signed_in=start == "saved_valid", login_works=True)
    browser = make(site, saved_cookies=start != "no_cookies")

    def login_that_opens_a_page(driver, start_url, expected_host):
        events.append("login")
        driver.get(start_url)  # what _login_once does first
        site.signed_in = True

    monkeypatch.setattr(live, "_login_once", login_that_opens_a_page)
    live.fetch_uribo_pages(settings, sleep=lambda seconds: events.append(f"sleep {seconds}"))
    assert settings.sync.request_interval_seconds >= 3
    gaps = [e for e in events if e.startswith("sleep ")]
    assert all(float(e.split()[1]) >= settings.sync.request_interval_seconds for e in gaps)
    timeline = _timeline(events)
    assert len(timeline) > 8 and timeline[0] == "get" and browser.closed
    assert all(
        not (a == "get" and b == "get") for a, b in zip(timeline, timeline[1:], strict=False)
    ), timeline
