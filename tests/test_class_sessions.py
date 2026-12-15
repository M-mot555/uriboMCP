"""Uribo-net class cancellations and the portfolio, end to end through a fake browser.

No university page is opened.  The pages are synthetic and keep the structure
of the real screens: the class-cancellation timetable ``table.kyuko-kyukohoko``
with date headers in its first and last rows, Monday spanning two columns,
cell text in nested tables and the legend outside the table; the portfolio's
``select[name=gakkiKbnCd]`` and ``table.list_tbl``.
"""

from __future__ import annotations

import functools
from datetime import datetime

import pytest

from uribo_mcp import live
from uribo_mcp import sync as sync_module
from uribo_mcp.auth import CookieVault
from uribo_mcp.config import load_settings
from uribo_mcp.db import database
from uribo_mcp.legacy.uribo import UriboPageError
from uribo_mcp.repository import Repository
from uribo_mcp.server import JST, tool_get_today, tool_get_week

HOST = "kym22-web.ofc.kobe-u.ac.jp"
BASE = f"https://{HOST}"
DO = f"{BASE}/campusweb/campussquare.do"
TOP = f"{BASE}/campusweb/"
KEIJI = f"{DO}?_flowId=KJW0001100-flow"
KYUKO = f"{DO}?_flowId=KHW0001100-flow"
PORTFOLIO = f"{DO}?_flowId=JPW0001000-flow"
KEY = "_cTEST-0000_kTEST-0001"
HEADER = (
    '<div id="system-menu-logout"><a id="portallogout" '
    'href="portal.do?page=logout&ssoLoginRedirect=true&ssoLogoutPage=/Shibboleth.sso/Logout">'
    "ログアウト</a></div>"
)
DAYS = ["月", "火", "水", "木", "金", "土", "日"]
WEEK1 = "20261214"
WEEK2 = "20261221"


# ------------------------------------------------------------- page builders
def _link(day: str, label: str) -> str:
    return (
        f'<a href="/campusweb/campussquare.do?_flowExecutionKey={KEY}&amp;_eventId_linkSearch='
        f"_eventId_linkSearch&amp;shozokuCode=15&amp;gakunen=&amp;kyokanCode=&amp;day={day}"
        f'&amp;dispData=all&amp;dispType=koma">{label}</a>'
    )


def _header_row(monday: datetime) -> str:
    from datetime import timedelta

    corner = (
        '<th width="40" class="kyuko-date-jigen"><table width="40" border="0">'
        '<tr><th width="40"><br></th></tr></table></th>'
    )
    heads = []
    for offset in range(7):
        day = monday + timedelta(days=offset)
        span = ' colspan="2"' if offset == 0 else ""
        heads.append(
            f'<th height="20" align="left" class="kyuko-date-jigen"{span}>'
            f"\n　{day.month}月{day.day}日\n({DAYS[offset]})\n</th>"
        )
    return f"<tr>{corner}{''.join(heads)}{corner}</tr>"


def _cell(cell) -> str:
    if cell is None:
        return '<td valign="top"><table border="0"><tr><td width="100"><br></td></tr></table></td>'
    status, code, room, name = cell
    text = "<br>".join([code, room, "教員A", "", name])
    return (
        f'<td valign="top" class="kyuko-{status}"><table border="0">'
        f'<tr><td width="100" valign="top">{text} </td></tr></table></td>'
    )


LEGEND = "".join(
    f'<td><table border="1"><tr><td class="kyuko-{status}"><span class="kyuko-color">{label}</span>'
    "</td></tr></table></td>"
    for status, label in [
        ("kaiko", "開講"),
        ("kyoshitsu", "教室変更"),
        ("kyuko", "休講"),
        ("hoko", "補講"),
        ("jishu", "実習"),
    ]
)


