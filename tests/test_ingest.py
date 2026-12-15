import io
import zipfile
from pathlib import Path

import pytest

from uribo_mcp.config import load_settings
from uribo_mcp.course.client import DownloadedFile
from uribo_mcp.db import database
from uribo_mcp.ingest import CourseIngestor
from uribo_mcp.repository import Repository

COURSE_HTML = """
<h1 class="course-title">解析学</h1>
<article class="contents-material" data-module="material" data-content-id="1">
  <a class="material-title" href="/lms/course/material?idnumber=C1&materialId=1">
    講義資料
  </a>
  <a href="/lms/course/download?id=1" download>notes.txt</a>
</article>
<article class="contents-item" data-module="test" data-content-id="2">
  <a href="/lms/course/test/start?idnumber=C1&testId=2">小テスト</a>
  <span>期限：2026/08/01 10:00 未受験</span>
</article>
"""


class FakeClient:
    base_url = "https://beefplus.center.kobe-u.ac.jp"

    def __init__(self) -> None:
        self.detail_calls = 0
        self.download_calls = 0

    def fetch_course(self, idnumber: str) -> str:
        return COURSE_HTML

    def fetch_assignment_detail(self, url: str) -> str:
        self.detail_calls += 1
        raise AssertionError("test metadata URL must never be opened")

    def fetch_announcement_detail(self, **kwargs) -> str:
        self.detail_calls += 1
        raise AssertionError("test metadata URL must never be opened")

    def download_attachment(
        self, attachment, *, destination_dir: Path, max_bytes: int
    ):
        self.download_calls += 1
        destination_dir.mkdir(parents=True, exist_ok=True)
        path = destination_dir / "notes.txt"
        path.write_text("解析学の教材本文", encoding="utf-8")
        return DownloadedFile(
            path=path,
            file_name="notes.txt",
            media_type="text/plain",
            size_bytes=path.stat().st_size,
            response_url="https://beefplus.center.kobe-u.ac.jp/lms/course/download?id=1",
        )


def test_course_ingestor_extracts_documents_but_never_opens_tests(
    tmp_path: Path,
) -> None:
    settings = load_settings(root=tmp_path)
    client = FakeClient()
    with database(settings.paths.db_path) as connection:
        result = CourseIngestor(
            settings=settings,
            repository=Repository(connection),
            client=client,
            pause=lambda: None,
        ).sync_course(idnumber="C1")
        assert result["items_created"] == 2
        assert result["attachments_downloaded"] == 1
        assert client.detail_calls == 0
        test = connection.execute(
            "SELECT body,metadata_json FROM items WHERE category='test'"
        ).fetchone()
        assert test["body"] is None
        assert "metadata_only" in test["metadata_json"]
        assert connection.execute("SELECT COUNT(*) FROM document_chunks").fetchone()[0] == 1


def test_course_ingestor_reuses_unchanged_cached_attachment(
    tmp_path: Path,
) -> None:
    settings = load_settings(root=tmp_path)
    client = FakeClient()
    pauses: list[None] = []
    with database(settings.paths.db_path) as connection:
        ingestor = CourseIngestor(
            settings=settings,
            repository=Repository(connection),
            client=client,
            pause=lambda: pauses.append(None),
        )
        first = ingestor.sync_course(idnumber="C1")
        local_path = Path(
            connection.execute(
                "SELECT local_path FROM attachments WHERE available=1"
            ).fetchone()["local_path"]
        )
        first_mtime = local_path.stat().st_mtime_ns

        second = ingestor.sync_course(idnumber="C1")

        assert first["attachments_downloaded"] == 1
        assert first["attachments_reused"] == 0
        assert second["attachments_downloaded"] == 0
        assert second["attachments_reused"] == 1
        assert client.download_calls == 1
        assert len(pauses) == 1
        assert local_path.stat().st_mtime_ns == first_mtime

        attachment = connection.execute(
            "SELECT stable_key,item_id,course_id FROM attachments WHERE available=1"
        ).fetchone()
        changed = ingestor.sync_item_attachments(
            item_id=attachment["item_id"],
            course_id=attachment["course_id"],
            idnumber="C1",
            attachments=[
                {
                    "stable_id": attachment["stable_key"],
                    "name": "notes.txt",
                    "object_name": "new/immutable/object-id",
                }
            ],
        )
        assert changed["downloaded"] == 1
        assert changed["reused"] == 0
        assert client.download_calls == 2


