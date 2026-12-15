import asyncio
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from uribo_mcp.config import load_settings
from uribo_mcp.db import database
from uribo_mcp.models import AttachmentRecord, CourseRecord, ItemRecord
from uribo_mcp.repository import Repository
from uribo_mcp.server import (
    build_server,
    tool_get_deadlines,
    tool_get_today,
    tool_search_items,
)

EXPECTED_TOOLS = {
    "get_today",
    "get_deadlines",
    "search_items",
    "mark_done",
    "get_unread",
    "get_notes",
    "get_news",
    "get_item",
    "get_week",
    "get_course",
    "get_source_health",
    "list_courses",
    "get_syllabus",
    "list_course_content",
    "get_course_content",
    "search_course_content",
    "read_document",
    "get_changes",
    "get_notifications",
    "acknowledge_notifications",
    "build_study_context",
    "export_materials",
    "start_refresh",
    "get_refresh_status",
}


def test_server_registers_legacy_and_new_tools(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    server = build_server(settings)
    tools = asyncio.run(server.list_tools())
    assert {tool.name for tool in tools} == EXPECTED_TOOLS
    annotations = {tool.name: tool.annotations for tool in tools}
    assert annotations["read_document"].readOnlyHint
    assert annotations["mark_done"].destructiveHint is False
    assert annotations["start_refresh"].openWorldHint


def test_legacy_tool_logic_uses_unified_database(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    with database(settings.paths.db_path) as connection:
        connection.execute(
            """INSERT INTO items
               (source,source_id,category,title,deadline,importance,
                first_seen_at,last_seen_at,updated_at)
               VALUES ('beef','assignment/C1/1','assignment','課題1',
                       '2026-08-01T10:00:00','action_required',
                       datetime('now'),datetime('now'),datetime('now'))"""
        )
        connection.execute(
            """INSERT INTO timetable(day_of_week,period,course_name,room,idnumber)
               VALUES (1,1,'解析学','A101','C1')"""
        )
        connection.commit()
    assert tool_search_items(settings, query="課題")["count"] == 1
    assert tool_get_deadlines(
        settings, date_from="2026-08-01", date_to="2026-08-01"
    )["count"] == 1
    today = tool_get_today(settings)
    assert "timetable" in today and "actions" in today


def test_get_today_and_get_week_add_class_changes(tmp_path: Path) -> None:
    from datetime import datetime

    from uribo_mcp.server import JST, tool_get_week

    settings = load_settings(root=tmp_path)
    with database(settings.paths.db_path) as connection:
        connection.execute(
            """INSERT INTO timetable(day_of_week,period,course_name,room,idnumber)
               VALUES (3,2,'科目X',NULL,'20263X9992001')"""
        )
        connection.executemany(
            """INSERT INTO class_sessions(date,period,course_code,status,room,course_name)
               VALUES (?,?,?,?,?,?)""",
            [
                ("2026-12-16", 2, "3X999", "kyoshitsu", "教室A", "科目X"),
                ("2026-12-17", 1, "3X101", "kaiko", "教室B", "科目A"),
            ],
        )
        connection.commit()
    now = datetime(2026, 12, 16, 9, 0, tzinfo=JST)
    today = tool_get_today(settings, now=now)
    assert today["timetable"][0]["room"] == "教室A"
    assert today["timetable"][0]["status"] == "kyoshitsu"
    assert [c["status_label"] for c in today["class_changes"]] == ["教室変更"]
    week = tool_get_week(settings, now=now)
    assert week["grid"][1]["cells"][2]["state"] == "kyoshitsu"
    assert [c["course_code"] for c in week["class_changes"]] == ["3X999"]  # kaiko is not a change
    # A week without Uribo-net data keeps the old shape with an empty list.
    empty = tool_get_week(settings, now=datetime(2027, 1, 13, 9, 0, tzinfo=JST))
    assert empty["class_changes"] == [] and empty["grid"][1]["cells"][2]["state"] == ""


READ_ONLY_CALLS: dict[str, dict[str, object]] = {
    "get_today": {},
    "get_deadlines": {"days_ahead": 30},
    "search_items": {"query": "課題"},
    "get_unread": {},
    "get_notes": {},
    "get_news": {},
    "get_item": {"item_id": 1},
    "get_week": {},
    "get_course": {"course_name": "解析学"},
    "get_source_health": {},
    "list_courses": {},
    "get_syllabus": {"course": "解析学"},
    "list_course_content": {"course": "解析学"},
    "get_course_content": {"item_id": 1},
    "search_course_content": {"query": "課題"},
    "read_document": {"attachment_id": 1},
    "get_changes": {},
    "get_notifications": {},
    "build_study_context": {"course": "解析学", "query": "課題"},
    "get_refresh_status": {},
}


def test_read_only_tools_do_not_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_settings(root=tmp_path)
    with database(settings.paths.db_path) as connection:
        repository = Repository(connection)
        course = repository.upsert_course(
            CourseRecord(source="beef", idnumber="C1", course_name="解析学")
        )
        item = repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="assignment/C1/1",
                category="assignment",
                title="課題1",
                body="課題の説明",
                course_name="解析学",
                course_id=course.id,
                deadline="2026-08-01T10:00:00",
            )
        )
        attachment = repository.upsert_attachment(
            AttachmentRecord(
                stable_key="file/1", file_name="notes.txt", item_id=item.id, course_id=course.id
            )
        )
        repository.replace_document_text(
            attachment.id,
            [{"page_number": 1, "text": "課題の本文", "extraction_method": "native"}],
            [{"chunk_index": 0, "page_start": 1, "page_end": 1, "text": "課題の本文"}],
            status="ok",
            method="native",
        )
        connection.execute(
            "INSERT INTO timetable(day_of_week,period,course_name,room,idnumber) "
            "VALUES (1,1,'解析学','A101','C1')"
        )
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert set(READ_ONLY_CALLS) <= EXPECTED_TOOLS
    server = build_server(settings)
    wal = settings.paths.db_path.with_name(settings.paths.db_path.name + "-wal")
    wal_before = wal.stat().st_size if wal.exists() else 0

    opened: list[tuple[str, bool]] = []
    current: list[str] = []

    @contextmanager
    def spy(path: Path, *, readonly: bool = False):
        opened.append((current[-1], readonly))
        with database(path, readonly=readonly) as conn:
            assert conn.execute("PRAGMA query_only").fetchone()[0] == int(readonly)
            yield conn

    monkeypatch.setattr("uribo_mcp.server.database", spy)
    monkeypatch.setattr("uribo_mcp.sync.database", spy)

    async def run() -> None:
        for name, arguments in READ_ONLY_CALLS.items():
            current.append(name)
            await server.call_tool(name, arguments)

    asyncio.run(run())
    assert {name for name, _ in opened} == set(READ_ONLY_CALLS)
    assert all(readonly for _, readonly in opened), opened
    assert (wal.stat().st_size if wal.exists() else 0) == wal_before