def kyuko_page(monday: str, cells: dict, *, next_link: bool = True, bad_headers: bool = False) -> str:
    """``cells`` maps (period, column 0-7) to (status, code, room, name); 0-1 is Monday."""
    from datetime import timedelta

    start = datetime.strptime(monday, "%Y%m%d")
    following = (start + timedelta(days=7)).strftime("%Y%m%d")
    rows = [_header_row(start)]
    for period in range(1, 8):
        tds = "".join(_cell(cells.get((period, column))) for column in range(8))
        rows.append(
            f'<tr><th class="kyuko-date-jigen"><table border="0"><tr><th class="kyuko-date-jigen">'
            f'{period}限</th></tr></table></th>{tds}<th class="kyuko-date-jigen">{period}限</th></tr>'
        )
    rows.append(_header_row(start))
    table = "".join(rows)
    if bad_headers:
        table = table.replace("日\n(", "\n(")
    week_link = _link(following, "週&gt;&gt;") if next_link else ""
    return f"""<html><head><title>休講補講</title></head><body>{HEADER}
<form name="searchForm"><table><tr>{LEGEND}</tr></table></form>
<form name="DataForm"><table><tr><td>{_link("20261207", "&lt;&lt;週")}</td>
<td align="right">{week_link}</td></tr></table>
<div><table border="1" class="kyuko-kyukohoko">{table}</table></div></form>
</body></html>"""


def portfolio_page(codes: list[str]) -> str:
    rows = "".join(
        f'<tr><td></td><td><a href="/campusweb/campussquare.do?_flowExecutionKey={KEY}'
        f"&amp;_eventId=detailRishu&amp;nendo=2026&amp;jikanwariShozokuCd=15&amp;jikanwariCd={code}"
        f'">科目{code}</a></td><td class="menu"></td><td>月1</td></tr>'
        for code in codes
    )
    return f"""<html><body>{HEADER}<form name="SearchForm">
<select id="gakkiKbnCd" name="gakkiKbnCd"><option value="6" selected="selected">第4クォーター</option></select>
</form><table class="list_tbl"><thead><tr><th></th><th>科目</th><th></th><th>曜日・時限</th></tr></thead>
<tbody>{rows}</tbody></table></body></html>"""


def keiji_top(counts: dict[str, int]) -> str:
    rows = "".join(
        f'<tr><td><a href="campussquare.do?_flowExecutionKey={KEY}&_eventId=dispKeijiListGenre'
        f'&keijitype={key.split("/")[0]}&genrecd={key.split("/")[1]}">ジャンル{key}</a></td>'
        f"<td>{count}件</td></tr>"
        for key, count in counts.items()
    )
    return f"""<html><body>{HEADER}<table><tr><th>ジャンル</th><th>件数</th></tr>{rows}</table>
<table><thead><tr><th>掲載日時</th><th>表題</th><th>ジャンル</th></tr></thead><tbody></tbody></table>
</body></html>"""


def genre_page(key: str, seqs: list[int]) -> str:
    keijitype, genrecd = key.split("/")
    rows = "".join(
        f'<tr><td>ジャンル{key}</td><td><a href="campussquare.do?_flowExecutionKey=_cG_kG&_eventId=confirm'
        f'&keijitype={keijitype}&genrecd={genrecd}&seqNo={seq}">掲示{seq}</a></td>'
        f"<td>2026/12/01 10:00:00</td></tr>"
        for seq in seqs
    )
    return f"""<html><body>{HEADER}<table><thead><tr><th>ジャンル</th><th>表題</th><th>掲載日時</th>
</tr></thead><tbody>{rows}</tbody></table></body></html>"""


# Wednesday 12/16 2限 is column 3 (Monday takes columns 0 and 1).
OPEN = {
    (1, 0): ("kaiko", "3X101", "教室B", "科目A"),
    (2, 3): ("kaiko", "3X999", "教室A", "科目X"),
}
CANCELLED = {**OPEN, (2, 3): ("kyuko", "3X999", "教室A", "科目X")}


class FakeSite:
    def __init__(self) -> None:
        self.weeks = {WEEK1: kyuko_page(WEEK1, CANCELLED), WEEK2: kyuko_page(WEEK2, OPEN)}
        self.portfolio = portfolio_page(["3X999", "3X101"])
        self.counts = {"4/3": 1}
        self.genres = {"4/3": genre_page("4/3", [501])}

    def answer(self, url: str) -> str:
        if url.endswith("/favicon.ico") or url == TOP:
            return f"<html><body>{HEADER}</body></html>"
        if url == KYUKO:
            return self.weeks[WEEK1]
        if "_eventId_linkSearch" in url:
            return self.weeks[url.split("day=")[1][:8]]
        if url == PORTFOLIO:
            return self.portfolio
        if url == KEIJI:
            return keiji_top(self.counts)
        if "dispKeijiListGenre" in url:
            key = url.split("keijitype=")[1].split("&")[0] + "/" + url.split("genrecd=")[1]
            return self.genres[key]
        raise AssertionError(f"unexpected URL {url}")


