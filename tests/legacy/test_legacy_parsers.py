from __future__ import annotations

import base64
from datetime import datetime

from uribo_mcp.legacy import beef, classifier, csi, dedup, gcal, inference, mail, newsnet, uribo


def test_beef_task_parser_and_venture_filter() -> None:
    html = '''<div id="taskList"><div class="result_list_content"><div class="result_list_line">
    <div class="tasklist-course">情報学</div><div class="tasklist-contents">課題</div>
    <div class="tasklist-title"><a href="/lms/course/report?idnumber=C1&reportId=9">第1回</a></div>
    <div class="tasklist-deadline">期限：2026/06/20 23:59:00</div></div></div></div>'''
    item = beef.parse_tasks(html)[0]
    assert item["source_id"] == "assignment/C1/9"
    assert item["deadline"] == "2026-06-20T23:59:00"


def test_misc_html_parsers() -> None:
    assert csi.parse_announcements('<ul class="newsList"><li><time class="news-date">2026/6/1</time><p class="news-txt">連絡</p></li></ul>')[0]["published_at"] == "2026-06-01"
    board = '<table><tr><td>2026/6/1 10:00</td><td><a href="?keijitype=4&genrecd=2&seqNo=3">掲示</a></td></tr></table>'
    assert uribo.parse_keiji_list(board)[0]["source_id"] == "keiji/4/2/3"


# Uribo-net pages below keep the structure of the real screens (the sign-in
# error page, the notice-board start screen and a genre list) with every name,
# title, department and key replaced by synthetic values.
URIBO_URL = "https://kym22-web.ofc.kobe-u.ac.jp/campusweb/campussquare.do?_flowId=KJW0001100-flow"

URIBO_AUTH_ERROR = """<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN">
<html>
    <head>
        <meta http-equiv="Content-Type" content="text/html; charset=UTF-8">
        <title>認証エラー</title>
        <script language="JavaScript" type="text/javascript">
            function logout(){
            \tif(true){
            \t\tlocation.href = "/Shibboleth.sso/Logout";
            \t}else{
            \t\tlocation.href = "/campusweb/portal.do";
            \t}
              }
        </script>
    </head>
    <body onload="logout();">
    <br><br><br><br>
        <center>
    ログアウトします。
    <!--
        <form name="authorizationError" method="post" action="/campusweb/campussquare.do">
            <input type="hidden" name="_flowId" value="authorization-error-flow">
        </form>-->
        </center>
    </body>
</html>
"""

_URIBO_HEADER = """<div id="system-menu-user" class="col s6 system-menu-user">
  <img alt="MYアカウント" src="/campusweb/static/user.png"/><br>
  <span class="user-name">利用者</span>
</div>
<div id="system-menu-logout" class="col s6 system-menu-logout">
  <a id="portallogout" title="ログアウト" class="logout btn-medium"
     href="portal.do?page=logout&ssoLoginRedirect=true&ssoLogoutPage=/Shibboleth.sso/Logout"
     onClick="if(confirm('ログアウトしてもよろしいですか？')){ return true; } else { return false; }">
    <img alt="ログアウト" src="/campusweb/static/logout.png"><br>
    ログアウト
  </a>
</div>
<form name="TopForm" action="campussquare.do">
    <input type="hidden" name="_eventId">
    <input type="hidden" name="_flowExecutionKey">
</form>"""

_KEY = "_cSTART-0000_kSTART-0001"


def _genre_row(keijitype: str, genrecd: str, name: str, count: str) -> str:
    return f"""<tr onMouseOut="TRMouseOut(this)" onMouseOver="TRMouseOver(this)">
    <td>&nbsp;&nbsp;<a href="campussquare.do?_flowExecutionKey={_KEY}&_eventId=dispKeijiListGenre&keijitype={keijitype}&genrecd={genrecd}">{name}</a></td>
    <td align="center">
        <font color="#ff0000">
            {count}
        </font>
    </td>
</tr>"""


_COUNT_WITH_UNREAD_0 = "0件\n\n   (未読0件)"
_COUNT_WITH_UNREAD_1 = "1件\n\n   (未読1件)"

