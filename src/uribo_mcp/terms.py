"""Which academic year and term a course belongs to (design D6).

The value is computed whenever it is read and never written to the database:
a guess stored as fact would stay wrong for courses that are no longer synced.

Order of evidence:

1. ``courses.academic_year`` / ``courses.term`` (the BEEF+ heading, Moodle).
2. The public syllabus' 開講区分, passed in as ``syllabus_term`` when the caller joined
   ``syllabi`` to the course.  It is read from a page, so it is not ``term_estimated``.
3. The BEEF+ ``idnumber``.  Only the 13-character shape ``YYYY`` + 5 alphanumerics
   (a timetable code, usually containing a letter) + 4 digits is read; anything else
   (``2026_3X004``, ``99992025-100``, ``26``, Moodle and venture ids) has no term.
   The year is the first four characters.  The term is the first digit of the
   last four: 2 = 後期, 3 = 第1クォーター and 6 = 第4クォーター were seen on a few
   courses; 1 = 前期, 4 = 第2クォーター and 5 = 第3クォーター are inferred.  Everything
   found this way is marked ``term_estimated`` whatever the digit, because it was
   not read from a heading.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

IDNUMBER_SHAPE = re.compile(r"[0-9]{4}[0-9A-Z]{5}[0-9]{4}")

TERM_BY_DIGIT = {
    "1": "前期",
    "2": "後期",
    "3": "第1クォーター",
    "4": "第2クォーター",
    "5": "第3クォーター",
    "6": "第4クォーター",
}


@dataclass(frozen=True)
class EffectiveTerm:
    """``term`` is ``None`` when it is unknown; ``term_estimated`` is then ``False``."""

    academic_year: int | None
    term: str | None
    term_estimated: bool
    source: str | None  # "course" | "syllabus" | "idnumber" | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "academic_year": self.academic_year,
            "term": self.term,
            "term_estimated": self.term_estimated,
        }


def _field(course: Mapping[str, Any] | Any, name: str) -> Any:
    """Read a column from a dict or a ``sqlite3.Row`` (neither raises for a missing key)."""
    try:
        return course[name]
    except (KeyError, IndexError, TypeError):
        return None


def _year(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def term_from_idnumber(idnumber: Any) -> tuple[int, str] | None:
    """``(academic_year, term)`` guessed from a BEEF+ idnumber, or ``None``."""
    if not isinstance(idnumber, str) or not IDNUMBER_SHAPE.fullmatch(idnumber):
        return None
    term = TERM_BY_DIGIT.get(idnumber[-4])
    if term is None:
        return None
    return int(idnumber[:4]), term


def effective_term(course: Mapping[str, Any] | Any) -> EffectiveTerm:
    """Term of a ``courses`` row (dict or ``sqlite3.Row``), following design D6."""
    year = _year(_field(course, "academic_year"))
    term = _field(course, "term")
    term = term.strip() if isinstance(term, str) else None
    if term:
        return EffectiveTerm(year, term, False, "course")
    # The syllabus' 開講区分 (joined in by the reader as ``syllabus_term``) is read from a
    # page, not guessed, so it is not marked estimated.
    syllabus_term = _field(course, "syllabus_term")
    syllabus_term = syllabus_term.strip() if isinstance(syllabus_term, str) else None
    if syllabus_term:
        return EffectiveTerm(year, syllabus_term, False, "syllabus")
    guessed = term_from_idnumber(_field(course, "idnumber"))
    if guessed is not None:
        return EffectiveTerm(year if year is not None else guessed[0], guessed[1], True, "idnumber")
    return EffectiveTerm(year, None, False, None)


__all__ = ["EffectiveTerm", "effective_term", "term_from_idnumber"]