class FakeBrowser:
    def __init__(self, site: FakeSite) -> None:
        self.site = site
        self.current_url = "data:,"
        self.page_source = ""
        self.opened: list[str] = []

    def set_page_load_timeout(self, seconds) -> None:
        pass

    def get(self, url: str) -> None:
        self.opened.append(url)
        self.current_url = url
        self.page_source = self.site.answer(url)

    def execute_script(self, script: str) -> None:
        pass

    def add_cookie(self, cookie: dict) -> None:
        pass

    def get_cookies(self) -> list[dict]:
        return [{"name": "JSESSIONID", "value": "v", "domain": HOST}]

    def quit(self) -> None:
        pass


@pytest.fixture
def harness(tmp_path, monkeypatch):
    settings = load_settings(root=tmp_path)
    CookieVault(settings.paths.credentials_dir).save(
        "uribo", [{"name": "JSESSIONID", "value": "v", "domain": HOST}]
    )
    site = FakeSite()
    browsers: list[FakeBrowser] = []

    def factory():
        browsers.append(FakeBrowser(site))
        return browsers[-1]

    def no_login(*args, **kwargs):
        raise AssertionError("no login expected")

    monkeypatch.setattr(live, "_login_once", no_login)
    monkeypatch.setattr(
        live,
        "fetch_uribo_pages",
        functools.partial(live.fetch_uribo_pages, driver_factory=factory, sleep=lambda _: None),
    )
    clock = iter(f"2026-12-15T07:0{n}:00" for n in range(10))
    monkeypatch.setattr(sync_module, "_now_jst_text", lambda: next(clock))
    return settings, site, browsers


def _sessions(settings) -> dict[tuple, tuple]:
    with database(settings.paths.db_path) as conn:
        return {
            (r["date"], r["period"], r["course_code"]): (r["status"], r["room"])
            for r in conn.execute("SELECT * FROM class_sessions")
        }


def _kyuko_items(settings) -> dict[str, dict]:
    with database(settings.paths.db_path) as conn:
        return {
            r["source_id"]: dict(r)
            for r in conn.execute("SELECT * FROM items WHERE source_id LIKE 'kyuko/%'")
        }


def _revisions(settings) -> int:
    with database(settings.paths.db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM item_revisions").fetchone()[0]


def _timetable(settings, rows: list[tuple]) -> None:
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO timetable(day_of_week, period, course_name, room, idnumber) VALUES (?,?,?,?,?)",
            rows,
        )
        conn.commit()


# ---------------------------------------------------------------- the tests
def test_only_the_fetched_weeks_are_replaced(harness) -> None:
    settings, _, _ = harness
    with database(settings.paths.db_path) as conn:
        conn.executemany(
            "INSERT INTO class_sessions(date, period, course_code, status) VALUES (?,?,?,?)",
            [
                ("2026-12-07", 1, "3X101", "kaiko"),  # the week before: not fetched
                ("2026-12-15", 3, "3X777", "kaiko"),  # stale row inside week 1
                ("2026-12-28", 1, "3X101", "kaiko"),  # two weeks ahead: not fetched
            ],
        )
        conn.commit()
    result = sync_module._sync_uribo(settings)
    assert result["class_sessions"]["weeks"] == ["2026-12-14", "2026-12-21"]
    assert _sessions(settings) == {
        ("2026-12-07", 1, "3X101"): ("kaiko", None),
        ("2026-12-28", 1, "3X101"): ("kaiko", None),
        ("2026-12-14", 1, "3X101"): ("kaiko", "教室B"),
        ("2026-12-16", 2, "3X999"): ("kyuko", "教室A"),
        ("2026-12-21", 1, "3X101"): ("kaiko", "教室B"),
        ("2026-12-23", 2, "3X999"): ("kaiko", "教室A"),
    }
    items = _kyuko_items(settings)
    assert list(items) == ["kyuko/20261216/2/3X999"]
    assert items["kyuko/20261216/2/3X999"]["category"] == "class_change"
    assert items["kyuko/20261216/2/3X999"]["title"] == "【休講】科目X 12/16 2限"
    with database(settings.paths.db_path) as conn:
        registered = conn.execute(
            "SELECT academic_year, shozoku_code, course_code FROM registered_courses ORDER BY course_code"
        ).fetchall()
    assert [tuple(r) for r in registered] == [(2026, "15", "3X101"), (2026, "15", "3X999")]