URIBO_KEIJI_TOP = f"""<html><head><title>掲示板</title></head><body>
{_URIBO_HEADER}
<article id="main-func-body" class="main-func-body">
<table width="100%" class=keiji-block><tr><td >　ジャンル一覧</td></tr></table>
<p>
<b>●詳細を参照するには「ジャンル」をクリックしてください。</b>
<table border="1" class="normal sp-table-none">
    <tr>
        <th width="350" class="keiji-input" height="25">ジャンル</th>
        <th width="100" class="keiji-input">件数</th>
    </tr>
    <tr onMouseOut="TRMouseOut(this)" onMouseOver="TRMouseOver(this)">
        <td><a href="campussquare.do?_flowExecutionKey={_KEY}&_eventId=displayJugyo">授業掲示板</a></td>
        <td align="center">-</td>
    </tr>
    {_genre_row("1", "1", "授業", "0件")}
    <tr onMouseOut="TRMouseOut(this)" onMouseOver="TRMouseOver(this)">
        <td><a href="campussquare.do?_flowExecutionKey={_KEY}&_eventId=displayOshirase">お知らせ掲示板</a></td>
        <td align="center">-</td>
    </tr>
    {_genre_row("3", "2", "学生呼び出し/お知らせ", _COUNT_WITH_UNREAD_0)}
    {_genre_row("4", "3", "行事案内", "2件")}
    {_genre_row("4", "4", "お知らせ", _COUNT_WITH_UNREAD_1)}
</table>
</p>
<form id="keijiReferForm" method="post" action="/campusweb/campussquare.do">
    <input type="hidden" name="_flowExecutionKey" value="{_KEY}">
    <input type="submit" name="_eventId_search" value="掲示情報検索">
</form>
<table width="100%" class=keiji-block><tr><td height=20 colspan=3><b>　未読一覧</b></td></tr></table>
<form id="keijiReferForm" method="post" action="/campusweb/campussquare.do">
    <input type="hidden" name="_flowExecutionKey" value="{_KEY}">
    <b>未読が1件あります。</b><input type="submit" name="_eventId_getMidoku" value="更新"/>
</form>
<table border="1" class="normal sp-table-break4" width="100%">
<thead>
<tr>
<th class="keiji-input" width="130">
掲載日時</th>
<th class="keiji-input" width="170">
表題</th>
<th class="keiji-input" width="30">
返信<br>未読</th>
<th class="keiji-input" width="100">
ジャンル</th>
<th class="keiji-input" width="100">
所属</th>
<th class="keiji-input" width="100">
氏名</th>
<th class="keiji-input" width="100">
掲示期間</th>
</tr>
</thead>
<tbody>
<tr>
<td>
2026/11/02 09:05:10</td>
<td>
    <a href="campussquare.do?_flowExecutionKey={_KEY}&_eventId=displayMidoku&keijitype=4&genrecd=4&seqNo=9001">お知らせA</a>
</td>
<td align="center">
    -
</td>
<td>
    お知らせ
</td>
<td>
    所属A
</td>
<td>
    担当係A
</td>
<td>
    2026/11/02から<br>
    2026/12/31まで
</td>
</tr>
</tbody>
</table>
</article>
</body></html>"""

_GENRE_KEY = "_cGENRE-0000_kGENRE-0001"


def _genre_list_row(genre: str, genrecd: str, seq: int, title: str, posted: str, period: tuple[str, str]) -> str:
    return f"""<tr onmouseout="TRMouseOut(this)" onmouseover="TRMouseOver(this)">
<td>
{genre}</td>
<td>
    <a href="campussquare.do?_flowExecutionKey={_GENRE_KEY}&_eventId=confirm&keijitype=4&genrecd={genrecd}&seqNo={seq}">{title}</a>
</td>
<td align="center">
    -
</td>
<td>
    {period[0]}から<br>
    {period[1]}まで
</td>
<td>
        {posted} 
</td>
</tr>"""


