"""Documents into the knowledge base: text extraction, chunking and upsert.

Supported: PDF (pypdf), Word .docx, PowerPoint .pptx, Excel .xlsx (shared strings), Markdown, text,
HTML, CSV, JSON, Gherkin .feature. Office formats are read straight from their XML, so no Office
library is needed.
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


def extract_text(name: str, data: bytes, ext: str | None = None) -> str:
    """Plain text of a document. Raises DocumentError for unsupported or unreadable files."""
    if len(data) > MAX_BYTES:
        raise DocumentError(f"{name}: larger than {MAX_BYTES // 1024 // 1024} MB")
    ext = ext or file_ext(name)
    try:
        if ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            return "\n\n".join(f"[page {i}]\n{p.extract_text() or ''}" for i, p in enumerate(reader.pages, 1))
        if ext == ".docx":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                return _xml_text(z.read("word/document.xml"), "w:p")
        if ext == ".pptx":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                slides = sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                                key=lambda n: int(re.search(r"(\d+)", n).group(1)))
                return "\n\n".join(f"[slide {i}]\n{_xml_text(z.read(s), 'a:p')}" for i, s in enumerate(slides, 1))
        if ext == ".xlsx":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if "xl/sharedStrings.xml" not in z.namelist():
                    return ""
                return _xml_text(z.read("xl/sharedStrings.xml"), "si")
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
            chunks.append(p[:size])
            p = p[size - overlap:]
        if len(cur) + len(p) + 2 > size and cur:
            chunks.append(cur)
            cur = cur[-overlap:] + "\n\n" + p if overlap else p
        else:
            cur = f"{cur}\n\n{p}" if cur else p
    if cur:
        chunks.append(cur)
    return chunks


def doc_key(source: str, name: str) -> str:
    return hashlib.blake2b(f"{source}:{name}".encode(), digest_size=8).hexdigest()


async def ingest_document(source: str, name: str, data: bytes, metadata: dict[str, Any] | None = None,
                          ext: str | None = None) -> int:
    """Replace any earlier version of this document in the KB with its new chunks. Returns chunk count."""
    from oapw.knowledge.vector_store import get_knowledge_store

    text = extract_text(name, data, ext)
    chunks = chunk_text(text)
    key = doc_key(source, name)
    store = get_knowledge_store()
    col = store._get_collection()
    old = col.get(where={"doc_key": key})
    if old.get("ids"):
        col.delete(ids=old["ids"])
    if not chunks:
        return 0
    title = (metadata or {}).get("title") or name
    docs = []
    for i, chunk in enumerate(chunks, 1):
        meta = {"source": source, "title": f"{title} ({i}/{len(chunks)})" if len(chunks) > 1 else title,
                "doc_key": key, "file_name": name, "chunk": i, "chunks": len(chunks)}
        meta.update({k: v for k, v in (metadata or {}).items()
                     if k != "title" and isinstance(v, (str, int, float, bool))})
        docs.append({"id": f"{source}:{key}:{i}", "text": f"# {title}\n\n{chunk}", "metadata": meta})
    for start in range(0, len(docs), 20):
        await store.add_batch(docs[start:start + 20])
    return len(docs)