def test_withdrawn_cancellation_becomes_unavailable(harness) -> None:
    settings, site, _ = harness
    with database(settings.paths.db_path) as conn:  # a change outside the fetched weeks
        Repository(conn).upsert_item(
            {"source": "uribo", "source_id": "kyuko/20261207/1/3X101", "category": "class_change", "title": "x"}
        )
    sync_module._sync_uribo(settings)
    assert _kyuko_items(settings)["kyuko/20261216/2/3X999"]["available"] == 1
    site.weeks[WEEK1] = kyuko_page(WEEK1, OPEN)  # the cancellation was withdrawn
    result = sync_module._sync_uribo(settings)
    items = _kyuko_items(settings)
    assert items["kyuko/20261216/2/3X999"]["available"] == 0
    assert items["kyuko/20261207/1/3X101"]["available"] == 1
    assert result["class_sessions"]["unavailable"] == 1
    assert _sessions(settings)[("2026-12-16", 2, "3X999")] == ("kaiko", "教室A")


@pytest.mark.parametrize("broken", ["no_next_link", "bad_headers"])
def test_failed_page_leaves_table_and_items_unchanged(harness, broken) -> None:
    settings, site, _ = harness
    sync_module._sync_uribo(settings)
    before_sessions, before_items = _sessions(settings), _kyuko_items(settings)
    revisions = _revisions(settings)
    # The next sync sees the cancellation withdrawn, but on a page that
    # cannot be read: nothing may change.
    if broken == "no_next_link":
        site.weeks[WEEK1] = kyuko_page(WEEK1, OPEN, next_link=False)
    else:
        site.weeks = {week: kyuko_page(week, OPEN, bad_headers=True) for week in site.weeks}
    with pytest.raises(UriboPageError, match="kyuko"):
        sync_module._sync_uribo(settings)
    assert _sessions(settings) == before_sessions
    assert _kyuko_items(settings) == before_items
    assert _revisions(settings) == revisions


def test_failed_second_week_keeps_its_rows_and_replaces_the_first(harness) -> None:
    settings, site, _ = harness
    sync_module._sync_uribo(settings)
    site.weeks[WEEK1] = kyuko_page(WEEK1, OPEN)
    site.weeks[WEEK2] = kyuko_page(WEEK2, {}, bad_headers=True)
    with pytest.raises(UriboPageError):
        sync_module._sync_uribo(settings)
    sessions = _sessions(settings)
    assert sessions[("2026-12-16", 2, "3X999")] == ("kaiko", "教室A")  # week 1 replaced
    assert sessions[("2026-12-23", 2, "3X999")] == ("kaiko", "教室A")  # week 2 kept