def uribo_genre_page(genre: str, genrecd: str, rows: list[str]) -> str:
    return f"""<html><head><title>掲示板</title></head><body>
{_URIBO_HEADER}
<article id="main-func-body" class="main-func-body">
<p><table width="100%" class=keiji-block><tr><td>
    お知らせ掲示板／掲示情報一覧
</td></tr></table></p>
<form name="sortForm" method="post" action="/campusweb/campussquare.do">
    表示順:
    <select name="sort">
        <option value="2" selected="selected">掲載期間</option>
        <option value="1" >掲載日時</option>
    </select>
    <input type="hidden" name="_eventId" value="sort">
    <input type="hidden" name="_flowExecutionKey" value="{_GENRE_KEY}">
</form>
<b>1件目</b> から <b>{len(rows)}件目</b>の検索結果を表示しています（全部で {len(rows)}件あります）<br/>
<table border="1" cellspacing="0" cellpadding="3" class="normal sp-table-break4" width="100%">
<thead>
<tr>
<th class="keiji-input" width="8%">
ジャンル</th>
<th class="keiji-input" width="28%">
表題</th>
<th class="keiji-input" width="5%">
返信<br>未読</th>
<th class="keiji-input" width="12%">
掲示期間</th>
<th class="keiji-input" width="8%">
掲載日時</th>
</tr>
</thead>
<tbody>
{"".join(rows)}
</tbody>
</table>
</article>
</body></html>"""


URIBO_GENRE_GYOJI = uribo_genre_page(
    "行事案内",
    "3",
    [
        _genre_list_row("行事案内", "3", 501, "行事A", "2026/04/16 15:53:16", ("2026/04/16", "2027/03/31")),
        _genre_list_row("行事案内", "3", 502, "行事B", "2026/05/18 10:27:54", ("2026/05/18", "2027/05/17")),
    ],
)


def test_uribo_auth_error_page_is_detected() -> None:
    assert uribo.is_auth_error(URIBO_AUTH_ERROR, URIBO_URL)
    assert uribo.is_auth_error(URIBO_AUTH_ERROR, None)
    # Only the onload logout left (title changed): still the error page.
    assert uribo.is_auth_error(URIBO_AUTH_ERROR.replace("認証エラー", "x"), None)


def test_uribo_auth_error_from_url_after_onload_logout() -> None:
    host = "https://kym22-web.ofc.kobe-u.ac.jp"
    assert uribo.is_auth_error("", f"{host}/Shibboleth.sso/Logout")
    assert uribo.is_auth_error(URIBO_KEIJI_TOP, f"{host}/Shibboleth.sso/Logout?return=x")
    assert uribo.is_auth_error(URIBO_KEIJI_TOP, "https://knossos.center.kobe-u.ac.jp/auth/realms/x")


def test_uribo_auth_error_not_raised_by_header_logout_link() -> None:
    assert "ssoLogoutPage=/Shibboleth.sso/Logout" in URIBO_KEIJI_TOP
    assert "ssoLogoutPage=/Shibboleth.sso/Logout" in URIBO_GENRE_GYOJI
    assert not uribo.is_auth_error(URIBO_KEIJI_TOP, URIBO_URL)
    assert not uribo.is_auth_error(URIBO_GENRE_GYOJI, URIBO_URL)
    assert not uribo.is_auth_error(URIBO_KEIJI_TOP, None)


def test_uribo_genre_list_counts_and_links() -> None:
    genres = uribo.parse_genre_list(URIBO_KEIJI_TOP)
    assert [(g.key, g.name, g.count) for g in genres] == [
        ("1/1", "授業", 0),
        ("3/2", "学生呼び出し/お知らせ", 0),
        ("4/3", "行事案内", 2),
        ("4/4", "お知らせ", 1),
    ]
    assert [g.key for g in uribo.genres_to_open(genres)] == ["4/3", "4/4"]
    assert genres[2].href == (
        f"campussquare.do?_flowExecutionKey={_KEY}&_eventId=dispKeijiListGenre&keijitype=4&genrecd=3"
    )


def test_uribo_genre_list_missing_table_is_a_page_error() -> None:
    for html in (URIBO_AUTH_ERROR, URIBO_GENRE_GYOJI, "<html><body></body></html>"):
        try:
            uribo.parse_genre_list(html)
        except uribo.UriboPageError:
            continue
        raise AssertionError("a page without the genre table must not read as 0 genres")


