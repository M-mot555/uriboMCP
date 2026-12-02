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