def test_sync_status_is_error_but_other_parts_are_written(harness) -> None:
    settings, site, _ = harness
    site.weeks[WEEK1] = kyuko_page(WEEK1, CANCELLED, next_link=False)
    results = sync_module.synchronize(settings, scope="uribo")
    assert results["uribo"]["status"] == "error"
    with database(settings.paths.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM registered_courses").fetchone()[0] == 2
        assert conn.execute(
            "SELECT available FROM items WHERE source_id='keiji/4/3/501'"
        ).fetchone()[0] == 1
    assert _sessions(settings) == {}  # this week's page had no 週>>, nothing replaced


def test_get_week_and_get_today_show_states_rooms_and_changes(harness) -> None:
    settings, site, _ = harness
    # A make-up class on Saturday 12/19 5限 in a slot the timetable leaves empty.
    site.weeks[WEEK1] = kyuko_page(
        WEEK1, {**CANCELLED, (5, 6): ("hoko", "3X555", "教室C", "科目Y")}
    )
    sync_module._sync_uribo(settings)
    _timetable(
        settings,
        [
            (1, 1, "科目A", None, "20263X1012001"),
            (3, 2, "科目X", "", "20263X9992001"),
            (5, 3, "科目Z", "教室Z", "20263X3332001"),
        ],
    )
    now = datetime(2026, 12, 16, 9, 0, tzinfo=JST)
    week = tool_get_week(settings, now=now)
    cells = {
        (day["dow_num"], row["period"]): row["cells"][index]
        for row in week["grid"]
        for index, day in enumerate(week["days"])
    }
    assert cells[(1, 1)]["room"] == "教室B" and cells[(1, 1)]["state"] == ""
    assert cells[(3, 2)]["room"] == "教室A" and cells[(3, 2)]["state"] == "kyuko"
    assert cells[(5, 3)]["room"] == "教室Z" and cells[(5, 3)]["state"] == ""
    assert cells[(6, 5)]["has_class"] is False and cells[(6, 5)]["state"] == ""
    assert [(c["date"], c["period"], c["course_code"], c["status"]) for c in week["class_changes"]] == [
        ("2026-12-16", 2, "3X999", "kyuko"),
        ("2026-12-19", 5, "3X555", "hoko"),
    ]
    assert week["class_changes"][1]["status_label"] == "補講"
    assert week["class_changes"][1]["room"] == "教室C"

    today = tool_get_today(settings, now=now)
    assert [(t["period"], t["room"], t["status"]) for t in today["timetable"]] == [(2, "教室A", "kyuko")]
    assert [(c["date"], c["course_code"], c["status"]) for c in today["class_changes"]] == [
        ("2026-12-16", "3X999", "kyuko")
    ]
    saturday = tool_get_today(settings, now=datetime(2026, 12, 19, 9, 0, tzinfo=JST))
    assert [c["course_code"] for c in saturday["class_changes"]] == ["3X555"]


def test_class_change_is_relevant_and_keeps_its_first_published_at(harness) -> None:
    settings, _, _ = harness
    _timetable(settings, [(3, 2, "科目X", None, "20263X9992001")])
    first = sync_module.synchronize(settings, scope="uribo")
    assert first["uribo"]["status"] == "ok"
    second = sync_module.synchronize(settings, scope="uribo")
    assert second["uribo"]["status"] == "ok"
    item = _kyuko_items(settings)["kyuko/20261216/2/3X999"]
    assert item["importance"] == "relevant"
    assert item["published_at"] == "2026-12-15T07:00:00"


def test_complete_notice_sync_leaves_class_changes_alone(harness) -> None:
    settings, _, _ = harness
    first = sync_module._sync_uribo(settings)
    assert first["complete"] is True
    before = _kyuko_items(settings)
    revisions = _revisions(settings)
    second = sync_module._sync_uribo(settings)
    assert second["complete"] is True
    after = _kyuko_items(settings)
    assert {k: v["available"] for k, v in after.items()} == {k: v["available"] for k, v in before.items()}
    assert after == before
    assert _revisions(settings) == revisions


@pytest.mark.parametrize("genres", [6, 8])
def test_requests_per_sync_stay_within_the_limit(harness, genres) -> None:
    settings, site, browsers = harness
    site.counts = {f"4/{n}": 1 for n in range(1, genres + 1)}
    site.genres = {key: genre_page(key, [n]) for n, key in enumerate(site.counts)}
    result = sync_module._sync_uribo(settings)  # 8 genres: capped at 6, complete is false
    assert result["complete"] is (genres <= live.MAX_KEIJI_GENRE_PAGES)
    opened = browsers[-1].opened
    assert live.MAX_URIBO_REQUESTS == 3 + 6 + 2 + 1 == 12
    assert len(opened) <= live.MAX_URIBO_REQUESTS
    assert len(opened) == 12  # favicon, top, 2 kyuko, portfolio, keiji, 6 genres
    assert sum(url.startswith(KYUKO) for url in opened) == 1
    assert sum("_eventId_linkSearch" in url for url in opened) == 1
    assert sum(url == PORTFOLIO for url in opened) == 1
    assert all("detailRishu" not in url and "_eventId=confirm" not in url for url in opened)


def test_cell_with_an_unknown_status_is_counted_and_stored_nowhere(harness) -> None:
    """``kyuko-somethingnew`` is neither a class_session nor an item; the page still syncs (RW3 S4)."""
    settings, site, _ = harness
    site.weeks[WEEK1] = kyuko_page(
        WEEK1, {**CANCELLED, (3, 2): ("somethingnew", "3X555", "教室C", "科目Y")}
    )
    result = sync_module._sync_uribo(settings)  # does not raise: the page is not a failure
    assert all(code != "3X555" for _, _, code in _sessions(settings))
    assert list(_kyuko_items(settings)) == ["kyuko/20261216/2/3X999"]  # the known cancellation stays
    assert _sessions(settings)[("2026-12-16", 2, "3X999")] == ("kyuko", "教室A")
    assert result["class_sessions"]["weeks"] == ["2026-12-14", "2026-12-21"]
    assert result["class_sessions"]["unknown_status"] == 1
