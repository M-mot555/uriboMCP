import json
import zipfile
from pathlib import Path

from uribo_mcp.documents import (
    DocumentLimits,
    OcrBackend,
    extract_document,
    reads_without_ocr,
    sha256_file,
)


class StubOcr(OcrBackend):
    def image_to_text(self, image_path: Path, *, language: str = "jpn+eng") -> str:
        return "画像の文字"


def test_text_is_hashed_chunked_and_bounded(tmp_path):
    path = tmp_path / "lecture.txt"
    path.write_text("alpha beta gamma delta", encoding="utf-8")
    result = extract_document(path, limits=DocumentLimits(chunk_chars=10))
    assert result.status == "ok"
    assert result.sha256 == sha256_file(path)
    assert result.pages[0].text == "alpha beta gamma delta"
    assert result.chunks


def test_size_limit_and_unknown_extension_are_explicit(tmp_path):
    too_large = tmp_path / "large.txt"
    too_large.write_text("12345", encoding="utf-8")
    assert "size_limit_exceeded" in extract_document(too_large, limits=DocumentLimits(max_bytes=2)).error
    unknown = tmp_path / "archive.bin"
    unknown.write_bytes(b"x")
    assert extract_document(unknown).status == "unsupported"


def test_images_require_or_use_an_injected_ocr_backend(tmp_path):
    image = tmp_path / "page.png"
    image.write_bytes(b"not a real image; stub does not inspect it")
    assert extract_document(image).status == "unsupported"
    result = extract_document(image, ocr_backend=StubOcr())
    assert result.status == "ok"
    assert result.pages[0].source == "ocr"
    assert result.pages[0].text == "画像の文字"


