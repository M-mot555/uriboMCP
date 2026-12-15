"""Public course syllabus pages of Kobe University (design D11).

Each course has a static page that needs no sign-in::

    https://kym22-web.ofc.kobe-u.ac.jp/kobe_syllabus/{year}/{shozoku}/data/{year}_{code}.html

The page is UTF-8 but is served without a charset in ``Content-Type`` (so
``requests`` would guess ISO-8859-1) and its HTML is broken (``<td ...>見出し</th>``),
so it is decoded from the raw bytes and read with regular expressions instead of
an HTML tree.  Pages are fetched with a bare session that never carries a cookie.
"""

from __future__ import annotations

import html as html_module
import re
from dataclasses import dataclass, field
from typing import Any

SYLLABUS_HOST = "kym22-web.ofc.kobe-u.ac.jp"
SYLLABUS_URL = "https://" + SYLLABUS_HOST + "/kobe_syllabus/{year}/{shozoku}/data/{year}_{code}.html"

# At most this many pages are requested in one sync (design §4.4).
MAX_SYLLABUS_REQUESTS = 20
REQUEST_TIMEOUT_SECONDS = 30
USER_AGENT = "uribo-mcp/0.1 (personal course sync)"

_KEY_PART = re.compile(r"[0-9A-Za-z]{1,16}")
_FLAGS = re.IGNORECASE | re.DOTALL

# ``<td class="gaibu-syllabus-kihon">見出し</td><td>値</td>``; the closing tag of the heading
# is sometimes ``</th>``, so any of ``</td>``/``</th>`` ends it.
_KIHON = re.compile(
    r"<t[dh][^>]*gaibu-syllabus-kihon[^>]*>(.*?)</t[dh]>\s*<td[^>]*>(.*?)</td>", _FLAGS
)
_DETAIL_HEADING = re.compile(
    r"<t[dh][^>]*gaibu-syllabus-detail[^>]*>\s*■\s*(.*?)</t[dh]>", _FLAGS
)
_TITLE_CELL = re.compile(r"<t[dh][^>]*gaibu-syllabus-title[^>]*>", _FLAGS)
_TANTO_ANCHOR = re.compile(r"<a\s+name\s*=\s*[\"']?tanto", _FLAGS)
_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", _FLAGS)
_BODY_CELL = re.compile(
    r"<td[^>]*class\s*=\s*[\"']?gaibu-syllabus[\"']?(?:\s[^>]*)?>(.*?)</td>", _FLAGS
)
_UPDATED = re.compile(r"最終更新日\s*[:：]\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


@dataclass(frozen=True)
class Syllabus:
    """What was read from one syllabus page.  Empty when the page was not a syllabus."""

    fields: dict[str, str] = field(default_factory=dict)
    instructors: list[dict[str, str]] = field(default_factory=list)
    last_updated: str | None = None  # ISO date of 最終更新日

    def to_json_value(self) -> dict[str, Any]:
        """The shape stored in ``syllabi.fields_json``."""
        return {"fields": self.fields, "instructors": self.instructors}


@dataclass(frozen=True)
class SyllabusFetch:
    url: str
    http_status: int
    content: bytes | None  # only for a 200 response


def valid_key(academic_year: Any, shozoku_code: Any, course_code: Any) -> bool:
    """Whether the key can be placed in a URL without surprises."""
    return (
        isinstance(academic_year, int)
        and 1990 <= academic_year <= 2100
        and isinstance(shozoku_code, str)
        and _KEY_PART.fullmatch(shozoku_code) is not None
        and isinstance(course_code, str)
        and _KEY_PART.fullmatch(course_code) is not None
    )


def syllabus_url(academic_year: int, shozoku_code: str, course_code: str) -> str:
    if not valid_key(academic_year, shozoku_code, course_code):
        raise ValueError("unsafe syllabus key")
    return SYLLABUS_URL.format(year=academic_year, shozoku=shozoku_code, code=course_code)


def new_session():
    """A session with no cookies; pages are fetched without signing in."""
    import requests

    session = requests.Session()
    session.cookies.clear()
    return session


def fetch_syllabus(
    session, academic_year: int, shozoku_code: str, course_code: str
) -> SyllabusFetch:
    """GET one syllabus page.  Raises ``requests.RequestException`` on network trouble.

    No cookie is sent: the request carries only a User-Agent, and any cookie the
    server sets is dropped from ``session`` before the next request.  Redirects
    are not followed, so a redirect to a sign-in page is recorded as a status,
    never opened.
    """
    url = syllabus_url(academic_year, shozoku_code, course_code)
    try:
        response = session.get(
            url,
            headers={"User-Agent": USER_AGENT},
            timeout=REQUEST_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
        status = int(response.status_code)
        content = response.content if status == 200 else None
    finally:
        jar = getattr(session, "cookies", None)
        if jar is not None and hasattr(jar, "clear"):
            jar.clear()
    return SyllabusFetch(url=url, http_status=status, content=content)


def _text(fragment: str) -> str:
    """Tags removed, entities decoded, runs of blank lines collapsed."""
    text = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.IGNORECASE)
    text = re.sub(r"</(?:p|div|tr|li|table|ul|ol)\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]*>", "", text)
    text = html_module.unescape(text).replace("\xa0", " ").replace("\u3000", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def parse_syllabus(content: bytes | str) -> Syllabus:
    """Read a syllabus page given as raw bytes (UTF-8) or already decoded text."""
    page = content if isinstance(content, str) else content.decode("utf-8", errors="replace")
    fields: dict[str, str] = {}
    for heading, value in _KIHON.findall(page):
        name = _text(heading)
        if name:
            fields.setdefault(name, _text(value))

    tanto = _TANTO_ANCHOR.search(page)
    boundaries = sorted(
        [m.start() for m in _TITLE_CELL.finditer(page)] + ([tanto.start()] if tanto else [])
    )
    headings = list(_DETAIL_HEADING.finditer(page))
    body_end = page.lower().find("</body>")
    for index, match in enumerate(headings):
        end = body_end if body_end >= 0 else len(page)
        following = [m.start() for m in headings[index + 1 :][:1]]
        following += [pos for pos in boundaries if pos > match.end()][:1]
        if following:
            end = min(end, *following)
        name = _text(match.group(1))
        if name:
            fields.setdefault(name, _text(page[match.end() : end]))

    instructors: list[dict[str, str]] = []
    if tanto:
        for row in _ROW.findall(page[tanto.end() :]):
            cells = [_text(cell) for cell in _BODY_CELL.findall(row)]
            if cells and cells[0]:
                instructors.append(
                    {"name": cells[0], "affiliation": cells[1] if len(cells) > 1 else ""}
                )

    updated = _UPDATED.search(html_module.unescape(page))
    last_updated = (
        f"{int(updated.group(1)):04d}-{int(updated.group(2)):02d}-{int(updated.group(3)):02d}"
        if updated
        else None
    )
    return Syllabus(fields=fields, instructors=instructors, last_updated=last_updated)
