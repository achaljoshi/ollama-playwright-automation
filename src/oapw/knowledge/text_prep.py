"""Turn Jira and Confluence content into clean Markdown before it is chunked, and remove secrets.

Keeping headings, lists and tables lets chunks follow the document's own sections (and carry a
``Section: A > B`` line); a flat run of words does not. Secrets that people paste into tickets
(test-account passwords, tokens, keys) are removed before anything is stored or sent to a model.
"""

from __future__ import annotations

import html as html_lib
import re
from html.parser import HTMLParser
from typing import Any

# ── Secrets ───────────────────────────────────────────────────────────────────
#
# Redaction runs before anything is embedded, stored or sent to a model, on
# every ingestion path (tickets, pages, code, documents, webpages, learned
# notes) — see KnowledgeStore.add_batch, the single choke point. Patterns aim
# at shapes people actually paste; ordinary prose ("the password is required")
# must survive, so label-based rules require a secret-looking value.

_SECRET_LABEL = (
    r"(?:[a-z0-9]+[_-])*"                                    # aws_, db_, my- …
    r"(?:password|passwd|passcode|pwd|api[_-]?key|access[_-]?key|secret|token|credential|private[_-]?key)"
    r"(?:[_-][a-z0-9]+)*"                                    # …_access_key, …_token, …
)
_NOT_A_SECRET = (
    r"(?!(?:required|needed|empty|missing|optional|not|set|unset|changed|expired|wrong|incorrect|"
    r"invalid|valid|strong|weak|same|different|hidden|masked|encrypted|hashed|stored|shown|visible|"
    r"case|sensitive|the|a|an|none|null|true|false|enabled|disabled)\b)"
)
_SECRET_VALUE = r"(?:[^\s.,;\"']{10,}|(?=[^\s.,;\"']*[\d\W_])[^\s.,;\"']{4,})"

_SECRET_PATTERNS = [
    # PEM private-key blocks (whole block, then a lone header from a truncated paste)
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S),
     "[redacted-private-key]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[redacted-private-key]"),
    # credentials inside URLs / connection strings: scheme://user:pass@host
    (re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)[^/\s@]+(@)"), r"\1[redacted]\2"),
    # Authorization headers with any scheme
    (re.compile(r"(?i)(authorization\s*:\s*(?:basic|bearer|token)\s+)\S+"), r"\1[redacted]"),
    (re.compile(r"(?i)\bbasic\s+(?=[A-Za-z0-9+/=]*\d)[A-Za-z0-9+/]{16,}={0,2}\b"), "Basic [redacted]"),
    # email/password pairs pasted as "user@example.com / secret" or "user@example.com:secret"
    (re.compile(r"([\w.+-]+@[\w-]+(?:\.[\w-]+)+)(?:\s*[/|]\s*|:)(\S{4,})"), r"\1 / [redacted]"),
    # labelled secrets with quoted values: password = "correct horse battery"
    (re.compile(rf"(?i)\b({_SECRET_LABEL})(\s*[:=]\s*)([\"'])(?:(?!\3).)+?\3"), r"\1\2[redacted]"),
    # "Password is Hunter2!x" — prose form, value must look like a secret
    (re.compile(rf"(?i)\b({_SECRET_LABEL})(\s+is\s+){_NOT_A_SECRET}{_SECRET_VALUE}"), r"\1\2[redacted]"),
    # "password: x", "token: x", "aws_secret_access_key = x", JSON "password": "x"
    (re.compile(rf"(?i)\b({_SECRET_LABEL})[\"']?(\s*[:=]\s*){_NOT_A_SECRET}(\S{{3,}})"), r"\1\2[redacted]"),
    # bearer credentials, JWTs, common key formats
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{16,}=*"), "Bearer [redacted]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[redacted-jwt]"),
    (re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}\b"), "[redacted-key]"),
    (re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{10,}\b"), "[redacted-key]"),
    (re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{20,}\b"), "[redacted-key]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}\b"), "[redacted-key]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}\b"), "[redacted-key]"),
    (re.compile(r"\bAIza[A-Za-z0-9_\-]{35}\b"), "[redacted-key]"),
    (re.compile(r"\bAT(?:ATT|CTT)[A-Za-z0-9_\-]{10,}={0,2}\b"), "[redacted-key]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "[redacted-key]"),
    (re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/]+"), "[redacted-key]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), "[redacted-key]"),
]


def redact_secrets(text: str) -> str:
    for pattern, repl in _SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


# ── Jira: Atlassian Document Format → Markdown ────────────────────────────────

def adf_to_markdown(node: Any) -> str:
    """Atlassian Document Format (or a plain string) as Markdown: headings, lists, tables, code."""
    if isinstance(node, str):
        return node.strip()
    out = _adf(node, depth=0).strip()
    return re.sub(r"\n{3,}", "\n\n", out)


def _inline(node: Any) -> str:
    if isinstance(node, list):
        return "".join(_inline(n) for n in node)
    if not isinstance(node, dict):
        return str(node or "")
    kind = node.get("type")
    if kind == "text":
        text = node.get("text", "")
        marks = node.get("marks") or []
        mark_types = {m.get("type") for m in marks}
        if "code" in mark_types:
            return f"`{text}`"
        # Issue #24: link marks keep their destination — dropping the href
        # silently loses the reference the ticket was pointing at.
        for m in marks:
            if m.get("type") == "link":
                href = (m.get("attrs") or {}).get("href") or ""
                if href and href != text:
                    return f"[{text}]({href})"
        return text
    if kind == "hardBreak":
        return "\n"
    if kind in ("mention", "emoji", "inlineCard", "status", "date"):
        attrs = node.get("attrs") or {}
        return str(attrs.get("text") or attrs.get("shortName") or attrs.get("url") or "")
    return _inline(node.get("content") or [])