def test_office_open_xml_fallbacks_extract_document_slide_and_sheet_text(tmp_path):
    docx = tmp_path / "lecture.docx"
    with zipfile.ZipFile(docx, "w") as archive:
        archive.writestr("word/document.xml", "<w:document xmlns:w='w'><w:body><w:p><w:t>文書本文</w:t></w:p></w:body></w:document>")
    pptx = tmp_path / "slides.pptx"
    with zipfile.ZipFile(pptx, "w") as archive:
        archive.writestr("ppt/slides/slide1.xml", "<p:sld xmlns:p='p'><p:t>スライド本文</p:t></p:sld>")
    xlsx = tmp_path / "sheet.xlsx"
    with zipfile.ZipFile(xlsx, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", "<sst xmlns='x'><si><t>セル値</t></si></sst>")
        archive.writestr("xl/worksheets/sheet1.xml", "<worksheet xmlns='x'><sheetData><row><c t='s'><v>0</v></c></row></sheetData></worksheet>")
    assert "文書本文" in extract_document(docx).pages[0].text
    assert "スライド本文" in extract_document(pptx).pages[0].text
    assert "セル値" in extract_document(xlsx).pages[0].text


def test_office_documents_false_reports_office_files_as_unsupported(tmp_path):
    """Issue #22 (あわせて): features.office_documents switches these off."""
    docx = tmp_path / "lecture.docx"
    with zipfile.ZipFile(docx, "w") as archive:
        archive.writestr("word/document.xml", "<w:document xmlns:w='w'><w:body><w:p><w:t>文書本文</w:t></w:p></w:body></w:document>")
    pptx = tmp_path / "slides.pptx"
    with zipfile.ZipFile(pptx, "w") as archive:
        archive.writestr("ppt/slides/slide1.xml", "<p:sld xmlns:p='p'><p:t>スライド本文</p:t></p:sld>")
    xlsx = _write_xlsx(
        tmp_path / "sheet.xlsx",
        "<sst xmlns='x'><si><t>セル値</t></si></sst>",
        "<worksheet xmlns='x'><sheetData><row><c t='s'><v>0</v></c></row></sheetData></worksheet>",
    )
    plain = tmp_path / "notes.txt"
    plain.write_text("本文", encoding="utf-8")
    for path in (docx, pptx, xlsx):
        result = extract_document(path, office_documents=False)
        assert result.status == "unsupported", path
        assert result.pages == () and result.chunks == ()
        assert "office_documents" in (result.error or "")
        assert result.sha256 == sha256_file(path)
    assert extract_document(docx).status == "ok"
    assert extract_document(plain, office_documents=False).status == "ok"


def _write_xlsx(path: Path, shared_strings_xml: str, sheet_xml: str) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", shared_strings_xml)
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return path


def test_xlsx_shared_string_with_spaces_does_not_shift_later_cells(tmp_path):
    """Regression for #22: a space inside one shared string shifted every later index."""
    xlsx = _write_xlsx(
        tmp_path / "spaces.xlsx",
        "<sst><si><t>神戸 大学</t></si><si><t>計算論レポート</t></si><si><t>a b c</t></si><si><t>末尾</t></si></sst>",
        "<worksheet><sheetData>"
        "<row><c t='s'><v>0</v></c><c t='s'><v>1</v></c></row>"
        "<row><c t='s'><v>2</v></c><c t='s'><v>3</v></c></row>"
        "</sheetData></worksheet>",
    )
    assert extract_document(xlsx).pages[0].text == "神戸 大学\t計算論レポート\na b c\t末尾"


def test_xlsx_shared_strings_handle_rich_text_empty_and_phonetic_entries(tmp_path):
    xlsx = _write_xlsx(
        tmp_path / "rich.xlsx",
        "<sst xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'>"
        "<si><r><t>前 半</t></r><r><t xml:space='preserve'> 後半</t></r></si>"
        "<si><t></t></si>"
        "<si><t>漢字</t><rPh sb='0' eb='2'><t>カンジ</t></rPh></si>"
        "<si><t>最後</t></si></sst>",
        "<worksheet xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'><sheetData>"
        "<row><c t='s'><v>0</v></c><c t='s'><v>1</v></c><c t='s'><v>2</v></c><c t='s'><v>3</v></c></row>"
        "</sheetData></worksheet>",
    )
    assert extract_document(xlsx).pages[0].text == "前 半 後半\t\t漢字\t最後"


def test_xlsx_inline_string_cells_are_read(tmp_path):
    """Wave1 review: ``t="inlineStr"`` keeps its text in <is><t>…</t></is>."""
    xlsx = _write_xlsx(
        tmp_path / "inline.xlsx",
        "<sst xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'><si><t>共有</t></si></sst>",
        "<worksheet xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main'><sheetData>"
        "<row><c t='inlineStr'><is><t>神戸 大学</t></is></c>"
        "<c t='inlineStr'><is><t>計算論レポート</t></is></c></row>"
        "<row><c t='inlineStr'><is><r><t>前 半</t></r><r><t xml:space='preserve'> 後半</t></r></is></c>"
        "<c t='inlineStr'><is><t>漢字</t><rPh sb='0' eb='2'><t>カンジ</t></rPh></is></c></row>"
        "<row><c t='s'><v>0</v></c><c><v>90</v></c></row>"
        "</sheetData></worksheet>",
    )
    assert extract_document(xlsx).pages[0].text == (
        "神戸 大学\t計算論レポート\n前 半 後半\t漢字\n共有\t90"
    )


def test_program_source_is_read_as_text(tmp_path):
    """Regression for #17: source files used to be 'unsupported'."""
    source = tmp_path / "field.py"
    source.write_text("def add(x, y):\n    return (x + y) % 11  # 有限体\n", encoding="utf-8")
    result = extract_document(source)
    assert result.status == "ok"
    assert "def add(x, y):" in result.pages[0].text
    assert "有限体" in result.chunks[0].text
    legacy = tmp_path / "Main.java"
    legacy.write_bytes("// 日本語のコメント\nclass Main {}\n".encode("cp932"))
    assert "日本語のコメント" in extract_document(legacy).pages[0].text


def test_notebook_yields_cell_sources_without_outputs(tmp_path):
    notebook = tmp_path / "exercise.ipynb"
    notebook.write_text(json.dumps({
        "nbformat": 4,
        "cells": [
            {"cell_type": "markdown", "source": ["# 演習\n", "説明文"]},
            {"cell_type": "code", "source": "print(1 + 1)",
             "outputs": [{"output_type": "stream", "text": ["OUTPUT-MARKER"]},
                         {"data": {"image/png": "iVBORw0KGgoAAAANS"}}]},
            {"cell_type": "code", "source": []},
        ],
    }), encoding="utf-8")
    result = extract_document(notebook)
    assert result.status == "ok"
    text = result.pages[0].text
    assert "# 演習\n説明文" in text and "print(1 + 1)" in text
    assert "OUTPUT-MARKER" not in text and "iVBORw0" not in text


def test_broken_notebook_is_an_error_result_not_an_exception(tmp_path):
    for name, payload in (("cut.ipynb", "{\"cells\": ["), ("list.ipynb", "[1, 2]"),
                          ("odd.ipynb", "{\"cells\": [3, {\"source\": 5}]}")):
        path = tmp_path / name
        path.write_text(payload, encoding="utf-8")
        result = extract_document(path)
        assert result.status in {"ok", "error"}, name
        assert not any(page.text.strip() for page in result.pages), name
    assert extract_document(tmp_path / "cut.ipynb").status == "error"


def test_old_format_notebook_cells_are_read_and_kept_apart(tmp_path):
    notebook = tmp_path / "old.ipynb"
    notebook.write_text(json.dumps({
        "nbformat": 3,
        "worksheets": [{"cells": [
            {"cell_type": "code", "input": ["x = 1\n", "y = 2"]},
            {"cell_type": "markdown", "source": "説明"},
        ]}],
    }), encoding="utf-8")
    assert extract_document(notebook).pages[0].text == "x = 1\ny = 2\n\n説明"


def test_reads_without_ocr_names_text_formats_only(tmp_path):
    assert reads_without_ocr(tmp_path / "a.py")
    assert reads_without_ocr(tmp_path / "A.PY")
    assert reads_without_ocr("notes.ipynb")
    for name in ("slides.pdf", "scan.png", "bundle.zip", "Makefile"):
        assert not reads_without_ocr(tmp_path / name), name


# --- zip bombs and DOCTYPE in Office files -----------------------------------------------------

LIMIT = 1_000_000
SHEET_HEAD = "<worksheet xmlns='x'><sheetData><row><c t='inlineStr'><is><t>"
SHEET_TAIL = "</t></is></c></row></sheetData></worksheet>"


def _sheet(padding: int) -> str:
    return SHEET_HEAD + "ok" + " " * padding + SHEET_TAIL


def _deflated(path: Path, parts: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return path


def test_an_entry_that_expands_past_max_bytes_is_an_extraction_error(tmp_path):
    xlsx = _deflated(tmp_path / "bomb.xlsx", {"xl/worksheets/sheet1.xml": _sheet(5 * LIMIT)})
    assert xlsx.stat().st_size < LIMIT // 10  # small on disk, so the file-size check passes

    result = extract_document(xlsx, limits=DocumentLimits(max_bytes=LIMIT))

    assert result.status == "error" and "size_limit_exceeded" in result.error and result.pages == ()


def test_the_entries_of_one_office_file_share_max_bytes_in_total(tmp_path):
    sheets = {f"xl/worksheets/sheet{n}.xml": _sheet(LIMIT * 4 // 10) for n in (1, 2, 3)}  # 0.4 x limit each
    xlsx = _deflated(tmp_path / "many.xlsx", sheets)
    limits = DocumentLimits(max_bytes=LIMIT)

    result = extract_document(xlsx, limits=limits)

    assert result.status == "error" and "size_limit_exceeded" in result.error
    two = _deflated(tmp_path / "two.xlsx", dict(list(sheets.items())[:2]))
    assert extract_document(two, limits=limits).status == "ok"  # 0.8 x limit in total is fine


def test_docx_and_pptx_expansion_is_bounded_too(tmp_path):
    big = "<w:document xmlns:w='w'><w:t>ok" + " " * (5 * LIMIT) + "</w:t></w:document>"
    docx = _deflated(tmp_path / "bomb.docx", {"word/document.xml": big})
    pptx = _deflated(tmp_path / "bomb.pptx", {"ppt/slides/slide1.xml": big})
    for path in (docx, pptx):
        result = extract_document(path, limits=DocumentLimits(max_bytes=LIMIT))
        assert result.status == "error" and "size_limit_exceeded" in result.error, path.name


def test_an_entry_that_understates_its_size_is_stopped_while_it_is_read():
    import io

    import pytest

    from uribo_mcp.documents.extractor import _ZipBudget

    class Info:
        file_size = 10

    class Lying:
        def getinfo(self, name):
            return Info()

        def open(self, name):
            return io.BytesIO(b" " * 5000)

    with pytest.raises(ValueError, match="size_limit_exceeded"):
        _ZipBudget(Lying(), 1000).read("xl/worksheets/sheet1.xml")


def test_office_xml_with_a_doctype_is_not_read(tmp_path):
    doctype = '<!DOCTYPE x [<!ENTITY a "boom">]>'
    docx = _deflated(tmp_path / "d.docx", {"word/document.xml": doctype + "<w:document xmlns:w='w'><w:t>&a;</w:t></w:document>"})
    pptx = _deflated(tmp_path / "d.pptx", {"ppt/slides/slide1.xml": doctype + "<p:sld xmlns:p='p'><p:t>&a;</p:t></p:sld>"})
    shared = _deflated(
        tmp_path / "d.xlsx",
        {"xl/sharedStrings.xml": doctype + "<sst xmlns='x'><si><t>&a;</t></si></sst>",
         "xl/worksheets/sheet1.xml": _sheet(0)},
    )
    for path in (docx, pptx, shared):
        result = extract_document(path)
        assert result.status == "error" and "DOCTYPE" in result.error and result.pages == (), path.name


def test_a_docx_without_word_document_xml_is_an_extraction_error(tmp_path):
    path = tmp_path / "broken.docx"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("_rels/.rels", "<Relationships/>")
    result = extract_document(path)
    assert result.status == "error"
    assert "word/document.xml" in result.error
    assert result.pages == ()


def test_pptx_and_xlsx_without_slides_or_sheets_do_not_raise(tmp_path):
    # Empty Office containers: no exception may leave extract_document.
    pptx = tmp_path / "empty.pptx"
    with zipfile.ZipFile(pptx, "w") as archive:
        archive.writestr("ppt/presentation.xml", "<presentation/>")
    xlsx = tmp_path / "empty.xlsx"
    with zipfile.ZipFile(xlsx, "w") as archive:
        archive.writestr("xl/workbook.xml", "<workbook/>")
    for path in (pptx, xlsx):
        result = extract_document(path)
        assert result.status in {"ok", "error"}, path.name
        assert result.pages == () or all(page.text == "" for page in result.pages), path.name