def test_course_ingestor_keeps_known_name_when_page_title_is_idnumber(
    tmp_path: Path,
) -> None:
    settings = load_settings(root=tmp_path)
    client = FakeClient()
    client.fetch_course = lambda idnumber: COURSE_HTML.replace(
        '<h1 class="course-title">解析学</h1>',
        '<h1 class="course-title">C1</h1>',
    )
    with database(settings.paths.db_path) as connection:
        CourseIngestor(
            settings=settings,
            repository=Repository(connection),
            client=client,
            pause=lambda: None,
        ).sync_course(idnumber="C1", known_name="解析学")
        course = connection.execute(
            "SELECT course_name FROM courses WHERE idnumber='C1'"
        ).fetchone()
        assert course["course_name"] == "解析学"


class NoDeadlineTestClient(FakeClient):
    def fetch_course(self, idnumber: str) -> str:
        return """
<h1 class="course-title">解析学</h1>
<article class="contents-item" data-module="test" data-content-id="5">
  <a href="/lms/course/test/start?idnumber=C1&testId=5">小テスト2</a>
</article>
"""


def test_task_list_deadline_fills_course_content_without_one(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    with database(settings.paths.db_path) as connection:
        CourseIngestor(
            settings=settings,
            repository=Repository(connection),
            client=NoDeadlineTestClient(),
            pause=lambda: None,
        ).sync_course(
            idnumber="C1",
            known_deadlines={"test/C1/5": "2026-12-18T23:59:00"},
        )
        row = connection.execute(
            "SELECT deadline FROM items WHERE source_id='test/C1/5'"
        ).fetchone()
        assert row["deadline"] == "2026-12-18T23:59:00"


class AssignmentClient(FakeClient):
    def __init__(self) -> None:
        super().__init__()
        self.end = "2026/11/24 10:40"
        self.status = "未提出"

    def fetch_course(self, idnumber: str) -> str:
        return f"""
<h1 class="course-title">解析学</h1>
<div class="course-result-list contents-display-flex sortReportBlock clearfix">
  <a class="course-view-report-name reportTitle" href="/lms/course/report/submission?idnumber=C1&amp;reportId=7">自習シート</a>
  <div class="course-view-report-time-start timeStart">2026/11/17 11:40</div>
  <div class="course-view-report-time-end timeEnd">{self.end}</div>
  <div class="course-view-report-status submitStatus"><label>{self.status}</label></div>
</div>
"""

    def fetch_assignment_detail(self, url: str) -> str:
        self.detail_calls += 1
        return "<div id='contents'><h2 class='contents-title'>自習シート</h2><div class='body'>問題1</div></div>"


def test_unchanged_course_rows_do_not_reopen_detail_pages(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    client = AssignmentClient()
    with database(settings.paths.db_path) as connection:
        ingestor = CourseIngestor(
            settings=settings,
            repository=Repository(connection),
            client=client,
            pause=lambda: None,
        )
        first = ingestor.sync_course(idnumber="C1", skip_unchanged_details=True)
        assert (first["details_fetched"], client.detail_calls) == (1, 1)

        second = ingestor.sync_course(idnumber="C1", skip_unchanged_details=True)
        assert (second["details_skipped"], client.detail_calls) == (1, 1)
        row = connection.execute(
            "SELECT body,deadline,available FROM items WHERE source_id='assignment/C1/7'"
        ).fetchone()
        assert row["body"] == "問題1"
        assert row["deadline"] == "2026-11-24T10:40"
        assert row["available"] == 1

        client.status = "期限内提出"
        third = ingestor.sync_course(idnumber="C1", skip_unchanged_details=True)
        assert (third["details_fetched"], client.detail_calls) == (1, 2)

        full = ingestor.sync_course(idnumber="C1", skip_unchanged_details=False)
        assert (full["details_fetched"], client.detail_calls) == (1, 3)


def test_full_detail_pass_is_due_once_per_interval(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    from uribo_mcp import sync as sync_module

    settings = load_settings(root=tmp_path)
    with database(settings.paths.db_path) as connection:
        assert sync_module._beef_full_detail_due(connection)
        sync_module._set_preference(
            connection, sync_module.BEEF_FULL_DETAIL_KEY, datetime.now(UTC).isoformat()
        )
        assert not sync_module._beef_full_detail_due(connection)
        old = datetime.now(UTC) - timedelta(hours=sync_module.BEEF_FULL_DETAIL_HOURS + 1)
        sync_module._set_preference(
            connection, sync_module.BEEF_FULL_DETAIL_KEY, old.isoformat()
        )
        assert sync_module._beef_full_detail_due(connection)


class UrlLessAssignmentClient(FakeClient):
    def fetch_course(self, idnumber: str) -> str:
        return """
<h1 class="course-title">解析学</h1>
<article class="contents-item" data-module="report" data-content-id="9">
  <span class="report-title">課題.pdf</span>
</article>
"""


def test_rows_without_a_request_do_not_pause(tmp_path: Path) -> None:
    settings = load_settings(root=tmp_path)
    pauses = []
    with database(settings.paths.db_path) as connection:
        result = CourseIngestor(
            settings=settings,
            repository=Repository(connection),
            client=UrlLessAssignmentClient(),
            pause=lambda: pauses.append(1),
        ).sync_course(idnumber="C1", skip_unchanged_details=True)
    assert result["details_fetched"] == 0
    assert pauses == []


class NamedFileClient(FakeClient):
    """Serves one material whose attachment has the given name and bytes."""

    def __init__(self, name: str, data: bytes) -> None:
        super().__init__()
        self.name = name
        self.data = data

    def fetch_course(self, idnumber: str) -> str:
        return f"""
<h1 class="course-title">演習</h1>
<article class="contents-material" data-module="material" data-content-id="1">
  <a class="material-title" href="/lms/course/material?idnumber=C1&materialId=1">配布</a>
  <a href="/lms/course/download?id=1" download>{self.name}</a>
</article>"""

    def download_attachment(self, attachment, *, destination_dir: Path, max_bytes: int):
        self.download_calls += 1
        destination_dir.mkdir(parents=True, exist_ok=True)
        path = destination_dir / self.name
        path.write_bytes(self.data)
        return DownloadedFile(
            path=path, file_name=self.name, media_type=None,
            size_bytes=path.stat().st_size,
            response_url="https://beefplus.center.kobe-u.ac.jp/lms/course/download?id=1",
        )


def _ingestor(settings, connection, client):
    return CourseIngestor(
        settings=settings, repository=Repository(connection), client=client,
        pause=lambda: None,
    )


def test_cached_unsupported_source_file_is_reread_without_download(
    tmp_path: Path,
) -> None:
    """Regression for #17: files cached before source files became readable."""
    settings = load_settings(root=tmp_path)
    client = NamedFileClient("field.py", b"def mul(x, y): return x * y\n")
    with database(settings.paths.db_path) as connection:
        ingestor = _ingestor(settings, connection, client)
        ingestor.sync_course(idnumber="C1")
        # Recreate the state an older version left behind.
        connection.execute("DELETE FROM document_chunks")
        connection.execute("DELETE FROM document_pages")
        connection.execute(
            "UPDATE attachments SET extract_status='unsupported', "
            "error_message='unsupported extension: .py'"
        )
        connection.commit()

        second = ingestor.sync_course(idnumber="C1")

        assert client.download_calls == 1
        assert second["attachments_downloaded"] == 0
        assert second["attachments_reused"] == 1
        row = connection.execute(
            "SELECT extract_status,error_message,updated_at FROM attachments"
        ).fetchone()
        assert row["extract_status"] == "ok" and row["error_message"] is None
        chunk = connection.execute("SELECT text FROM document_chunks").fetchone()
        assert "def mul(x, y)" in chunk["text"]

        ingestor.sync_course(idnumber="C1")
        again = connection.execute("SELECT updated_at FROM attachments").fetchone()
        assert again["updated_at"] == row["updated_at"]
        assert client.download_calls == 1


def test_cached_unreadable_file_is_left_alone(tmp_path: Path, monkeypatch) -> None:
    import uribo_mcp.ingest as ingest_module

    settings = load_settings(root=tmp_path)
    client = NamedFileClient("tool.bin", b"\x00\x01\x02")
    with database(settings.paths.db_path) as connection:
        ingestor = _ingestor(settings, connection, client)
        first = ingestor.sync_course(idnumber="C1")
        assert first["attachments_downloaded"] == 1
        before = dict(connection.execute("SELECT * FROM attachments").fetchone())
        assert before["extract_status"] == "unsupported"

        reads: list[Path] = []
        monkeypatch.setattr(
            ingest_module, "extract_document", lambda path, **kw: reads.append(path)
        )
        second = ingestor.sync_course(idnumber="C1")
        assert second["attachments_reused"] == 1
        assert reads == []
        after = dict(connection.execute("SELECT * FROM attachments").fetchone())
        assert {k: v for k, v in after.items() if k != "last_seen_at"} == {
            k: v for k, v in before.items() if k != "last_seen_at"
        }


def _rows(connection) -> list[dict]:
    return [
        {k: v for k, v in dict(row).items() if k != "last_seen_at"}
        for row in connection.execute("SELECT * FROM attachments")
    ]


def test_readable_cached_file_is_not_read_again(tmp_path: Path, monkeypatch) -> None:
    import uribo_mcp.ingest as ingest_module

    settings = load_settings(root=tmp_path)
    client = NamedFileClient("field.py", b"x = 1\n")
    with database(settings.paths.db_path) as connection:
        ingestor = _ingestor(settings, connection, client)
        ingestor.sync_course(idnumber="C1")
        before = _rows(connection)
        assert before[0]["extract_status"] == "ok"

        reads: list[Path] = []
        monkeypatch.setattr(
            ingest_module, "extract_document", lambda path, **kw: reads.append(path)
        )
        assert ingestor.sync_course(idnumber="C1")["attachments_reused"] == 1
        assert reads == []
        assert _rows(connection) == before

        # A file that failed for another reason is not this path's business.
        connection.execute("UPDATE attachments SET extract_status='error'")
        connection.commit()
        ingestor.sync_course(idnumber="C1")
        assert reads == []


def test_failed_reread_keeps_the_row_and_the_sync(tmp_path: Path, monkeypatch) -> None:
    import uribo_mcp.ingest as ingest_module
    from uribo_mcp.documents import DocumentResult

    settings = load_settings(root=tmp_path)
    client = NamedFileClient("field.py", b"x = 1\n")
    with database(settings.paths.db_path) as connection:
        ingestor = _ingestor(settings, connection, client)
        ingestor.sync_course(idnumber="C1")
        connection.execute("DELETE FROM document_chunks")
        connection.execute(
            "UPDATE attachments SET extract_status='unsupported', "
            "error_message='unsupported extension: .py'"
        )
        connection.commit()
        before = _rows(connection)

        def not_ok(path, **kwargs):
            return DocumentResult("error", "0" * 64, None, error="size_limit_exceeded")

        def broken(path, **kwargs):
            raise OSError("disk went away")

        for stand_in in (not_ok, broken):
            monkeypatch.setattr(ingest_module, "extract_document", stand_in)
            result = ingestor.sync_course(idnumber="C1")
            assert result["attachments_reused"] == 1, stand_in.__name__
            assert result["attachments_failed"] == 0, stand_in.__name__
            assert _rows(connection) == before, stand_in.__name__
        assert client.download_calls == 1


def _xlsx_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", "<sst xmlns='x'><si><t>セル値</t></si></sst>")
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            "<worksheet xmlns='x'><sheetData><row><c t='s'><v>0</v></c></row></sheetData></worksheet>",
        )
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("office_documents", "expected"),
    [(False, "unsupported"), (True, "ok")],
)
def test_office_document_extraction_follows_the_feature_setting(
    tmp_path: Path, office_documents: bool, expected: str
) -> None:
    """Issue #22 (あわせて): features.office_documents must gate .docx/.pptx/.xlsx."""
    (tmp_path / "config.local.toml").write_text(
        f"[features]\noffice_documents = {str(office_documents).lower()}\n",
        encoding="utf-8",
    )
    settings = load_settings(root=tmp_path)
    assert settings.features.office_documents is office_documents
    client = NamedFileClient("sheet.xlsx", _xlsx_bytes())
    with database(settings.paths.db_path) as connection:
        ingestor = _ingestor(settings, connection, client)
        result = ingestor.sync_course(idnumber="C1")
        row = connection.execute(
            "SELECT extract_status,error_message FROM attachments"
        ).fetchone()
        chunks = connection.execute("SELECT text FROM document_chunks").fetchall()
    assert result["attachments_downloaded"] == 1
    assert row["extract_status"] == expected
    if office_documents:
        assert any("セル値" in chunk["text"] for chunk in chunks)
    else:
        assert "office_documents" in (row["error_message"] or "")
        assert chunks == []
