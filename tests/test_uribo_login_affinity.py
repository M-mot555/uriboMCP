"""Uribo-net behind its load balancer: the login path must keep one server.

Uribo-net runs on several servers behind a load balancer that pins a browser
to one server with the ``BIGipServerweb_pool`` cookie.  The CampusSquare
session (``JSESSIONID``), the Shibboleth session and every
``_flowExecutionKey`` exist on one server only.  Observed on the live site
(KL, counts and cookie names only):

- A request without the pin cookie is answered with one (the favicon load
  before the saved cookies are restored gets one).
- The login starts with no pin (every cookie was cleared), so the page it
  lands on loads its parts in parallel without one, and their answers set
  different pins (five different values in KL r2).  The browser keeps the
  last one to arrive, which need not be the server that holds the new
  session, and it can arrive after later pages were opened.
- A ``_flowExecutionKey`` link sent to a server that did not issue the key is
  answered with CampusSquare's sign-in error page, whose ``onload``
  ``logout()`` ends the session; every later screen then fails (K12 (b):
  this week's class cancellations read, then "週>>", the portfolio and the
  notice board ended on ``/Shibboleth.sso/Logout``).
- Restoring saved cookies with a ``domain`` left the fresh pin of the favicon
  load next to the saved one (two ``BIGipServerweb_pool`` cookies were sent),
  so the saved session was sent to whichever server the fresh pin named.

The fake browser below keeps Chrome's cookie rules that matter here (a cookie
set with a domain is a separate cookie from a host-only one of the same name;
the first pin sent wins).  No university page is opened; pages are synthetic.
"""

from __future__ import annotations

import dataclasses
import functools
from datetime import date, timedelta

import pytest

from uribo_mcp import live
from uribo_mcp.auth import CookieVault
from uribo_mcp.config import load_settings
from uribo_mcp.sync import synchronize

HOST = "kym22-web.ofc.kobe-u.ac.jp"
BASE = f"https://{HOST}"
DO = f"{BASE}/campusweb/campussquare.do"
TOP = f"{BASE}/campusweb/"
FAVICON = f"{BASE}/favicon.ico"
KNOSSOS = "https://knossos.center.kobe-u.ac.jp/auth/realms/loginid/protocol/saml"
LOGOUT = f"{BASE}/Shibboleth.sso/Logout"
PIN = "BIGipServerweb_pool"
SERVERS = ("A", "B")

AUTH_ERROR = """<html><head><title>認証エラー</title>
<script>function logout(){ location.href = "/Shibboleth.sso/Logout"; }</script></head>
<body onload="logout();"><center>ログアウトします。</center></body></html>"""
HEADER = (
    '<div id="system-menu-logout"><a id="portallogout" '
    'href="portal.do?page=logout&ssoLoginRedirect=true&ssoLogoutPage=/Shibboleth.sso/Logout">'
    "ログアウト</a></div>"
)
TOP_PAGE = f"<html><head><title>ポータル</title></head><body>{HEADER}<p>トップ</p></body></html>"
PORTFOLIO_PAGE = (
    f'<html><body>{HEADER}<select name="gakkiKbnCd"><option selected>第4クォーター</option></select>'
    '<table class="list_tbl"><thead><tr><th>科目</th><th>曜日・時限</th></tr></thead></table></body></html>'
)


def keiji_top(key: str) -> str:
    rows = "".join(
        f'<tr><td>&nbsp;&nbsp;<a href="campussquare.do?_flowExecutionKey={key}'
        f'&_eventId=dispKeijiListGenre&keijitype=4&genrecd={genre}">ジャンル{genre}</a></td>'
        '<td align="center"><font>1件</font></td></tr>'
        for genre in (3, 4)
    )
    return f"""<html><head><title>掲示板</title></head><body>{HEADER}
<table border="1" class="normal sp-table-none">
<tr><th class="keiji-input">ジャンル</th><th class="keiji-input">件数</th></tr>
{rows}
</table>
<table border="1" class="normal sp-table-break4"><thead><tr>
<th>掲載日時</th><th>表題</th><th>返信<br>未読</th><th>ジャンル</th><th>所属</th><th>氏名</th><th>掲示期間</th>
</tr></thead><tbody></tbody></table>
</body></html>"""