def test_uribo_keiji_published_column_by_header_name() -> None:
    genre = uribo.parse_genre_list(URIBO_KEIJI_TOP)[2]
    rows = uribo.parse_keiji_genre_page(URIBO_GENRE_GYOJI, genre)
    assert [row["source_id"] for row in rows] == ["keiji/4/3/501", "keiji/4/3/502"]
    assert rows[0]["published_at"] == "2026-04-16T15:53:00"
    assert rows[0]["metadata"] == {
        "genre": "行事案内",
        "posted_from": "2026-04-16",
        "posted_until": "2027-03-31",
    }
    assert rows[0]["url"] == "https://kym22-web.ofc.kobe-u.ac.jp/campusweb/"
    # The unread list on the start screen keeps 掲載日時 first.
    unread = uribo.parse_keiji_list(URIBO_KEIJI_TOP)
    assert [(row["source_id"], row["published_at"]) for row in unread] == [
        ("keiji/4/4/9001", "2026-11-02T09:05:00")
    ]
    assert unread[0]["metadata"]["posted_until"] == "2026-12-31"
    assert "unread" not in unread[0]["metadata"]


def test_mail_and_classifier_are_pure() -> None:
    payload = {"headers": [{"name": "From", "value": "事務 <a@office.kobe-u.ac.jp>"}, {"name": "To", "value": "x@stu.kobe-u.ac.jp"}, {"name": "Subject", "value": "FW: 休講"}], "mimeType": "text/plain", "body": {"data": base64.urlsafe_b64encode("本文".encode()).decode().rstrip("=")}}
    message = {"id": "m1", "internalDate": "1717200000000", "payload": payload}
    assert mail.is_target_mail(message)
    assert mail.parse_message(message)["title"] == "休講"
    assert classifier.classify("announcement", 0, None, "休講", None, [], ["休講"]) == "relevant"


def test_dedup_inference_and_gcal() -> None:
    now = datetime(2026, 6, 10)
    grouped = dedup.cluster_items([{"id": 1, "source": "a", "title": "休講", "date": now}, {"id": 2, "source": "b", "title": "休講", "date": now}], now=now)
    assert grouped == {1: 1, 2: 1}
    assert inference.diff_submitted(["a", "b"], ["a"]) == {"b"}
    desired = gcal.build_desired_events([{"source": "beef", "source_id": "1", "category": "assignment", "title": "課題", "url": None, "deadline": "2026-06-11T10:00:00", "published_at": None, "is_done": 0}], now)
    assert len(desired) == 1 and gcal.diff_events(desired, []) ["create"] == desired


def test_newsnet_requires_injected_feed_parser() -> None:
    class Entry(dict):
        __getattr__ = dict.__getitem__
    class Feed:
        entries = [Entry(title="ニュース", link="https://example.test/1", id="1")]
    assert newsnet.parse_feed(b"x", lambda _: Feed())[0]["source_id"] == "1"


# ----------------------------------------------- class cancellations (KHW)
# The class-cancellation screen below keeps the structure of the real page:
# the legend (five cells with the kyuko-* classes) in a form outside the
# timetable, the week links, then table.kyuko-kyukohoko whose first and last
# rows both hold th.kyuko-date-jigen date headers (14 in the page), Monday
# spanning two columns (colspan=2, so each period row has 8 td), and every
# cell's text inside a nested table.  Codes, rooms, names and keys are
# synthetic.
_KYUKO_KEY = "_cKYUKO-0000_kKYUKO-0001"
_KYUKO_DAYS = ["月", "火", "水", "木", "金", "土", "日"]