def _adf(node: Any, depth: int) -> str:
    if isinstance(node, list):
        return "".join(_adf(n, depth) for n in node)
    if not isinstance(node, dict):
        return str(node or "")
    kind = node.get("type")
    content = node.get("content") or []
    if kind == "doc":
        return _adf(content, depth)
    if kind == "heading":
        level = int((node.get("attrs") or {}).get("level", 2))
        return f"\n{'#' * max(1, min(level, 6))} {_inline(content).strip()}\n\n"
    if kind == "paragraph":
        text = _inline(content).strip()
        return f"{text}\n\n" if text else ""
    if kind in ("bulletList", "orderedList"):
        lines = []
        start = int((node.get("attrs") or {}).get("start") or 1) if kind == "orderedList" else 1
        for i, item in enumerate(content, start):
            body = _adf(item.get("content") or [], depth + 1).strip()
            mark = f"{i}." if kind == "orderedList" else "-"
            first, *rest = body.split("\n") if body else [""]
            lines.append("  " * depth + f"{mark} {first}")
            lines += ["  " * (depth + 1) + r for r in rest if r.strip()]
        return "\n".join(lines) + "\n\n"
    if kind == "codeBlock":
        lang = (node.get("attrs") or {}).get("language") or ""
        return f"```{lang}\n{_inline(content)}\n```\n\n"
    if kind == "blockquote":
        return "".join(f"> {line}\n" for line in _adf(content, depth).strip().split("\n")) + "\n"
    if kind == "table":
        rows = []
        for row in content:
            cells = [_adf(c.get("content") or [], depth).strip().replace("\n", " ").replace("|", "\\|")
                     for c in row.get("content") or []]
            rows.append("| " + " | ".join(cells) + " |")
            if len(rows) == 1:
                rows.append("|" + " --- |" * len(cells))
        return "\n".join(rows) + "\n\n"
    if kind in ("panel", "expand", "nestedExpand", "layoutSection", "layoutColumn", "listItem", "tableCell",
                "tableHeader", "mediaSingle", "mediaGroup"):
        title = (node.get("attrs") or {}).get("title")
        return (f"**{title}**\n\n" if title else "") + _adf(content, depth)
    if kind == "rule":
        return "\n---\n\n"
    return _inline(node)


# ── Confluence: storage HTML → Markdown ───────────────────────────────────────

class _ToMarkdown(HTMLParser):
    _BLOCK = {"p", "div", "section", "article", "br", "tr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0
        self.lists: list[str] = []
        self.counters: list[int] = []
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.rows_in_table = 0
        self.pre = False

    def _emit(self, text: str) -> None:
        if self.cell is not None:
            self.cell.append(text)
        else:
            self.out.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._emit(f"\n\n{'#' * int(tag[1])} ")
        elif tag in ("ul", "ol"):
            self.lists.append(tag)
            self.counters.append(0)
            self._emit("\n")
        elif tag == "li":
            depth = max(0, len(self.lists) - 1)
            if self.lists and self.lists[-1] == "ol":
                self.counters[-1] += 1
                self._emit("\n" + "  " * depth + f"{self.counters[-1]}. ")
            else:
                self._emit("\n" + "  " * depth + "- ")
        elif tag == "table":
            self.rows_in_table = 0
            self._emit("\n\n")
        elif tag == "tr":
            self.row = []
        elif tag in ("td", "th"):
            self.cell = []
        elif tag == "pre":
            self.pre = True
            self._emit("\n```\n")
        elif tag == "code" and not self.pre:
            self._emit("`")
        elif tag in self._BLOCK:
            self._emit("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._emit("\n\n")
        elif tag in ("ul", "ol"):
            if self.lists:
                self.lists.pop()
                self.counters.pop()
            self._emit("\n")
        elif tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append(re.sub(r"\s+", " ", "".join(self.cell)).strip())
            self.cell = None
        elif tag == "tr" and self.row is not None:
            line = "| " + " | ".join(self.row) + " |"
            self.out.append("\n" + line)
            self.rows_in_table += 1
            if self.rows_in_table == 1:
                self.out.append("\n|" + " --- |" * len(self.row))
            self.row = None
        elif tag == "table":
            self.out.append("\n\n")
        elif tag == "pre":
            self.pre = False
            self._emit("\n```\n")
        elif tag == "code" and not self.pre:
            self._emit("`")
        elif tag in self._BLOCK:
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        self._emit(data if self.pre else re.sub(r"\s+", " ", data))


def html_to_markdown(html: str) -> str:
    """Confluence storage format as Markdown, with entities decoded and macros' text kept."""
    if not html:
        return ""
    html = re.sub(r"<ac:parameter[^>]*>.*?</ac:parameter>", " ", html, flags=re.S)   # macro settings
    parser = _ToMarkdown()
    parser.feed(html)
    parser.close()
    text = html_lib.unescape("".join(parser.out))
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()