def genre_page(genre: str) -> str:
    return f"""<html><head><title>掲示板</title></head><body>{HEADER}
<table border="1" class="normal sp-table-break4"><thead><tr>
<th>ジャンル</th><th>表題</th><th>返信<br>未読</th><th>掲示期間</th><th>掲載日時</th>
</tr></thead><tbody><tr><td>ジャンル4/{genre}</td>
<td><a href="campussquare.do?_flowExecutionKey=_cG_kG&_eventId=confirm&keijitype=4&genrecd={genre}&seqNo=7{genre}">掲示</a></td>
<td>-</td><td>2026/12/01から<br>2027/03/31まで</td><td>2026/12/01 10:00:00</td></tr></tbody></table></body></html>"""


def kyuko_page(monday: date, key: str) -> str:
    following = (monday + timedelta(days=7)).strftime("%Y%m%d")
    heads = "".join(
        f'<th class="kyuko-date-jigen"{" colspan=2" if offset == 0 else ""}>'
        f"{(monday + timedelta(days=offset)).month}月{(monday + timedelta(days=offset)).day}日</th>"
        for offset in range(7)
    )
    link = (
        f'<a href="campussquare.do?_flowExecutionKey={key}&_eventId_linkSearch=_eventId_linkSearch'
        f'&shozokuCode=15&gakunen=&kyokanCode=&day={following}&dispData=all&dispType=koma">週&gt;&gt;</a>'
    )
    return (
        f'<html><body>{HEADER}{link}<table class="kyuko-kyukohoko"><tr><th></th>{heads}<th></th></tr>'
        f'<tr><th class="kyuko-date-jigen">1限</th>{"<td></td>" * 8}<th>1限</th></tr>'
        "</table></body></html>"
    )


class Balancer:
    """The servers, their sessions and keys, and the knossos (IdP) session."""

    def __init__(self, *, saved_session_on: str | None = None) -> None:
        self.sessions = {server: False for server in SERVERS}
        if saved_session_on:
            self.sessions[saved_session_on] = True
        self.keys: dict[str, set[str]] = {server: set() for server in SERVERS}
        self.idp_signed_in = False
        self.logged_out = False
        self.unpinned = 0
        self.served: list[tuple[str, str]] = []  # (server, what)
        self.serial = 0
        self.login_at = -1

    def unpinned_server(self) -> str:
        server = SERVERS[self.unpinned % len(SERVERS)]
        self.unpinned += 1
        return server

    def new_key(self, server: str) -> str:
        self.serial += 1
        key = f"_c{server}{self.serial:04d}_k{self.serial:04d}"
        self.keys[server].add(key)
        return key


