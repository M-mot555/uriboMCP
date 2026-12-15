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