_KYUKO_LEGEND = """<form id="entrySearchForm" name="searchForm" method="post" action="/campusweb/campussquare.do">
  <input type="hidden" name="_flowExecutionKey" value="{key}">
      <table width="100%" border="0" cellspacing="0" cellpadding="0" class="sp-table-break">
        <tr>
          <table align="right" width="100%" border="0" cellspacing="0" cellpadding="0" class="sp-table-break">
            <tr>
              <td width="10"><br></td>
              <td><table border="1" cellspacing="0" cellpadding="2"><tr>
                  <td width="60" height="30" align="center" class="kyuko-kaiko"><span class="kyuko-color">開講<br>(初期状態)</span></td>
              </tr></table></td>
              <td width="10"><br></td>
              <td><table border="1" cellspacing="0" cellpadding="2"><tr>
                  <td width="60" height="30" align="center" class="kyuko-kyoshitsu"><span class="kyuko-color">教室変更</span></td>
              </tr></table></td>
              <td width="10"><br></td>
              <td><table border="1" cellspacing="0" cellpadding="2"><tr>
                  <td width="50" height="30" align="center" class="kyuko-kyuko"><span class="kyuko-color">休講</span></td>
              </tr></table></td>
              <td width="10"><br></td>
              <td><table border="1" cellspacing="0" cellpadding="2"><tr>
                  <td width="50" height="30" align="center" class="kyuko-hoko"><span class="kyuko-color">補講</span></td>
              </tr></table></td>
              <td width="10"><br></td>
              <td><table border="1" cellpadding="2" cellspacing="0"><tr>
                  <td width="50" height="30" align="center" class="kyuko-jishu"><span class="kyuko-color">実習</span></td>
              </tr></table></td>
            </tr>
          </table>
          </td>
        </tr>
      </table>
</form>"""


def _kyuko_link(day: str, label: str) -> str:
    return (
        f'<a href="/campusweb/campussquare.do?_flowExecutionKey={_KYUKO_KEY}&amp;'
        f"_eventId_linkSearch=_eventId_linkSearch&amp;shozokuCode=15&amp;gakunen=&amp;"
        f'kyokanCode=&amp;day={day}&amp;dispData=all&amp;dispType=koma">{label}</a>'
    )


def _kyuko_header_row(dates: list[tuple[int, int]]) -> str:
    corner = """<th width="40" class="kyuko-date-jigen">
                <table width="40" border="0" cellspacing="0" cellpadding="2">
                    <tr><th width="40"><br></th></tr>
                </table>
            </th>"""
    heads = []
    for index, (month, day) in enumerate(dates):
        span = ' colspan="2"' if index == 0 else ""
        heads.append(
            f'<th height="20" align="left" class="kyuko-date-jigen"{span}>\n'
            f"                    　{month}月{day}日\n                    ({_KYUKO_DAYS[index]})\n                </th>"
        )
    return f"<tr>\n{corner}\n{''.join(heads)}\n{corner}\n</tr>"


def _kyuko_cell(cell: tuple[str, list[str]] | None) -> str:
    if cell is None:
        return """<td width="100" height="100%" valign="top">
                <table width="100" height="100%" border="0" cellspacing="0" cellpadding="2">
                    <tr><td width="100"><br></td></tr>
                </table>
            </td>"""
    status, lines = cell
    return f"""<td width="100" height="100%" valign="top" class="kyuko-{status}">
                <table width="100" height="100%" border="0" cellspacing="0" cellpadding="2">
                    <tr><td width="100" valign="top">{"<br>".join(lines)} </td></tr>
                </table>
            </td>"""