def _seed_long_document(settings) -> None:
    with database(settings.paths.db_path) as connection:
        repository = Repository(connection)
        course = repository.upsert_course(
            CourseRecord(source="beef", idnumber="C1", course_name="数値解析")
        )
        item = repository.upsert_item(
            ItemRecord(
                source="beef",
                source_id="material/C1/1",
                category="material",
                title="第3回 誤差",
                course_name="数値解析",
                course_id=course.id,
                metadata={"attachment_manifest": [{"file_name": "a.pdf"}]},
            )
        )
        attachment = repository.upsert_attachment(
            AttachmentRecord(
                stable_key="file/1", file_name="a.pdf", item_id=item.id, course_id=course.id
            )
        )
        text = ("前" * 400) + "丸め誤差と打ち切り誤差" + ("後" * 400)
        repository.replace_document_text(
            attachment.id,
            [{"page_number": 1, "text": text, "extraction_method": "native"}],
            [{"chunk_index": 0, "page_start": 1, "page_end": 1, "text": text}],
            status="ok",
            method="native",
        )


def test_real_stdio_handshake_lists_tools(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed_long_document(settings)

    async def run() -> None:
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "uribo_mcp", "--root", str(tmp_path), "serve"],
            env=os.environ.copy(),
        )
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert {tool.name for tool in tools.tools} == EXPECTED_TOOLS
                schemas = {tool.name: tool.inputSchema["properties"] for tool in tools.tools}
                assert schemas["search_course_content"]["include_text"]["default"] is True
                assert schemas["list_course_content"]["fields"]["default"] == "full"
                assert schemas["list_courses"]["fields"]["default"] == "full"

                slim = await session.call_tool(
                    "search_course_content", {"query": "誤差 打ち切り", "limit": 5, "include_text": False}
                )
                assert slim.structuredContent is not None
                payload = slim.structuredContent
                assert payload["match_mode"] == "all"
                assert payload["tokens"] == ["誤差", "打ち切り"]
                assert payload["tokens_unmatched"] == []
                document = payload["results"][0]
                assert document["result_type"] == "document"
                assert "text" not in document
                assert "誤差" in document["snippet"]
                assert document["text_chars"] == 811
                assert document["tokens_matched"] == ["誤差", "打ち切り"]

                full = await session.call_tool(
                    "search_course_content",
                    {"query": "誤差", "limit": 5},
                )
                assert len(full.structuredContent["results"][0]["text"]) == 811

                any_mode = await session.call_tool(
                    "search_course_content", {"query": "誤差 隤週", "limit": 5}
                )
                assert any_mode.structuredContent["match_mode"] == "any"
                assert any_mode.structuredContent["tokens_unmatched"] == ["隤週"]

                summary = await session.call_tool(
                    "list_course_content", {"course": "数値解析", "limit": 10, "fields": "summary"}
                )
                item = summary.structuredContent["items"][0]
                assert "metadata" not in item and "content_hash" not in item
                assert item["attachment_count"] == 1
                full_items = await session.call_tool(
                    "list_course_content",
                    {"course": "数値解析", "limit": 10},
                )
                assert "metadata" in full_items.structuredContent["items"][0]

                courses = await session.call_tool("list_courses", {"fields": "summary"})
                course = courses.structuredContent["courses"][0]
                assert set(course) == {
                    "id",
                    "source",
                    "idnumber",
                    "course_code",
                    "course_name",
                    "academic_year",
                    "term",
                    "schedule_text",
                    "available",
                }
                full_courses = await session.call_tool("list_courses", {})
                assert "instructors" in full_courses.structuredContent["courses"][0]

                context = await session.call_tool(
                    "build_study_context", {"course": "数値解析", "query": "誤差"}
                )
                evidence = context.structuredContent["evidence"][0]
                assert len(evidence["text"]) == 811
                assert context.structuredContent["match_mode"] == "all"

    asyncio.run(run())