class BalancedBrowser:
    """Selenium-shaped fake with a Chrome-like cookie jar."""

    def __init__(self, site: Balancer, events: list[str]) -> None:
        self.site = site
        self.events = events
        self.current_url = "data:,"
        self.page_source = ""
        self.opened: list[str] = []
        self.jar: list[dict] = []  # in creation order
        self.late_pins: list[str] = []  # answers of the landing page's parts, not yet arrived

    # ----------------------------------------------------------- cookies
    def _set(self, cookie: dict) -> None:
        key = (cookie["name"], cookie["domain"], cookie.get("path", "/"))
        self.jar = [c for c in self.jar if (c["name"], c["domain"], c.get("path", "/")) != key]
        self.jar.append(cookie)

    def add_cookie(self, cookie: dict) -> None:
        domain = cookie.get("domain")
        # Chrome: a cookie added with a domain is a domain cookie (".host").
        stored = {**cookie, "domain": "." + domain.lstrip(".") if domain else HOST}
        self._set(stored)

    def get_cookies(self) -> list[dict]:
        return [dict(c) for c in self.jar]

    def execute_cdp_cmd(self, command: str, params: dict) -> None:
        assert command == "Network.clearBrowserCookies"
        self.events.append("clear cookies")
        self.jar.clear()

    def delete_all_cookies(self) -> None:
        self.jar.clear()

    def _pin(self) -> str | None:
        pins = [c["value"] for c in self.jar if c["name"] == PIN]
        return pins[0] if pins else None  # the first one sent wins

    def _route(self) -> str:
        if self.late_pins:  # a part of the login landing page answered meanwhile
            self._set({"name": PIN, "value": self.late_pins.pop(0), "domain": HOST, "path": "/"})
        return self._pin() or self.site.unpinned_server()

    # ----------------------------------------------------------- navigation
    def set_page_load_timeout(self, seconds) -> None:
        pass

    def execute_script(self, script: str) -> None:
        pass

    def quit(self) -> None:
        pass

    def get(self, url: str) -> None:
        self.opened.append(url)
        self.events.append(f"get {url}")
        server = self._route()
        self.site.served.append((server, url))
        if url == FAVICON and self._pin() is None:
            # A static file answered without a pin sets one (seen on the favicon
            # load); the redirects and pages of the login did not (KL r2).
            self._set({"name": PIN, "value": server, "domain": HOST, "path": "/"})
        self.current_url, self.page_source = self._answer(server, url)

    def _answer(self, server: str, url: str) -> tuple[str, str]:
        site = self.site
        if url == FAVICON:
            return url, ""
        if site.logged_out:
            return LOGOUT, "<html><body>Local Logout</body></html>"
        if url == TOP:
            if not site.sessions[server] and site.idp_signed_in:
                site.sessions[server] = True  # silent SAML round on this server (KL r2)
            if not site.sessions[server]:
                return KNOSSOS, "<html>knossos</html>"
            return f"{DO}?_flowExecutionKey={site.new_key(server)}", TOP_PAGE
        if not site.sessions[server]:
            return url, AUTH_ERROR
        if "_flowExecutionKey=" in url:
            key = url.split("_flowExecutionKey=")[1].split("&")[0]
            if key not in site.keys[server]:
                site.logged_out = True  # the error page's onload logout()
                return LOGOUT, "<html><body>Local Logout</body></html>"
            if "_eventId_linkSearch" in url:
                return url, kyuko_page(date(2026, 12, 21), site.new_key(server))
            return url, genre_page(url.split("genrecd=")[1])
        if url.endswith("KHW0001100-flow"):
            return url, kyuko_page(date(2026, 12, 14), site.new_key(server))
        if url.endswith("JPW0001000-flow"):
            return url, PORTFOLIO_PAGE
        if url.endswith("KJW0001100-flow"):
            return url, keiji_top(site.new_key(server))
        raise AssertionError(f"unexpected URL {url}")

    # ----------------------------------------------------------- the login
    def log_in(self, start_url: str) -> None:
        """What ``_login_once`` does in Chrome: start page, KNOSSOS form, SAML back."""
        self.get(start_url)
        if self.current_url != KNOSSOS:  # already signed in: the real one returns too
            return
        had_pin = self._pin() is not None
        server = self._route()  # the SAML POST carries a fresh pin (SameSite Lax+POST)
        self.site.served.append((server, "SAML"))
        self.site.login_at = len(self.site.served) - 1
        self.site.sessions[server] = True
        self.site.idp_signed_in = True
        self.current_url, self.page_source = TOP, TOP_PAGE
        if not had_pin:
            # The landing page's parts were sent without a pin; their answers
            # name different servers and arrive over the next page loads.
            other = next(s for s in SERVERS if s != server)
            self.late_pins = [other, server, other]


@pytest.fixture
def harness(tmp_path, monkeypatch):
    settings = load_settings(root=tmp_path)
    settings = dataclasses.replace(
        settings, sync=dataclasses.replace(settings.sync, request_interval_seconds=0)
    )
    events: list[str] = []
    logins: list[str] = []

    def make(site: Balancer, *, saved: list[dict] | None):
        if saved is not None:
            CookieVault(settings.paths.credentials_dir).save("uribo", saved)
        browser = BalancedBrowser(site, events)

        def fake_login(driver, start_url, expected_host):
            assert expected_host == HOST
            logins.append(start_url)
            events.append("login")
            driver.log_in(start_url)

        monkeypatch.setattr(live, "_login_once", fake_login)
        monkeypatch.setattr(
            live,
            "fetch_uribo_pages",
            functools.partial(
                live.fetch_uribo_pages, driver_factory=lambda: browser, sleep=lambda s: None
            ),
        )
        return browser

    return settings, make, events, logins