def kyuko_page(
    next_day: str,
    dates: list[tuple[int, int]],
    cells: dict[tuple[int, int], tuple[str, list[str]]],
    *,
    bottom_header: bool = True,
    with_next_link: bool = True,
) -> str:
    """``cells`` maps (period, column 0-7) to (status, text lines); column 0-1 is Monday."""
    rows = [_kyuko_header_row(dates)]
    for period in range(1, 8):
        tds = "\n".join(_kyuko_cell(cells.get((period, column))) for column in range(8))
        rows.append(
            f"""<tr>
            <th width="40" height="100" class="kyuko-date-jigen">
                <table width="40" height="100" border="0" cellspacing="0" cellpadding="0">
                    <tr><th class="kyuko-date-jigen">{period}限</th></tr>
                </table>
            </th>
{tds}
            <th width="40" height="100" class="kyuko-date-jigen">
{period}限</th>
        </tr>"""
        )
    if bottom_header:
        rows.append(_kyuko_header_row(dates))
    next_link = _kyuko_link(next_day, "週&gt;&gt;") if with_next_link else ""
    return f"""<html><head><title>休講補講参照</title></head><body>
<article id="main-func-body" class="main-func-body">
{_KYUKO_LEGEND.format(key=_KYUKO_KEY)}
<form id="entryShowForm" name="DataForm" method="post" action="/campusweb/campussquare.do?_flowExecutionKey={_KYUKO_KEY}">
    <table border="0" cellspacing="0" cellpadding="0" width="100%">
        <tr>
            <td>&nbsp;&nbsp;{_kyuko_link("20261114", "&lt;&lt;&lt;月")}  {_kyuko_link("20261207", "&lt;&lt;週")} &nbsp;&nbsp;{_kyuko_link("20261213", "&lt;日")}</td>
            <td align="center"> {_kyuko_link("20251214", "&lt;&lt;&lt;")} <b>2026年</b>  {_kyuko_link("20271214", "&gt;&gt;&gt;")}</td>
            <td align="right"> {_kyuko_link("20261215", "日&gt;")} &nbsp;&nbsp;{next_link} &nbsp;&nbsp;{_kyuko_link("20270114", "月&gt;&gt;&gt;")}</td>
        </tr>
    </table>
    <div>
    <table border="1" cellspacing="0" cellpadding="0" class="kyuko-kyukohoko">
{chr(10).join(rows)}
    </table>
    </div>
</form>
<p><hr><p><b>学内イベント情報</b><br><textarea name="event" class="kyuko-no-input" readonly></textarea>
</article></body></html>"""


def _course(code: str, room: str, teachers: list[str], name: str) -> list[str]:
    return [code, room, *teachers, "", name]


WEEK_1214 = [(12, 14), (12, 15), (12, 16), (12, 17), (12, 18), (12, 19), (12, 20)]
# (period, column) -> cell, laid out like the observed week: Monday's two
# columns, then Tuesday (column 2) to Sunday (column 7).
KYUKO_CELLS = {
    (1, 0): ("kaiko", _course("3X101", "教室B", ["教員A"], "科目A")),
    (1, 2): ("kaiko", _course("3X102", "教室C", ["教員B"], "科目B")),
    (1, 4): ("kaiko", _course("3X103", "教室B", ["教員C"], "科目C")),
    (1, 5): ("kaiko", _course("3X104", "教室C", ["教員D"], "科目D")),
    (2, 2): ("kaiko", _course("3X105", "教室B", ["教員E"], "科目E")),
    (2, 3): ("kaiko", _course("3X106", "教室D", ["教員F"], "科目F")),
    (2, 4): ("kaiko", _course("3X107", "教室E", ["教員B", "教員G"], "科目G")),
    (2, 5): ("kaiko", _course("3X108", "教室B", ["教員H"], "科目H")),
    (3, 0): ("kaiko", _course("3X109", "教室C", ["教員B"], "科目I")),
    (3, 4): ("kaiko", _course("3X110", "教室B", ["教員I", "教員J", "教員K"], "科目J")),
    (4, 0): ("kaiko", _course("3X111", "教室B", ["教員L"], "科目K")),
    (4, 1): ("kaiko", _course("3X112", "教室B", ["教員L"], "科目L")),
    (4, 4): ("kaiko", _course("3X113", "教室B", ["教員M", "教員N"], "科目M")),
}
# Expected (ISO weekday, period, code) of every cell above.
KYUKO_SLOTS = {
    (1, 1, "3X101"), (2, 1, "3X102"), (4, 1, "3X103"), (5, 1, "3X104"),
    (2, 2, "3X105"), (3, 2, "3X106"), (4, 2, "3X107"), (5, 2, "3X108"),
    (1, 3, "3X109"), (4, 3, "3X110"),
    (1, 4, "3X111"), (1, 4, "3X112"), (4, 4, "3X113"),
}
URIBO_KYUKO_WEEK = kyuko_page("20261221", WEEK_1214, KYUKO_CELLS)


