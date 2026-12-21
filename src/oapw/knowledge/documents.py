"""Documents into the knowledge base: text extraction, chunking and upsert.

With Docling installed (the `knowledge` extra), PDF, Word, PowerPoint, Excel and HTML files are
converted to Markdown that keeps headings, lists and tables (layout and table-structure models run on
this machine; OCR is off, so scanned pages without a text layer stay empty). Markdown is chunked by
section, and each chunk says which section it is from.

Without Docling, or when it cannot read a file: PDF via pypdf, and Office formats straight from their
XML. Markdown, text, CSV, JSON, Gherkin .feature and similar are read as text.
"""

from __future__ import annotations

import hashlib
import html
import io
import re
import zipfile
from typing import Any

SUPPORTED = (".pdf", ".docx", ".pptx", ".xlsx", ".md", ".markdown", ".txt", ".html", ".htm", ".csv",
             ".json", ".feature", ".rst", ".adoc", ".yaml", ".yml")
MAX_BYTES = 25 * 1024 * 1024
# Issue #29: a small zip can decompress to gigabytes (zip bomb). Cap each
# member's *decompressed* size, checked from the header before any read.
MAX_MEMBER_BYTES = 32 * 1024 * 1024


def _read_member(z: zipfile.ZipFile, member: str) -> bytes:
    info = z.getinfo(member)
    if info.file_size > MAX_MEMBER_BYTES:
        raise DocumentError(
            f"{member}: decompresses to {info.file_size // 1024 // 1024} MB "
            f"(cap {MAX_MEMBER_BYTES // 1024 // 1024} MB)")
    return z.read(member)
CHUNK_CHARS = 1500
OVERLAP = 200


class DocumentError(ValueError):
    pass


def _xml_text(xml: bytes, para_tag: str) -> str:
    text = xml.decode("utf-8", errors="replace")
    text = re.sub(rf"</{para_tag}>", "\n", text)
    text = re.sub(r"<w:tab/>|<a:tab/>", "\t", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text)


def file_ext(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    return ("." + base.rsplit(".", 1)[-1].lower()) if "." in base else ""


RICH = (".pdf", ".docx", ".pptx", ".xlsx", ".html", ".htm")
_CONVERTER: Any = None


def _docling_converter() -> Any:
    global _CONVERTER
    if _CONVERTER is None:
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions
        from docling.document_converter import DocumentConverter, PdfFormatOption
        pdf = PdfPipelineOptions()
        pdf.do_ocr = False                      # no OCR models; text-layer PDFs only
        pdf.do_table_structure = True
        _CONVERTER = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pdf)})
    return _CONVERTER


def docling_markdown(name: str, data: bytes) -> str | None:
    """Markdown of a document through Docling, or None when Docling is not installed, is switched off
    (OAPW_DOCLING=0, e.g. in tests) or cannot read the file."""
    import os
    if os.environ.get("OAPW_DOCLING", "").strip().lower() in ("0", "false", "off", "no"):
        return None
    try:
        from docling.datamodel.base_models import DocumentStream
    except ImportError:
        return None
    try:
        result = _docling_converter().convert(DocumentStream(name=name.rsplit("/", 1)[-1], stream=io.BytesIO(data)),
                                              raises_on_error=False)
        doc = getattr(result, "document", None)
        md = doc.export_to_markdown() if doc is not None else ""
        return md if md.strip() else None
    except Exception:
        return None


def extract_text(name: str, data: bytes, ext: str | None = None, rich: bool = True) -> str:
    """Text of a document (Markdown when Docling read it). ``rich=False`` skips Docling (a quick check
    that the file can be read). Raises DocumentError for unsupported or unreadable files."""
    if len(data) > MAX_BYTES:
        raise DocumentError(f"{name}: larger than {MAX_BYTES // 1024 // 1024} MB")
    ext = ext or file_ext(name)
    if rich and ext in RICH:
        md = docling_markdown(name, data)
        if md is not None:
            return md
    try:
        if ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            return "\n\n".join(f"[page {i}]\n{p.extract_text() or ''}" for i, p in enumerate(reader.pages, 1))
        if ext == ".docx":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                return _xml_text(_read_member(z, "word/document.xml"), "w:p")
        if ext == ".pptx":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                slides = sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                                key=lambda n: int(re.sub(r"\D", "", n) or 0))
                return "\n\n".join(f"[slide {i}]\n{_xml_text(_read_member(z, s), 'a:p')}" for i, s in enumerate(slides, 1))
        if ext == ".xlsx":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if "xl/sharedStrings.xml" not in z.namelist():
                    return ""
                return _xml_text(_read_member(z, "xl/sharedStrings.xml"), "si")
        if ext in (".html", ".htm"):
            text = data.decode("utf-8", errors="replace")
            text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
            text = re.sub(r"(?i)<(br|/p|/div|/li|/h[1-6]|/tr)[^>]*>", "\n", text)
            return html.unescape(re.sub(r"<[^>]+>", " ", text))
        if ext in SUPPORTED:
            return data.decode("utf-8", errors="replace")
    except DocumentError:
        raise
    except Exception as exc:
        raise DocumentError(f"{name}: could not read ({type(exc).__name__}: {exc})") from exc
    raise DocumentError(f"{name}: unsupported type. Supported: {', '.join(SUPPORTED)}")


def chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = OVERLAP) -> list[str]:
    """Split on paragraph boundaries into chunks of about ``size`` characters, with overlap."""
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return []
    paras = [p.strip() for p in text.split("\n\n") if p.strip()]
    chunks: list[str] = []
    cur = ""
    for p in paras:
        while len(p) > size:                     # a single huge paragraph
            if cur:
                chunks.append(cur)
                cur = ""
            # Issue #22: cut on a line/word boundary, never mid-word.
            cut = max(p.rfind("\n", 0, size), p.rfind(" ", 0, size))
            if cut < size // 2:
                cut = size
            chunks.append(p[:cut])
            p = p[max(cut - overlap, 1):]
        if len(cur) + len(p) + 2 > size and cur:
            chunks.append(cur)
            cur = cur[-overlap:] + "\n\n" + p if overlap else p
        else:
            cur = f"{cur}\n\n{p}" if cur else p
    if cur:
        chunks.append(cur)
    return chunks


_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def chunk_markdown(text: str, size: int = CHUNK_CHARS, overlap: int = OVERLAP) -> list[str]:
    """Chunks that never cross a section boundary, each starting with its section path."""
    sections: list[tuple[str, list[str]]] = []
    stack: list[tuple[int, str]] = []          # (level, title) of the headings above this line
    body: list[str] = []
    in_code = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_code = not in_code
        m = None if in_code else _HEADING.match(line)
        if m:
            if any(x.strip() for x in body):
                sections.append((" > ".join(t for _, t in stack), body))
            level = len(m.group(1))
            while stack and stack[-1][0] >= level:     # a sibling or a higher heading closes the section
                stack.pop()
            stack.append((level, m.group(2).strip()))
            body = []
        else:
            body.append(line)
    if any(x.strip() for x in body):
        sections.append((" > ".join(t for _, t in stack), body))
    out: list[str] = []
    for where, lines in sections:
        for piece in chunk_text("\n".join(lines), size - min(len(where), 200) - 12, overlap):
            out.append(f"Section: {where[:200]}\n\n{piece}" if where else piece)
    return out


def looks_like_markdown(text: str) -> bool:
    return sum(1 for line in text.splitlines()[:400] if _HEADING.match(line)) >= 2


def doc_key(source: str, name: str) -> str:
    return hashlib.blake2b(f"{source}:{name}".encode(), digest_size=8).hexdigest()


async def ingest_document(source: str, name: str, data: bytes, metadata: dict[str, Any] | None = None,
                          ext: str | None = None) -> int:
    """Replace any earlier version of this document in the KB with its new chunks. Returns chunk count."""
    import asyncio

    from oapw.knowledge.vector_store import get_knowledge_store
    text = await asyncio.to_thread(extract_text, name, data, ext)    # Docling is slow: off the event loop
    chunks = chunk_markdown(text) if looks_like_markdown(text) else chunk_text(text)
    key = doc_key(source, name)
    store = get_knowledge_store()
    col = store._get_collection()
    old = col.get(where={"doc_key": key})
    if old.get("ids"):
        store.delete_ids(old["ids"])
    if not chunks:
        return 0
    title = (metadata or {}).get("title") or name
    docs = []
    for i, chunk in enumerate(chunks, 1):
        meta = {"source": source, "title": f"{title} ({i}/{len(chunks)})" if len(chunks) > 1 else title,
                "doc_key": key, "file_name": name, "chunk": i, "chunks": len(chunks)}
        meta.update({k: v for k, v in (metadata or {}).items()
                     if k != "title" and isinstance(v, str | int | float | bool)})
        docs.append({"id": f"{source}:{key}:{i}", "text": f"# {title}\n\n{chunk}", "metadata": meta})
    for start in range(0, len(docs), 20):
        await store.add_batch(docs[start:start + 20])
    return len(docs)


def reconcile_documents(source: str, live_names: set[str], *, connector_id: str) -> int:
    """Remove chunks of documents this connector synced before but no longer lists.

    Call only after a complete, error-free listing of the connector's documents:
    an empty listing deletes nothing (it is far more likely a fetch accident
    than a source that lost every document). Returns chunks removed.
    """
    if not live_names:
        return 0
    from oapw.knowledge.vector_store import get_knowledge_store
    store = get_knowledge_store()
    got = store._get_collection().get(where={"source": source}, include=["metadatas"])
    stale: list[str] = []
    for doc_id, meta in zip(got.get("ids") or [], got.get("metadatas") or [], strict=False):
        meta = meta or {}
        if str(meta.get("connector") or "") != connector_id:
            continue
        if str(meta.get("file_name") or "") not in live_names:
            stale.append(doc_id)
    return store.delete_ids(stale)
