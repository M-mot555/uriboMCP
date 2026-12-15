"""effective_term (design D6, H1): term of a course, and whether it was only guessed."""

from __future__ import annotations

import sqlite3

import pytest

from uribo_mcp.terms import effective_term


def course(**values):
    return {"academic_year": None, "term": None, "idnumber": None, **values}


# Synthetic ids in the real shape: year + 5 chars of timetable code (letters allowed) + 4 digits.
@pytest.mark.parametrize(
    ("idnumber", "term"),
    [
        ("20263X0991001", "前期"),
        ("20263X0992001", "後期"),
        ("20263X0993001", "第1クォーター"),
        ("20263X0994001", "第2クォーター"),
        ("20263X0995001", "第3クォーター"),
        ("20263X0996001", "第4クォーター"),
    ],
)
def test_idnumber_last_four_digits_give_the_term(idnumber, term):
    result = effective_term(course(idnumber=idnumber))
    assert (result.academic_year, result.term) == (2026, term)


@pytest.mark.parametrize("digit", "123456")
def test_a_term_found_in_the_idnumber_is_always_marked_estimated(digit):
    # 2, 3 and 6 were seen on real courses, but never as a heading: still a guess.
    assert effective_term(course(idnumber=f"20263X099{digit}001")).term_estimated is True


@pytest.mark.parametrize("digit", "0789")
def test_unknown_digits_give_no_term(digit):
    result = effective_term(course(idnumber=f"20263X099{digit}001"))
    assert (result.term, result.term_estimated) == (None, False)


@pytest.mark.parametrize(
    "idnumber",
    [
        "2026_3X004",  # venture-style id
        "99992025-100",  # moodle-style id
        "26",
        "",
        None,
        "20263X09920012",  # 14 characters
        "20263X099200",  # 12 characters
        "20263x0992001",  # lower-case letter in the timetable code
        "2026-3X0992001",  # symbol in the middle (14 characters would also fail)
        "A0263X0992001",  # year part is not digits
        "20263X099200A",  # last four are not digits
        "２０２６3X0992001",  # full-width digits are not the observed shape
    ],
)
def test_idnumbers_that_are_not_the_beef_shape_have_no_term(idnumber):
    result = effective_term(course(idnumber=idnumber))
    assert (result.academic_year, result.term, result.term_estimated) == (None, None, False)


def test_a_course_with_a_term_is_not_estimated_and_ignores_the_idnumber():
    result = effective_term(course(academic_year=2025, term="前期", idnumber="20263X0992001"))
    assert (result.academic_year, result.term, result.term_estimated) == (2025, "前期", False)
    assert result.to_dict() == {"academic_year": 2025, "term": "前期", "term_estimated": False}


def test_the_stored_year_wins_when_only_the_term_comes_from_the_idnumber():
    result = effective_term(course(academic_year=2025, idnumber="20263X0992001"))
    assert (result.academic_year, result.term, result.term_estimated) == (2025, "後期", True)


def test_a_blank_term_counts_as_missing():
    result = effective_term(course(term="  ", idnumber="20263X0992001"))
    assert (result.term, result.term_estimated) == ("後期", True)


def test_stored_year_without_any_term_keeps_the_year():
    result = effective_term(course(academic_year=2024, idnumber="2026_3X004"))
    assert (result.academic_year, result.term, result.term_estimated) == (2024, None, False)


def test_a_sqlite_row_works_like_a_dict():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE courses (idnumber TEXT, academic_year INTEGER, term TEXT)")
    conn.execute("INSERT INTO courses VALUES ('20263X0996001', NULL, NULL)")
    conn.execute("INSERT INTO courses VALUES ('20263X0996001', 2026, '後期')")
    estimated, stated = conn.execute("SELECT * FROM courses ORDER BY rowid").fetchall()
    assert effective_term(estimated).to_dict() == {
        "academic_year": 2026,
        "term": "第4クォーター",
        "term_estimated": True,
    }
    assert effective_term(stated).to_dict() == {
        "academic_year": 2026,
        "term": "後期",
        "term_estimated": False,
    }


def test_a_row_without_the_columns_is_unknown_rather_than_an_error():
    assert effective_term({}).term is None
