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


def genres_to_open(genres: list[KeijiGenre]) -> list[KeijiGenre]:
    """Genres whose list must be read: a count of 1 or more, or an unreadable count."""
    return [genre for genre in genres if genre.count is None or genre.count > 0]


def collect_keiji(top_html: str, genre_pages: dict[str, str]) -> KeijiSnapshot:
    """Merge the genre lists and the start-screen unread list.

    ``complete`` is true only when every genre with notices was read and each
    yielded at least the count the start screen showed; only then may rows
    that were not seen be marked unavailable.
    """
    genres = parse_genre_list(top_html)
    snapshot = KeijiSnapshot()
    by_id: dict[str, dict] = {}
    complete = True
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


__all__ = [
    "HOST",
    "KEIJI_PREFIX",
    "START_URL",
    "KeijiGenre",
    "KeijiSnapshot",
    "UriboPageError",
    "collect_keiji",
    "genres_to_open",
    "is_auth_error",
    "parse_genre_list",
    "parse_keiji_genre_page",
    "parse_keiji_list",
]
