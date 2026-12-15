"""Uribo-net (CampusSquare) page checks and notice-board parsers.

Only read-only list screens are parsed here.  Opening pages is done by
``uribo_mcp.live``; the URL allow-list lives there too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from uribo_mcp.errors import UriboMcpError

HOST = "kym22-web.ofc.kobe-u.ac.jp"
START_URL = f"https://{HOST}/campusweb/"
KEIJI_PREFIX = "keiji/"
AUTH_ERROR_TITLE = "認証エラー"


class UriboPageError(UriboMcpError):
    """A Uribo-net page was not the expected screen; nothing from it is written."""


def _iso(text: str) -> str | None:
    m = re.search(r"(\d{4})/(\d{1,2})/(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?", text)
    if not m:
        return None
    y, mo, d, h, mi = m.groups()
    base = f"{y}-{int(mo):02d}-{int(d):02d}"
    return f"{base}T{int(h):02d}:{mi}:00" if h else base


def _text(node) -> str:
    return re.sub(r"[\s　]+", " ", node.get_text(" ")).strip()


def _query(href: str) -> dict[str, list[str]]:
    return parse_qs(urlparse(href.replace("&amp;", "&")).query, keep_blank_values=True)


# ------------------------------------------------------------ auth error page
def is_auth_error(source: str | None, url: str | None) -> bool:
    """True for the CampusSquare "認証エラー" page or a browser that left Uribo-net.

    The page body is not searched for ``Shibboleth.sso/Logout``: every normal
    page carries it in the header logout link (``ssoLogoutPage=...``).  The URL
    checks cover Selenium having already run the page's ``onload`` logout.
    """
    if url:
        parsed = urlparse(str(url))
        if parsed.path.startswith("/Shibboleth.sso/"):
            return True
        if (parsed.hostname or "") != HOST:
            return True
    if not source:
        return False
    soup = BeautifulSoup(source, "html.parser")
    title = soup.find("title")
    if title is not None and _text(title) == AUTH_ERROR_TITLE:
        return True
    body = soup.find("body")
    onload = re.sub(r"\s+", "", str(body.get("onload") or "")) if body is not None else ""
    return onload.rstrip(";") == "logout()"


# -------------------------------------------------------------- genre table
@dataclass(frozen=True)
class KeijiGenre:
    keijitype: str
    genrecd: str
    name: str
    count: int | None
    href: str

    @property
    def key(self) -> str:
        return f"{self.keijitype}/{self.genrecd}"


def _header_texts(table) -> list[str]:
    row = None
    thead = table.find("thead")
    if thead is not None:
        row = thead.find("tr")
    if row is None:
        for candidate in table.find_all("tr"):
            if candidate.find("th"):
                row = candidate
                break
    if row is None:
        return []
    return [_text(th).replace(" ", "") for th in row.find_all("th")]


def _tables_with(soup, *names: str):
    for table in soup.find_all("table"):
        headers = _header_texts(table)
        if all(name in headers for name in names):
            yield table, headers


def parse_genre_list(html: str) -> list[KeijiGenre]:
    """Genres on the notice-board start screen, with the count shown for each.

    Raises UriboPageError when the genre table is missing: the page is not the
    notice-board screen, and reading it as "0 notices" would hide every row.
    """
    soup = BeautifulSoup(html, "html.parser")
    tables = list(_tables_with(soup, "ジャンル", "件数"))
    if not tables:
        raise UriboPageError("keiji: genre table not found on the notice-board page")
    genres: list[KeijiGenre] = []
    seen: set[str] = set()
    for table, _ in tables:
        for link in table.find_all("a", href=True):
            query = _query(str(link["href"]))
            if query.get("_eventId") != ["dispKeijiListGenre"]:
                continue
            keijitype = (query.get("keijitype") or [""])[0]
            genrecd = (query.get("genrecd") or [""])[0]
            if not keijitype or not genrecd:
                continue
            row = link.find_parent("tr")
            cells = row.find_all("td", recursive=False) if row else []
            count_text = _text(cells[1]) if len(cells) > 1 else ""
            # "13件" or "0件 (未読0件)": the first number is the count.
            match = re.search(r"(\d+)\s*件", count_text)
            genre = KeijiGenre(
                keijitype=keijitype,
                genrecd=genrecd,
                name=_text(link),
                count=int(match.group(1)) if match else None,
                href=str(link["href"]).replace("&amp;", "&"),
            )
            if genre.key in seen:
                continue
            seen.add(genre.key)
            genres.append(genre)
    return genres


# --------------------------------------------------------------- notice rows
def _period(text: str) -> tuple[str | None, str | None]:
    start = re.search(r"(\d{4}/\d{1,2}/\d{1,2})\s*から", text)
    end = re.search(r"(\d{4}/\d{1,2}/\d{1,2})\s*まで", text)
    return (_iso(start.group(1)) if start else None, _iso(end.group(1)) if end else None)


def _column(headers: list[str], cells: list, name: str) -> str | None:
    if name in headers:
        index = headers.index(name)
        if index < len(cells):
            return _text(cells[index])
    return None


def parse_keiji_list(
    html: str, *, start_url: str = START_URL, genre_name: str | None = None
) -> list[dict]:
    """Notice rows from a list screen (start-screen unread list or a genre list).

    Columns are chosen by header name, because the genre list puts 掲載日時
    last while the unread list puts it first.  Detail links are never opened.
    """
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict] = []
    seen: set[str] = set()
    headers_by_table: dict[int, list[str]] = {}
    for a in soup.find_all("a", href=True):
        q = _query(str(a["href"]))
        if not q.get("seqNo") or not q.get("keijitype"):
            continue
        sid = f"keiji/{q['keijitype'][0]}/{q.get('genrecd', [''])[0]}/{q['seqNo'][0]}"
        title = _text(a)
        if not title or sid in seen:
            continue
        seen.add(sid)
        row = a.find_parent("tr")
        cells = row.find_all("td", recursive=False) if row else []
        table = row.find_parent("table") if row else None
        headers: list[str] = []
        if table is not None:
            headers = headers_by_table.setdefault(id(table), _header_texts(table))

        if headers:
            published = _column(headers, cells, "掲載日時")
            published_at = _iso(published) if published else None
        else:  # a bare list without a header row: the date leads the row
            published_at = _iso(_text(cells[0])) if cells else None
        posted_from, posted_until = _period(_column(headers, cells, "掲示期間") or "")
        out.append(
            {
                "source": "uribo",
                "source_id": sid,
                "category": "announcement",
                "title": title,
                "body": None,
                "url": start_url,
                "course_name": None,
                "published_at": published_at,
                "deadline": None,
                "metadata": {
                    "genre": _column(headers, cells, "ジャンル") or genre_name,
                    "posted_from": posted_from,
                    "posted_until": posted_until,
                },
            }
        )
    return out


def parse_keiji_genre_page(html: str, genre: KeijiGenre) -> list[dict]:
    """Rows of one genre list; UriboPageError when the list table is missing."""
    soup = BeautifulSoup(html, "html.parser")
    if not any(True for _ in _tables_with(soup, "表題", "掲載日時")):
        raise UriboPageError(f"keiji genre {genre.key}: notice list table not found")
    prefix = f"{KEIJI_PREFIX}{genre.key}/"
    return [
        row
        for row in parse_keiji_list(html, genre_name=genre.name)
        if row["source_id"].startswith(prefix)
    ]


@dataclass
class KeijiSnapshot:
    items: list[dict] = field(default_factory=list)
    complete: bool = False
    failures: list[str] = field(default_factory=list)
    shortfalls: list[str] = field(default_factory=list)


NO_GENRE_LINKS = "keiji: no genre link was read from the genre table"


def genres_to_open(genres: list[KeijiGenre]) -> list[KeijiGenre]:
    """Genres whose list must be read: a count of 1 or more, or an unreadable count."""
    return [genre for genre in genres if genre.count is None or genre.count > 0]


def collect_keiji(top_html: str, genre_pages: dict[str, str]) -> KeijiSnapshot:
    """Merge the genre lists and the start-screen unread list.

    ``complete`` is true only when every genre with notices was read and each
    yielded at least the count the start screen showed; only then may rows
    that were not seen be marked unavailable.  A genre table with no genre
    link at all is not a complete read: the links may have changed shape, and
    reading that as "no notices" would hide every stored row.
    """
    genres = parse_genre_list(top_html)
    snapshot = KeijiSnapshot()
    by_id: dict[str, dict] = {}
    complete = True
    if not genres:
        complete = False
        snapshot.shortfalls.append(NO_GENRE_LINKS)
    for genre in genres_to_open(genres):
        html = genre_pages.get(genre.key)
        if html is None:
            complete = False
            snapshot.shortfalls.append(f"{genre.key}: not opened")
            continue
        try:
            rows = parse_keiji_genre_page(html, genre)
        except UriboPageError as exc:
            complete = False
            snapshot.failures.append(str(exc))
            continue
        if genre.count is None or len(rows) < genre.count:
            complete = False
            snapshot.shortfalls.append(f"{genre.key}: read {len(rows)} of {genre.count}")
        for row in rows:
            by_id.setdefault(row["source_id"], row)
    for row in parse_keiji_list(top_html):
        by_id.setdefault(row["source_id"], row)
    snapshot.items = list(by_id.values())
    snapshot.complete = complete
    return snapshot


# ------------------------------------------------- class cancellations (D9)
KYUKO_PREFIX = "kyuko/"
KYUKO_STATUSES = ("kaiko", "kyuko", "hoko", "kyoshitsu", "jishu")
KYUKO_LABELS = {
    "kaiko": "開講",
    "kyuko": "休講",
    "hoko": "補講",
    "kyoshitsu": "教室変更",
    "jishu": "実習",
}
_DATE_HEADER = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_PERIOD_HEADER = re.compile(r"(\d+)\s*限")


@dataclass
class KyukoWeek:
    """One week of the class-cancellation screen (KHW0001100-flow).

    ``monday`` is an ISO date; ``sessions`` holds every timetable cell with one
    of the ``KYUKO_STATUSES`` (``kaiko`` included); ``next_href`` is the "週>>"
    link.  ``unknown_status`` counts the filled cells whose ``kyuko-*`` class is
    not a known status: they are left out of ``sessions``.
    """

    monday: str
    next_href: str
    sessions: list[dict] = field(default_factory=list)
    unknown_status: int = 0

    @property
    def dates(self) -> list[str]:
        from datetime import date, timedelta

        start = date.fromisoformat(self.monday)
        return [(start + timedelta(days=offset)).isoformat() for offset in range(7)]


def _next_week_link(soup) -> tuple[str, str]:
    """``(href, day)`` of the "週>>" link; UriboPageError when it is missing."""
    for link in soup.find_all("a", href=True):
        if re.sub(r"\s+", "", link.get_text()) != "週>>":
            continue
        href = str(link["href"]).replace("&amp;", "&")
        day = (_query(href).get("day") or [""])[0]
        if re.fullmatch(r"\d{8}", day):
            return href, day
    raise UriboPageError("kyuko: the next-week link (週>>) was not found")


def kyuko_next_week_href(html: str) -> str:
    """The "週>>" href as given on the page (never rebuilt)."""
    return _next_week_link(BeautifulSoup(html, "html.parser"))[0]


def _cell_lines(td) -> list[str]:
    """Text lines of a status cell, split at ``<br>`` (blank lines kept).

    The text sits in a table nested inside the outer ``td``.
    """
    inner = td.find("td") or td
    lines: list[str] = [""]
    for node in inner.descendants:
        name = getattr(node, "name", None)
        if name == "br":
            lines.append("")
        elif name is None:
            lines[-1] += str(node)
    return [re.sub(r"[\s　]+", " ", line).strip() for line in lines]


def _session_from_cell(td, status: str, day: str, period: int) -> dict | None:
    lines = _cell_lines(td)
    while lines and not lines[-1]:
        lines.pop()
    while lines and not lines[0]:
        lines.pop(0)
    if not lines:
        return None
    code = lines[0]
    room = lines[1] if len(lines) > 1 else ""
    rest = lines[2:]
    if "" in rest:
        blank = rest.index("")
        instructors = [line for line in rest[:blank] if line]
        course_name = " ".join(line for line in rest[blank + 1 :] if line)
    else:
        instructors = rest[:-1]
        course_name = rest[-1] if rest else ""
    return {
        "date": day,
        "period": period,
        "course_code": code,
        "status": status,
        "room": room or None,
        "course_name": course_name or None,
        "instructors": instructors,
    }


def parse_kyuko_week(html: str) -> KyukoWeek:
    """Read one week of the class-cancellation timetable.

    Only ``table.kyuko-kyukohoko`` is read (the legend uses the same ``kyuko-*``
    classes outside it).  The first row's date headers, with their colspans
    expanded, map each column to a day: a day may span several columns (Monday
    did, with ``colspan=2``), so a column number is never taken as a weekday.
    The week's Monday is the "週>>" link's ``day`` minus 7 days, and every
    header must show that week's dates.  A page without the table, without
    seven date headers in its first row, or without the "週>>" link raises
    UriboPageError; a week whose cells are all empty is a valid empty week.
    A filled cell whose ``kyuko-*`` class is none of ``KYUKO_STATUSES`` is not
    returned; ``KyukoWeek.unknown_status`` counts it and the page still parses.
    """
    from datetime import date, timedelta

    soup = BeautifulSoup(html, "html.parser")
    table = soup.select_one("table.kyuko-kyukohoko")
    if table is None:
        raise UriboPageError("kyuko: table.kyuko-kyukohoko not found")
    _, day = _next_week_link(soup)
    monday = date(int(day[:4]), int(day[4:6]), int(day[6:])) - timedelta(days=7)

    rows = table.find_all("tr", recursive=False)
    tbody = table.find("tbody")
    if not rows and tbody is not None:
        rows = tbody.find_all("tr", recursive=False)
    if not rows:
        raise UriboPageError("kyuko: the timetable has no rows")

    def date_headers(row) -> list:
        return [
            th
            for th in row.find_all("th", recursive=False)
            if "kyuko-date-jigen" in (th.get("class") or []) and _DATE_HEADER.search(th.get_text())
        ]

    headers = date_headers(rows[0])
    if len(headers) != 7:
        raise UriboPageError(f"kyuko: {len(headers)} date headers in the first row, expected 7")
    columns: list[str] = []
    for offset, th in enumerate(headers):
        expected = monday + timedelta(days=offset)
        found = _DATE_HEADER.search(th.get_text())
        month, dom = (int(found.group(1)), int(found.group(2))) if found else (0, 0)
        if (month, dom) != (expected.month, expected.day):
            raise UriboPageError(
                f"kyuko: header {month}/{dom} does not match the week of {monday.isoformat()}"
            )
        try:
            span = max(1, int(str(th.get("colspan") or "1")))
        except ValueError:
            span = 1
        columns.extend([expected.isoformat()] * span)

    sessions: list[dict] = []
    unknown_status = 0
    for row in rows[1:]:
        if date_headers(row):
            continue  # the date header row repeated at the bottom
        lead = row.find("th", recursive=False)
        match = _PERIOD_HEADER.search(lead.get_text()) if lead is not None else None
        if match is None:
            continue
        period = int(match.group(1))
        cells = row.find_all("td", recursive=False)
        if len(cells) != len(columns):
            raise UriboPageError(
                f"kyuko: period {period} has {len(cells)} cells, the header has {len(columns)}"
            )
        for column, td in enumerate(cells):
            status = next(
                (
                    name.removeprefix("kyuko-")
                    for name in (td.get("class") or [])
                    if name.startswith("kyuko-")
                ),
                None,
            )
            if status is None:
                continue
            session = _session_from_cell(td, status, columns[column], period)
            if session is None:
                continue
            if status not in KYUKO_STATUSES:
                unknown_status += 1  # a new state of the page: counted, never stored
                continue
            sessions.append(session)
    return KyukoWeek(
        monday=monday.isoformat(),
        next_href=_next_week_link(soup)[0],
        sessions=sessions,
        unknown_status=unknown_status,
    )


def class_change_title(session: dict) -> str:
    """「【休講】科目X 12/14 1限」."""
    label = KYUKO_LABELS.get(session["status"], session["status"])
    month, dom = (int(x) for x in session["date"].split("-")[1:])
    name = session.get("course_name") or session["course_code"]
    return f"【{label}】{name} {month}/{dom} {session['period']}限"


def class_change_item(session: dict, *, published_at: str | None) -> dict:
    """The ``items`` row for a cell whose status is not ``kaiko``."""
    compact = session["date"].replace("-", "")
    status = session["status"]
    return {
        "source": "uribo",
        "source_id": f"{KYUKO_PREFIX}{compact}/{session['period']}/{session['course_code']}",
        "category": "class_change",
        "title": class_change_title(session),
        # A room change names the new room in the body (design H5c).
        "body": session.get("room") if status == "kyoshitsu" else None,
        "url": START_URL,
        "course_name": session.get("course_name"),
        "published_at": published_at,
        "deadline": None,
        "metadata": {
            "status": status,
            "room": session.get("room"),
            "date": session["date"],
            "period": session["period"],
            "course_code": session["course_code"],
        },
    }


# ------------------------------------------------ registered courses (D10)
@dataclass
class Portfolio:
    term_label: str | None
    courses: list[dict] = field(default_factory=list)


def parse_portfolio(html: str) -> Portfolio:
    """Registered courses on the class-portfolio start screen (JPW0001000-flow).

    The key (nendo, jikanwariShozokuCd, jikanwariCd) comes from the query of
    each ``detailRishu`` link; the link itself is never opened.  A page with
    neither the term selector nor the course table raises UriboPageError; the
    table with no rows is a valid empty term.
    """
    soup = BeautifulSoup(html, "html.parser")
    select = soup.select_one("select[name=gakkiKbnCd]")
    tables = [
        table
        for table in soup.select("table.list_tbl")
        if {"科目", "曜日・時限"} <= set(_header_texts(table))
    ]
    if select is None and not tables:
        raise UriboPageError("portfolio: neither the term selector nor the course table was found")
    term_label = None
    if select is not None:
        option = select.find("option", selected=True)
        term_label = _text(option) if option is not None else None
    courses: list[dict] = []
    seen: set[tuple] = set()
    for table in tables:
        headers = _header_texts(table)
        for link in table.find_all("a", href=True):
            query = _query(str(link["href"]))
            if query.get("_eventId") != ["detailRishu"]:
                continue
            nendo = (query.get("nendo") or [""])[0]
            shozoku = (query.get("jikanwariShozokuCd") or [""])[0]
            code = (query.get("jikanwariCd") or [""])[0]
            if not (nendo.isdigit() and shozoku and code):
                continue
            key = (int(nendo), shozoku, code)
            if key in seen:
                continue
            seen.add(key)
            row = link.find_parent("tr")
            cells = row.find_all("td", recursive=False) if row else []
            courses.append(
                {
                    "academic_year": key[0],
                    "shozoku_code": shozoku,
                    "course_code": code,
                    "course_name": _text(link) or None,
                    "schedule_text": _column(headers, cells, "曜日・時限") or None,
                    "term_label": term_label,
                }
            )
    return Portfolio(term_label=term_label, courses=courses)


__all__ = [
    "HOST",
    "KEIJI_PREFIX",
    "KYUKO_LABELS",
    "KYUKO_PREFIX",
    "KYUKO_STATUSES",
    "START_URL",
    "KeijiGenre",
    "KeijiSnapshot",
    "KyukoWeek",
    "Portfolio",
    "UriboPageError",
    "class_change_item",
    "class_change_title",
    "collect_keiji",
    "genres_to_open",
    "is_auth_error",
    "kyuko_next_week_href",
    "parse_genre_list",
    "parse_keiji_genre_page",
    "parse_keiji_list",
    "parse_kyuko_week",
    "parse_portfolio",
]