def test_uribo_kyuko_week_all_open_matches_the_slots() -> None:
    from datetime import date

    assert URIBO_KYUKO_WEEK.count('class="kyuko-date-jigen"') >= 14
    week = uribo.parse_kyuko_week(URIBO_KYUKO_WEEK)
    assert week.monday == "2026-12-14"
    assert week.next_href.endswith("day=20261221&dispData=all&dispType=koma")
    slots = {
        (date.fromisoformat(s["date"]).isoweekday(), s["period"], s["course_code"])
        for s in week.sessions
    }
    assert slots == KYUKO_SLOTS and len(week.sessions) == len(KYUKO_SLOTS)
    assert {s["status"] for s in week.sessions} == {"kaiko"}
    g = next(s for s in week.sessions if s["course_code"] == "3X107")
    assert g["room"] == "教室E" and g["instructors"] == ["教員B", "教員G"]
    assert g["course_name"] == "科目G" and g["date"] == "2026-12-17"


def test_uribo_kyuko_week_cancelled_cell_after_monday() -> None:
    # Wednesday 2限 (column 3) becomes a cancellation; a reader that takes the
    # column number as the weekday would put it on Thursday 12/17.
    cells = dict(KYUKO_CELLS)
    cells[(2, 3)] = ("kyuko", _course("3X999", "教室A", ["教員F"], "科目X"))
    week = uribo.parse_kyuko_week(kyuko_page("20261221", WEEK_1214, cells))
    changed = [s for s in week.sessions if s["status"] != "kaiko"]
    assert changed == [
        {
            "date": "2026-12-16",
            "period": 2,
            "course_code": "3X999",
            "status": "kyuko",
            "room": "教室A",
            "course_name": "科目X",
            "instructors": ["教員F"],
        }
    ]
    item = uribo.class_change_item(changed[0], published_at="2026-12-15T07:00:00")
    assert item["source_id"] == "kyuko/20261216/2/3X999"
    assert item["category"] == "class_change"
    assert item["title"] == "【休講】科目X 12/16 2限"
    assert item["metadata"] == {
        "status": "kyuko",
        "room": "教室A",
        "date": "2026-12-16",
        "period": 2,
        "course_code": "3X999",
    }


def test_uribo_kyuko_week_year_comes_from_the_next_week_link() -> None:
    dates = [(12, 28), (12, 29), (12, 30), (12, 31), (1, 1), (1, 2), (1, 3)]
    cells = {(1, 6): ("hoko", _course("3X999", "教室A", ["教員A"], "科目X"))}
    week = uribo.parse_kyuko_week(kyuko_page("20270104", dates, cells))
    assert week.monday == "2026-12-28"
    assert [(s["date"], s["status"]) for s in week.sessions] == [("2027-01-02", "hoko")]


def test_uribo_kyuko_week_legend_only_page_has_no_changes() -> None:
    # Every cell is kaiko; kyuko/hoko/kyoshitsu/jishu appear only in the legend.
    assert 'class="kyuko-kyuko"' in URIBO_KYUKO_WEEK and 'class="kyuko-hoko"' in URIBO_KYUKO_WEEK
    week = uribo.parse_kyuko_week(URIBO_KYUKO_WEEK)
    assert [s for s in week.sessions if s["status"] != "kaiko"] == []


def test_uribo_kyuko_week_empty_week_is_valid() -> None:
    week = uribo.parse_kyuko_week(kyuko_page("20261221", WEEK_1214, {}))
    assert week.sessions == [] and week.dates[0] == "2026-12-14" and week.dates[-1] == "2026-12-20"


def test_uribo_kyuko_week_bad_pages_are_page_errors() -> None:
    import pytest

    bad = {
        "no next-week link": kyuko_page("20261221", WEEK_1214, KYUKO_CELLS, with_next_link=False),
        "unreadable headers": kyuko_page("20261221", WEEK_1214, KYUKO_CELLS).replace("月14日", "月--日"),
        "six headers": kyuko_page("20261221", WEEK_1214[:6], KYUKO_CELLS),
        "headers of another week": kyuko_page("20261228", WEEK_1214, KYUKO_CELLS),
        "no table": kyuko_page("20261221", WEEK_1214, KYUKO_CELLS).replace(
            'class="kyuko-kyukohoko"', 'class="other"'
        ),
        "sign-in error page": URIBO_AUTH_ERROR,
    }
    for label, html in bad.items():
        with pytest.raises(uribo.UriboPageError):
            uribo.parse_kyuko_week(html)
        assert label