def test_mcp_search_1001_unique_tokens(tmp_path):
    settings = load_settings(root=tmp_path)
    _seed_long_document(settings)
    tokens = [f"q{index:04d}" for index in range(1000)] + ["誤差"]
    server = build_server(settings)

    async def call():
        response = await server.call_tool("search_course_content", {"query": " ".join(tokens)})
        return response[1]

    result = asyncio.run(call())
    assert result["tokens"] == tokens
    assert result["match_mode"] == "any"
    assert result["tokens_unmatched"] == tokens[:-1]
    assert result["results"]
    assert all(hit["tokens_matched"] == ["誤差"] for hit in result["results"])


# ------------------------------------------------------------------- syllabus (F-9)
def _seed_syllabus_course(settings, **course) -> None:
    """A BEEF+ course for year 2026 / code 3X999, plus its registered-course row."""
    with database(settings.paths.db_path) as connection:
        Repository(connection).upsert_course(
            CourseRecord(
                source="beef",
                idnumber=course.pop("idnumber", "20263X9992001"),
                course_name=course.pop("course_name", "科目X"),
                course_code=course.pop("course_code", "3X999"),
                academic_year=course.pop("academic_year", 2026),
                **course,
            )
        )
        connection.execute(
            "INSERT INTO registered_courses(academic_year, shozoku_code, course_code, course_name) "
            "VALUES (2026, '15', '3X999', '科目X')"
        )
        connection.commit()


def _put_syllabus(settings, *, shozoku="15", status=200, fields=None, instructors=None, code="3X999") -> None:
    stored = {"fields": fields or {}, "instructors": instructors or []}
    with database(settings.paths.db_path) as connection:
        connection.execute(
            "INSERT INTO syllabi(academic_year, shozoku_code, course_code, url, http_status, "
            "fetched_at, last_updated, fields_json) VALUES (2026, ?, ?, ?, ?, '2026-12-16T00:00:00Z', ?, ?)",
            (
                shozoku,
                code,
                f"https://example.invalid/{shozoku}/{code}.html",
                status,
                "2026-01-01" if status == 200 else None,
                json.dumps(stored, ensure_ascii=False),
            ),
        )
        connection.commit()


def _call(settings, name: str, arguments: dict[str, object]) -> dict:
    server = build_server(settings)

    async def run():
        return (await server.call_tool(name, arguments))[1]

    return asyncio.run(run())


SYLLABUS_FIELDS = {
    "単位数": "2.0",
    "曜日・時限等": "木3 (対面)",
    "開講区分": "後期",
    "授業のテーマ": "テーマ本文",
}


