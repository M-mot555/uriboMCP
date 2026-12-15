"""Bounded native extraction for course attachments.

No network or persistence happens here. Optional third-party readers are used
when present; Office Open XML fallbacks use the standard library so common
course material remains readable in a minimal installation.
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from uribo_mcp.subprocesses import hidden_process_kwargs

from .models import DocumentChunk, DocumentPage, DocumentResult
from .ocr import OcrBackend


@dataclass(frozen=True)
class DocumentLimits:
    max_bytes: int = 50 * 1024 * 1024
    max_pages: int = 300
    chunk_chars: int = 3_000
    chunk_overlap_chars: int = 300
    ocr_min_native_chars: int = 40


_MEDIA_TYPES = {
    ".pdf": "application/pdf", ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".txt": "text/plain",
    ".csv": "text/csv", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
}
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".tif", ".tiff", ".bmp"}
# Read through the built-in Office Open XML fallbacks; switched off together by
# ``features.office_documents``.
_OFFICE_SUFFIXES = frozenset({".docx", ".pptx", ".xlsx"})
# Read as plain text: tabular text, markup that is written by hand, and program
# sources handed out as course material.
_TEXT_SUFFIXES = frozenset({
    ".txt", ".csv", ".tsv", ".md", ".tex",
    ".py", ".c", ".h", ".cc", ".cpp", ".hpp", ".java", ".js", ".go", ".rs",
    ".rb", ".sh", ".m", ".r", ".jl", ".sql", ".f90", ".hs", ".ml", ".cs",
    ".kt", ".swift", ".php", ".pl", ".v", ".s", ".asm",
})
_NOTEBOOK_SUFFIX = ".ipynb"


def reads_without_ocr(path: str | Path) -> bool:
    """Whether ``extract_document`` reads this file's text with no extra tool.

    A cached file that an older version recorded as ``unsupported`` is worth
    reading again only when this is true.
    """
    suffix = Path(path).suffix.lower()
    return suffix in _TEXT_SUFFIXES or suffix == _NOTEBOOK_SUFFIX


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _chunks(
    pages: list[DocumentPage], chunk_chars: int, overlap_chars: int
) -> tuple[DocumentChunk, ...]:
    chunks: list[DocumentChunk] = []
    overlap_chars = max(0, min(overlap_chars, max(0, chunk_chars - 1)))
    for page in pages:
        text = page.text.strip()
        if not text:
            continue
        start = 0
        while start < len(text):
            end = min(len(text), start + max(1, chunk_chars))
            if end < len(text):
                boundary = max(
                    text.rfind("\n", start, end),
                    text.rfind(" ", start, end),
                )
                if boundary > start:
                    end = boundary
            piece = text[start:end].strip()
            if piece:
                chunks.append(
                    DocumentChunk(
                        len(chunks), page.number, page.number, piece
                    )
                )
            if end >= len(text):
                break
            start = max(start + 1, end - overlap_chars)
    return tuple(chunks)


class _ZipBudget:
    """Reads parts of one Office file and stops at ``limit`` bytes of expanded data in total.

    ``max_bytes`` bounds the file on disk, but a zip entry can expand a thousandfold, so the
    bytes are counted as they come out of the stream.  No single entry may exceed the limit
    either, and what one entry takes is not left for the next.  An entry that declares a
    larger size is refused without reading it.
    """

    def __init__(self, archive: zipfile.ZipFile, limit: int) -> None:
        self.archive = archive
        self.limit = limit
        self.remaining = limit

    def read(self, name: str) -> bytes:
        try:
            declared = self.archive.getinfo(name).file_size
        except KeyError:
            raise ValueError(f"{name} is missing from the file") from None
        if declared > min(self.limit, self.remaining):
            raise ValueError(self._message(name))
        with self.archive.open(name) as handle:
            data = handle.read(self.remaining + 1)
        if len(data) > self.remaining:
            raise ValueError(self._message(name))
        self.remaining -= len(data)
        _refuse_doctype(name, data)
        return data

    def _message(self, name: str) -> str:
        return f"size_limit_exceeded: {name} expands past {self.limit} bytes in total"


def _refuse_doctype(name: str, data: bytes) -> None:
    """Office XML has no DTD; one that declares entities is how XML expansion attacks are written."""
    probe = data.replace(b"\x00", b"") if b"\x00" in data[:4] else data  # UTF-16 spells it with NULs
    if b"<!DOCTYPE" in probe:
        raise ValueError(f"{name} contains a DOCTYPE, which is not read")


def _xml_text(data: bytes) -> str:
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return ""
    return " ".join(text.strip() for text in root.itertext() if text and text.strip())


def _read_docx(path: Path, max_pages: int, max_bytes: int) -> list[DocumentPage]:
    with zipfile.ZipFile(path) as archive:
        text = _xml_text(_ZipBudget(archive, max_bytes).read("word/document.xml"))
    return [DocumentPage(1, text)] if text else []


def _read_pptx(path: Path, max_pages: int, max_bytes: int) -> list[DocumentPage]:
    with zipfile.ZipFile(path) as archive:
        budget = _ZipBudget(archive, max_bytes)
        names = sorted(
            (name for name in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)),
            key=lambda name: int(re.search(r"\d+", name).group()),
        )
        return [DocumentPage(index + 1, _xml_text(budget.read(name))) for index, name in enumerate(names[:max_pages])]


def _entry_text(node) -> str:
    """Join the text of one ``<si>``/``<is>`` entry.

    Direct ``<t>`` children and ``<r><t>`` runs are cell text; phonetic guides
    (``<rPh>``) are not part of the cell value and are skipped.
    """
    parts = [text.text or "" for text in node.findall("{*}t")]
    for run in node.findall("{*}r"):
        parts.extend(text.text or "" for text in run.findall("{*}t"))
    return "".join(parts)


def _shared_strings(data: bytes) -> list[str]:
    """Return one string per ``<si>`` so cell indexes keep pointing at the right entry.

    Text is joined per entry (never split on whitespace): a space inside one
    string must not shift every later index. Phonetic guides (``<rPh>``) are
    not part of the cell value and are skipped.
    """
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return []
    return [_entry_text(item) for item in root.findall("{*}si")]


def _cell_text(cell, shared: list[str]) -> str:
    """Return one cell's text.

    ``t="s"`` points into sharedStrings, ``t="inlineStr"`` carries the string
    in the cell itself (``<is><t>…</t></is>``, what openpyxl writes) and every
    other cell keeps its value in ``<v>``.
    """
    kind = cell.get("t")
    if kind == "inlineStr":
        entry = cell.find("{*}is")
        return _entry_text(entry) if entry is not None else ""
    value = cell.findtext("{*}v", default="")
    if kind == "s" and value.isdigit() and int(value) < len(shared):
        return shared[int(value)]
    return value


def _read_xlsx(path: Path, max_pages: int, max_bytes: int) -> list[DocumentPage]:
    with zipfile.ZipFile(path) as archive:
        budget = _ZipBudget(archive, max_bytes)
        shared: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            shared = _shared_strings(budget.read("xl/sharedStrings.xml"))
        names = sorted(
            (name for name in archive.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)),
            key=lambda name: int(re.search(r"\d+", name).group()),
        )
        pages: list[DocumentPage] = []
        for index, name in enumerate(names[:max_pages]):
            root = ElementTree.fromstring(budget.read(name))
            rows = []
            for row in root.findall("{*}sheetData/{*}row"):
                values = [_cell_text(cell, shared) for cell in row.findall("{*}c")]
                if values:
                    rows.append("\t".join(values))
            pages.append(DocumentPage(index + 1, "\n".join(rows)))
        return pages


def _read_text(path: Path) -> list[DocumentPage]:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp932"):
        try:
            return [DocumentPage(1, raw.decode(encoding))]
        except UnicodeDecodeError:
            pass
    return [DocumentPage(1, raw.decode("utf-8", errors="replace"))]


def _read_notebook(path: Path) -> list[DocumentPage]:
    """Return the cell sources of a Jupyter notebook as one page.

    Outputs are left out: they hold embedded images and long printed data,
    which would bury the text a reader searches for.
    """
    notebook = json.loads(_read_text(path)[0].text)
    if not isinstance(notebook, dict):
        raise ValueError("notebook is not a JSON object")
    cells = notebook.get("cells")
    if not isinstance(cells, list):  # nbformat 3 keeps cells in worksheets
        cells = [
            cell
            for sheet in notebook.get("worksheets") or []
            if isinstance(sheet, dict)
            for cell in sheet.get("cells") or []
        ]
    sources: list[str] = []
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        source = cell.get("source", cell.get("input"))
        if isinstance(source, list):
            source = "".join(part for part in source if isinstance(part, str))
        if isinstance(source, str) and source.strip():
            sources.append(source.strip())
    return [DocumentPage(1, "\n\n".join(sources))] if sources else []


def _ocr_pdf_page(path: Path, page_number: int, backend: OcrBackend) -> str:
    """Render exactly one PDF page before passing it to the configured OCR.

    ``pdftoppm`` is optional. Its absence is represented by retaining native
    text rather than making a whole document unreadable.
    """
    with tempfile.TemporaryDirectory(prefix="uribo-mcp-ocr-") as directory:
        prefix = Path(directory) / "page"
        try:
            completed = subprocess.run(
                ["pdftoppm", "-f", str(page_number), "-l", str(page_number), "-png", str(path), str(prefix)],
                capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
                **hidden_process_kwargs(),
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError("PDF OCR requires the local pdftoppm executable") from exc
        if completed.returncode:
            raise RuntimeError(completed.stderr.strip() or "pdftoppm failed")
        image = next(Path(directory).glob("page-*.png"), None)
        if image is None:
            raise RuntimeError("pdftoppm produced no image")
        return backend.image_to_text(image)


def _read_pdf(path: Path, limits: DocumentLimits, ocr_backend: OcrBackend | None) -> tuple[list[DocumentPage], bool, str | None]:
    try:
        import pdfplumber  # type: ignore[import-not-found]
    except ImportError:
        return [], False, "PDF extraction requires the optional 'pdfplumber' dependency"
    try:
        with pdfplumber.open(path) as document:
            pages: list[DocumentPage] = []
            for index, page in enumerate(document.pages[:limits.max_pages]):
                text = (page.extract_text() or "").strip()
                source = "native"
                if ocr_backend and len(text) < limits.ocr_min_native_chars:
                    try:
                        recognised = _ocr_pdf_page(path, index + 1, ocr_backend).strip()
                        if recognised:
                            text, source = recognised, "ocr"
                    except RuntimeError:
                        # Native extraction is still useful; a sync worker can record
                        # OCR availability separately without turning this into failure.
                        pass
                pages.append(DocumentPage(index + 1, text, source))
            return pages, len(document.pages) > limits.max_pages, None
    except Exception as exc:  # Reader error is a result, never an uncaught MCP failure.
        if any(word in str(exc).lower() for word in ("password", "encrypt")):
            return [], False, "password_required"
        return [], False, f"{type(exc).__name__}: {exc}"


def extract_document(
    path: str | Path,
    *,
    limits: DocumentLimits | None = None,
    ocr_backend: OcrBackend | None = None,
    office_documents: bool = True,
) -> DocumentResult:
    """Extract a local attachment into bounded pages and search chunks.

    Status is one of ``ok``, ``password_required``, ``unsupported`` or
    ``error``. Files beyond ``max_bytes`` are rejected before parsing.
    With ``office_documents=False`` (``features.office_documents``) Word,
    PowerPoint and Excel files are reported as ``unsupported``.
    """
    limits = limits or DocumentLimits()
    file_path = Path(path)
    digest = sha256_file(file_path)
    suffix = file_path.suffix.lower()
    media_type = _MEDIA_TYPES.get(suffix) or mimetypes.guess_type(file_path.name)[0]
    if file_path.stat().st_size > limits.max_bytes:
        return DocumentResult("error", digest, media_type, error=f"size_limit_exceeded: {limits.max_bytes} bytes")
    if not office_documents and suffix in _OFFICE_SUFFIXES:
        return DocumentResult(
            "unsupported",
            digest,
            media_type,
            error=f"office documents are disabled by features.office_documents: {suffix}",
        )
    try:
        truncated = False
        if suffix == ".pdf":
            pages, truncated, error = _read_pdf(file_path, limits, ocr_backend)
            if error:
                status = "password_required" if error == "password_required" else "error"
                return DocumentResult(status, digest, media_type, error=error)
        elif suffix == ".docx":
            pages = _read_docx(file_path, limits.max_pages, limits.max_bytes)
        elif suffix == ".pptx":
            pages = _read_pptx(file_path, limits.max_pages, limits.max_bytes)
        elif suffix == ".xlsx":
            pages = _read_xlsx(file_path, limits.max_pages, limits.max_bytes)
        elif suffix in _TEXT_SUFFIXES:
            pages = _read_text(file_path)
        elif suffix == _NOTEBOOK_SUFFIX:
            pages = _read_notebook(file_path)
        elif suffix in _IMAGE_SUFFIXES:
            if not ocr_backend:
                return DocumentResult("unsupported", digest, media_type, error="OCR backend is not configured")
            pages = [DocumentPage(1, ocr_backend.image_to_text(file_path), "ocr")]
        else:
            return DocumentResult("unsupported", digest, media_type, error=f"unsupported extension: {suffix or '(none)'}")
        chunks = _chunks(
            pages, limits.chunk_chars, limits.chunk_overlap_chars
        )
        return DocumentResult("ok", digest, media_type, tuple(pages), chunks, truncated=truncated)
    except (OSError, zipfile.BadZipFile, ElementTree.ParseError, RuntimeError, ValueError) as exc:
        return DocumentResult("error", digest, media_type, error=f"{type(exc).__name__}: {exc}")