def test_uribo_kyuko_week_bottom_header_row_is_not_an_error() -> None:
    with_bottom = kyuko_page("20261221", WEEK_1214, KYUKO_CELLS, bottom_header=True)
    without = kyuko_page("20261221", WEEK_1214, KYUKO_CELLS, bottom_header=False)
    assert with_bottom.count("月14日") == 2 and without.count("月14日") == 1
    assert uribo.parse_kyuko_week(with_bottom).sessions == uribo.parse_kyuko_week(without).sessions


# ----------------------------------------------------- class portfolio (JPW)
_PORTFOLIO_KEY = "_cPORT-0000_kPORT-0001"


def _portfolio_row(code: str, name: str, slot: str) -> str:
    return f"""<tr>
<td></td>
<td><a href="/campusweb/campussquare.do?_flowExecutionKey={_PORTFOLIO_KEY}&amp;_eventId=detailRishu&amp;nendo=2026&amp;jikanwariShozokuCd=15&amp;jikanwariCd={code}">{name}</a></td>
<td class="menu">
<a class="iTip" title="お知らせは登録されていません。"><img src="/campusweb/theme/jugyoportfolio/image/kj_none.png"/></a>
<a class="iTip" title="授業アンケートは登録されていません。"><img src="/campusweb/theme/jugyoportfolio/image/en_none.png"/></a>
<a class="iTip" title="休講補講は登録されていません。"><img src="/campusweb/theme/jugyoportfolio/image/kh_none.png"/></a>
</td>
<td>{slot}</td>
</tr>"""


def portfolio_page(rows: list[str], *, selector: bool = True, table: bool = True) -> str:
    select = (
        """<input id="nendo" name="nendo" type="text" value="2026" size="4" maxlength="4"/>年度
    <select id="gakkiKbnCd" name="gakkiKbnCd">
        <option value="3">第1クォーター</option><option value="4">第2クォーター</option><option value="5">第3クォーター</option><option value="6" selected="selected">第4クォーター</option>
    </select>"""
        if selector
        else ""
    )
    listing = (
        f"""<table class="list_tbl" width="100%">
<thead><tr><th width="30"></th><th>科目</th><th></th><th>曜日・時限</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table>"""
        if table
        else ""
    )
    return f"""<html><head><title>授業ポートフォリオ</title></head><body>
<div id="jugyo_portfolio_div">
<div id="note"><div class="notice">Whats NEW!!</div><ul><li class="none">新着おしらせはありません。</li></ul></div>
<p class="head">履修科目一覧</p>
<form id="jpReferForm" name="SearchForm" method="post" action="/campusweb/campussquare.do">
    <input type="hidden" name="_eventId" value="changeNendoGakkiGakusei">
    <input type="hidden" name="_flowExecutionKey" value="{_PORTFOLIO_KEY}">
    {select}
</form>
{listing}
</div></body></html>"""


def test_uribo_portfolio_list_rows() -> None:
    html = portfolio_page([_portfolio_row("3X999", "科目X", "水2"), _portfolio_row("3X101", "科目A", "月1")])
    portfolio = uribo.parse_portfolio(html)
    assert portfolio.term_label == "第4クォーター"
    assert [(c["academic_year"], c["shozoku_code"], c["course_code"]) for c in portfolio.courses] == [
        (2026, "15", "3X999"),
        (2026, "15", "3X101"),
    ]
    assert portfolio.courses[0]["course_name"] == "科目X"
    assert portfolio.courses[0]["schedule_text"] == "水2"


def test_uribo_portfolio_list_empty_table_is_valid_and_missing_page_is_an_error() -> None:
    import pytest

    assert uribo.parse_portfolio(portfolio_page([])).courses == []
    assert uribo.parse_portfolio(portfolio_page([], selector=False)).courses == []
    with pytest.raises(uribo.UriboPageError):
        uribo.parse_portfolio(portfolio_page([], selector=False, table=False))
    with pytest.raises(uribo.UriboPageError):
        uribo.parse_portfolio(URIBO_AUTH_ERROR)