def _saved_dead_session() -> list[dict]:
    """The three cookies K12 (b) left: a session that was logged out (host-only)."""
    return [
        {"name": "_shibsession_0123456789abcdef0123456789abcdef", "value": "old", "domain": HOST, "path": "/"},
        {"name": "JSESSIONID", "value": "old", "domain": HOST, "path": "/campusweb"},
        {"name": PIN, "value": "B", "domain": HOST, "path": "/"},
    ]


# ------------------------------------------------------- K12 (b) on the fake
def test_login_after_rejected_cookies_reads_every_screen(harness) -> None:
    """Top rejected -> one login -> all screens, uribo status ok (K12 (b) order)."""
    settings, make, events, logins = harness
    site = Balancer()
    browser = make(site, saved=_saved_dead_session())
    results = synchronize(settings, scope="uribo")
    assert len(logins) == 1
    assert results["uribo"]["status"] == "ok", results["uribo"]
    assert results["uribo"]["class_sessions"]["weeks"] and len(results["uribo"]["class_sessions"]["weeks"]) == 2
    assert results["uribo"]["registered_courses"]["seen"] == 0
    assert results["uribo"]["complete"] is True
    assert not site.logged_out
    # The login and every page after it were answered by one server.
    assert len({server for server, _ in site.served[site.login_at :]}) == 1
    # Still at most one login, and the screens stay within the per-sync limit
    # (the login adds its own navigations, as before).
    screens = [url for url in browser.opened if url not in (FAVICON, TOP)]
    assert len(screens) <= live.MAX_URIBO_REQUESTS


def test_login_without_saved_cookies_reads_every_screen(harness) -> None:
    settings, make, _, logins = harness
    site = Balancer()
    make(site, saved=None)
    results = synchronize(settings, scope="uribo")
    assert len(logins) == 1
    assert results["uribo"]["status"] == "ok", results["uribo"]
    assert not site.logged_out


def test_pin_is_taken_after_clearing_and_before_the_login(harness) -> None:
    settings, make, events, _ = harness
    make(Balancer(), saved=_saved_dead_session())
    live.fetch_uribo_pages(settings)
    clear = events.index("clear cookies")
    login = events.index("login")
    assert f"get {FAVICON}" in events[clear:login]


# ------------------------------------------------ restoring the saved cookies
def test_restored_cookies_reach_the_server_of_the_saved_session(harness) -> None:
    """The fresh pin of the favicon load must not outvote the saved one."""
    settings, make, _, logins = harness
    site = Balancer(saved_session_on="B")  # the favicon load is pinned to A
    browser = make(
        site,
        saved=[
            {"name": "JSESSIONID", "value": "s", "domain": HOST, "path": "/campusweb"},
            {"name": PIN, "value": "B", "domain": HOST, "path": "/"},
        ],
    )
    results = synchronize(settings, scope="uribo")
    assert logins == []
    assert results["uribo"]["status"] == "ok", results["uribo"]
    assert [c["name"] for c in browser.jar].count(PIN) == 1


def test_saved_domain_and_host_only_pairs_are_restored_once(harness) -> None:
    """A vault written by the old restore (a domain and a host-only copy) loads as one cookie each."""
    settings, make, _, logins = harness
    site = Balancer(saved_session_on="B")
    browser = make(
        site,
        saved=[
            {"name": PIN, "value": "A", "domain": "." + HOST, "path": "/"},  # stale copy
            {"name": "JSESSIONID", "value": "stale", "domain": "." + HOST, "path": "/campusweb"},
            {"name": PIN, "value": "B", "domain": HOST, "path": "/"},  # set by the server last
            {"name": "JSESSIONID", "value": "s", "domain": HOST, "path": "/campusweb"},
        ],
    )
    synchronize(settings, scope="uribo")
    assert logins == []
    names = [(c["name"], c["path"]) for c in browser.jar]
    assert len(names) == len(set(names))
    saved = CookieVault(settings.paths.credentials_dir).load("uribo")
    assert saved is not None
    pairs = [(c["name"], c.get("path")) for c in saved]
    assert len(pairs) == len(set(pairs))
    assert all(c["domain"] == HOST for c in saved)