def test_get_syllabus_returns_the_stored_page_for_a_name_an_id_or_a_code(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed_syllabus_course(settings)
    _put_syllabus(
        settings,
        fields=SYLLABUS_FIELDS,
        instructors=[{"name": "教員A", "affiliation": "研究科B"}],
    )
    for query in ("科目X", "3X999", "1"):
        result = _call(settings, "get_syllabus", {"course": query})
        assert result["found"] is True and result["course"]["course_name"] == "科目X"
        syllabus = result["syllabus"]
        assert syllabus["url"].endswith("/15/3X999.html")
        assert syllabus["last_updated"] == "2026-01-01"
        assert syllabus["fields"] == SYLLABUS_FIELDS
        assert syllabus["instructors"] == [{"name": "教員A", "affiliation": "研究科B"}]
        assert syllabus["truncated"] is False


def test_get_syllabus_without_a_stored_page_or_course(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed_syllabus_course(settings)
    assert _call(settings, "get_syllabus", {"course": "科目X"})["syllabus"] is None
    assert _call(settings, "get_syllabus", {"course": "存在しない科目"}) == {
        "found": False,
        "query": "存在しない科目",
    }


def test_get_syllabus_keeps_a_recorded_404_visible(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed_syllabus_course(settings)
    _put_syllabus(settings, status=404)
    syllabus = _call(settings, "get_syllabus", {"course": "科目X"})["syllabus"]
    assert (syllabus["http_status"], syllabus["fields"], syllabus["last_updated"]) == (404, {}, None)


def test_get_syllabus_finds_a_registered_course_that_has_no_beef_row(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    with database(settings.paths.db_path) as connection:
        connection.execute(
            "INSERT INTO registered_courses(academic_year, shozoku_code, course_code, course_name) "
            "VALUES (2026, '15', '3X999', '科目X')"
        )
        connection.commit()
    _put_syllabus(settings, fields=SYLLABUS_FIELDS)
    result = _call(settings, "get_syllabus", {"course": "3x999"})
    assert result["found"] is True and result["course"]["source"] == "uribo"
    assert result["syllabus"]["fields"]["単位数"] == "2.0"


def test_get_syllabus_cuts_fields_at_max_text_chars(tmp_path: Path) -> None:
    from dataclasses import replace

    from uribo_mcp.config import McpSettings

    settings = replace(load_settings(root=tmp_path), mcp=McpSettings(max_text_chars=12))
    _seed_syllabus_course(settings)
    _put_syllabus(settings, fields={"概要": "あ" * 10, "計画": "い" * 10, "評価": "う" * 10})
    syllabus = _call(settings, "get_syllabus", {"course": "科目X"})["syllabus"]
    assert syllabus["fields"] == {"概要": "あ" * 10, "計画": "い" * 2}
    assert syllabus["truncated"] is True


def test_list_courses_syllabus_gives_the_term_and_the_link(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed_syllabus_course(settings)
    _put_syllabus(settings, fields=SYLLABUS_FIELDS)
    course = _call(settings, "list_courses", {})["courses"][0]
    assert course["term"] == "後期" and course["term_estimated"] is False  # read from the page
    assert course["academic_year"] == 2026
    assert course["shozoku_code"] == "15"
    assert course["syllabus"] == {
        "url": "https://example.invalid/15/3X999.html",
        "http_status": 200,
        "last_updated": "2026-01-01",
    }
    with database(settings.paths.db_path, readonly=True) as connection:  # joined at read time only
        assert connection.execute("SELECT term FROM courses").fetchone()[0] is None


def test_list_courses_syllabus_without_a_page_falls_back_to_the_idnumber(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed_syllabus_course(settings)  # idnumber 20263X9992001 says 後期, but only as a guess
    course = _call(settings, "list_courses", {})["courses"][0]
    assert (course["term"], course["term_estimated"]) == ("後期", True)
    assert course["syllabus"] is None
    assert course["shozoku_code"] == "15"  # known from the registered-course list


def test_list_courses_syllabus_prefers_the_course_own_term_and_a_fetched_page(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed_syllabus_course(settings, term="前期")
    _put_syllabus(settings, shozoku="09", status=404)
    _put_syllabus(settings, shozoku="20", fields=SYLLABUS_FIELDS)
    courses = _call(settings, "list_courses", {})["courses"]
    assert len(courses) == 1  # two syllabus rows do not duplicate the course
    assert (courses[0]["term"], courses[0]["term_estimated"]) == ("前期", False)
    assert courses[0]["syllabus"]["http_status"] == 200 and courses[0]["shozoku_code"] == "20"


def test_list_courses_syllabus_summary_keeps_its_columns(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    _seed_syllabus_course(settings)
    _put_syllabus(settings, fields=SYLLABUS_FIELDS)
    course = _call(settings, "list_courses", {"fields": "summary"})["courses"][0]
    assert set(course) == {
        "id", "source", "idnumber", "course_code", "course_name",
        "academic_year", "term", "schedule_text", "available",
    }  # fmt: skip
    assert course["term"] is None
