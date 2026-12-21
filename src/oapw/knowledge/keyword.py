"""Keyword (BM25) search over the knowledge base, to find exact terms that similarity search misses.

Field and enum names (``isDailyCumulativeRequestEnabled``), error codes, label text ("Expires Soon")
and ticket keys inside text carry little meaning for an embedding model but are exactly what a
keyword index finds. One SQLite FTS5 table per Chroma collection, in the data folder, next to the
vector store; nothing leaves this machine.

The index is filled as entries are added (``KnowledgeStore.add_batch``) and built in full from a
collection the first time it is searched (or by ``qa-team kb keyword-index``). Deleted entries are
dropped at search time: every hit is read back from Chroma, which also gives its current metadata.

A keyword hit's score says how much of the question's *informative* words it contains: each query
word is weighted by how rare it is in the collection (IDF), so a hit containing a rare identifier
scores high and one that only shares "policy" or "project" scores low. Score =
``rag.keyword_score`` × that share.
"""

from __future__ import annotations

import math
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

_STOP = set("""a an and are as at be by can do does for from has have how i if in into is it its of on or
should so than that the their then there these this to was we what when where which who why will with
you your not no yes all any get got""".split())
_WORD = re.compile(r"[A-Za-z0-9]+")
_lock = threading.Lock()


def words(text: str) -> list[str]:
    """Tokenize for keyword search (issue #21): camelCase and snake_case are
    split on both the document and query side, and a ticket key like
    ``ABC-123`` also yields the merged token ``abc123``."""
    split = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text or "")
    out: list[str] = []
    # Whole tokens first (the FTS index stores raw text, whose tokenizer
    # keeps camelCase words whole), then the split parts for coverage/IDF.
    for w in _WORD.findall((text or "").lower()) + _WORD.findall(split.lower()):
        if len(w) >= 2 and w not in _STOP and w not in out:
            out.append(w)
    for m in re.finditer(r"([A-Za-z]{2,})-(\d+)", text or ""):
        merged = (m.group(1) + m.group(2)).lower()
        if merged not in out:
            out.append(merged)
    return out


def _table(collection: str) -> str:
    return "fts_" + re.sub(r"[^A-Za-z0-9_]", "_", collection)


def matches_where(meta: dict[str, Any], where: dict | None) -> bool:
    """Chroma-style metadata filter: equality, $eq, $ne, $in, $nin, $and, $or."""
    if not where:
        return True
    for key, cond in where.items():
        if key == "$and":
            if not all(matches_where(meta, c) for c in cond):
                return False
        elif key == "$or":
            if not any(matches_where(meta, c) for c in cond):
                return False
        elif isinstance(cond, dict):
            value = meta.get(key)
            for op, want in cond.items():
                # Fail closed on unknown operators (issue #21): an
                # unsupported $gt must not silently match everything.
                # (Computed per-op: an eager dict literal would evaluate
                # $in against a scalar operand and raise.)
                if op == "$eq":
                    ok = value == want
                elif op == "$ne":
                    ok = value != want
                elif op == "$in":
                    ok = value in (want or [])
                elif op == "$nin":
                    ok = value not in (want or [])
                else:
                    ok = False
                if not ok:
                    return False
        elif meta.get(key) != cond:
            return False
    return True


class KeywordIndex:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.path), timeout=30)

    def ensure(self, collection: str) -> None:
        t = _table(collection)
        with _lock, self._conn() as c:
            c.execute(f'CREATE VIRTUAL TABLE IF NOT EXISTS "{t}" USING fts5(id UNINDEXED, body, '
                      "tokenize='unicode61 remove_diacritics 2')")
            c.execute(f'CREATE VIRTUAL TABLE IF NOT EXISTS "{t}_vocab" USING fts5vocab("{t}", \'row\')')

    def size(self, collection: str) -> int:
        self.ensure(collection)
        with self._conn() as c:
            return int(c.execute(f'SELECT COUNT(*) FROM "{_table(collection)}"').fetchone()[0])

    def upsert(self, collection: str, ids: list[str], texts: list[str]) -> None:
        if not ids:
            return
        self.ensure(collection)
        t = _table(collection)
        with _lock, self._conn() as c:
            c.executemany(f'DELETE FROM "{t}" WHERE id = ?', [(i,) for i in ids])
            c.executemany(f'INSERT INTO "{t}" (id, body) VALUES (?, ?)', list(zip(ids, texts, strict=True)))

    def delete(self, collection: str, ids: list[str]) -> int:
        """Remove rows for deleted chunks, so ghost text leaves the FTS index too."""
        if not ids:
            return 0
        self.ensure(collection)
        t = _table(collection)
        with _lock, self._conn() as c:
            cur = c.executemany(f'DELETE FROM "{t}" WHERE id = ?', [(i,) for i in ids])
            return int(cur.rowcount or 0)

    def build(self, collection: str, chroma_collection: Any, page: int = 2000, log: Any = None) -> int:
        """Index every entry of a Chroma collection again (replaces what the table held)."""
        self.ensure(collection)
        t = _table(collection)
        # Issue #21: one transaction for the whole rebuild — a crash mid-way
        # must not leave a half-replaced index behind.
        total, offset = 0, 0
        with _lock, self._conn() as c:
            try:
                c.execute("BEGIN")
                c.execute(f'DELETE FROM "{t}"')
                while True:
                    got = chroma_collection.get(include=["documents"], limit=page, offset=offset)
                    ids = got.get("ids") or []
                    if not ids:
                        break
                    c.executemany(f'INSERT INTO "{t}" (id, body) VALUES (?, ?)',
                                  [(i, d or "") for i, d in zip(ids, got["documents"], strict=False)])
                    total += len(ids)
                    offset += len(ids)
                    if log:
                        log(f"  keyword index {collection}: {total}")
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise
        return total

    def idf(self, collection: str, terms: list[str]) -> dict[str, float]:
        t = _table(collection)
        with self._conn() as c:
            n = int(c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]) or 1
            out = {}
            for w in terms:
                row = c.execute(f'SELECT doc FROM "{t}_vocab" WHERE term = ?', (w,)).fetchone()
                df = int(row[0]) if row else 0
                out[w] = math.log((n + 1) / (df + 1))
        return out

    def search(self, collection: str, query: str, limit: int = 30) -> list[tuple[str, float]]:
        """(id, bm25 strength) of the best keyword matches, strongest first."""
        terms = words(query)
        if not terms:
            return []
        self.ensure(collection)
        expr = " OR ".join(f'"{w}"' for w in terms)
        t = _table(collection)
        with self._conn() as c:
            try:
                rows = c.execute(f'SELECT id, bm25("{t}") FROM "{t}" WHERE "{t}" MATCH ? '
                                 f'ORDER BY bm25("{t}") LIMIT ?', (expr, limit)).fetchall()
            except sqlite3.OperationalError:
                return []
        return [(i, -float(s)) for i, s in rows]


def coverage(text: str, terms: list[str], idf: dict[str, float]) -> float:
    """Share of the question's informative weight (IDF) that the text contains."""
    total = sum(idf.get(w, 0.0) for w in terms)
    if total <= 0:
        return 0.0
    have = set(words(text))
    return sum(idf.get(w, 0.0) for w in terms if w in have) / total


_index: KeywordIndex | None = None


def get_index() -> KeywordIndex:
    global _index
    if _index is None:
        from oapw.core.config import get_config
        _index = KeywordIndex(Path(get_config().data_dir) / "kb_keyword.sqlite3")
    return _index


def reset_index() -> None:
    global _index
    _index = None
