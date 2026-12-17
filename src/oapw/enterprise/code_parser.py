"""Language-aware code parsers for knowledge base ingestion.

Each parser produces two levels of chunks per PLAN §8 "both file + function":
  1. file_summary — repo/path, language, first ~60 lines for context
  2. function / class / component / interface — name, signature, body, doc comment

Supported languages:
  - With tree-sitter installed (the `knowledge` extra): C#, TypeScript/TSX, JavaScript, Python, Java
    and Go are parsed into real syntax trees (oapw.enterprise.syntax): every class, interface, type,
    method, function, React component and hook with its exact extent and doc comment.
  - Without it, or when a file does not parse: regular expressions for C# and TypeScript/JavaScript,
    and a sliding window (80-line chunks, 20-line overlap) for everything else.
Every source file also gets a "rules" chunk: the lines that state a checkable rule.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class CodeChunk:
    """A single indexable unit from a source file."""
    id: str                          # "{repo}:{file_path}#{name}"
    text: str                        # formatted text for embedding
    chunk_type: str                  # "file_summary"|"function"|"class"|"component"|"interface"|"hook"
    repo_name: str
    repo_url: str
    file_path: str                   # relative to repo root
    language: str                    # "csharp"|"typescript"|"javascript"|"other"
    name: str                        # symbol name or "" for file_summary
    line_start: int = 0
    line_end: int = 0
    metadata: dict = field(default_factory=dict)

    def to_kb_doc(self) -> dict:
        """Convert to a knowledge store document dict."""
        return {
            "id": self.id,
            "text": self.text,
            "metadata": {
                "source": "code",
                "chunk_type": self.chunk_type,
                "repo_name": self.repo_name,
                "repo_url": self.repo_url,
                "file_path": self.file_path,
                "language": self.language,
                "name": self.name,
                "line_start": str(self.line_start),
                "line_end": str(self.line_end),
                **self.metadata,
            },
        }


# ── Language detection ────────────────────────────────────────────────────────

_LANG_MAP = {
    ".cs": "csharp",
    ".ts": "typescript", ".tsx": "typescript",
    ".js": "javascript", ".jsx": "javascript",
    ".py": "python",
    ".go": "go",
    ".java": "java",
    ".kt": "kotlin",
}

def detect_language(path: str) -> str:
    return _LANG_MAP.get(Path(path).suffix.lower(), "other")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _line_offsets(source: str) -> list[int]:
    """Return the character offset of each line start (0-indexed)."""
    offsets = [0]
    for i, ch in enumerate(source):
        if ch == "\n":
            offsets.append(i + 1)
    return offsets


def _char_to_line(char_pos: int, offsets: list[int]) -> int:
    """Convert a character position to a 1-based line number."""
    lo, hi = 0, len(offsets) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if offsets[mid] <= char_pos:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1


def _chunk_id(repo_name: str, file_path: str, name: str) -> str:
    return f"code:{repo_name}:{file_path}#{name}"


def _file_summary_text(repo_name: str, file_path: str, language: str, source: str) -> str:
    preview = "\n".join(source.splitlines()[:60])[:2000]
    return (
        f"# {repo_name}/{file_path}\n"
        f"Language: {language}\nType: source file\n\n"
        f"{preview}"
    )


def _symbol_text(
    repo_name: str, file_path: str, language: str,
    symbol_type: str, name: str, doc: str, body: str,
) -> str:
    header = (
        f"# {repo_name}/{file_path} → {name}\n"
        f"Language: {language}  Type: {symbol_type}\n\n"
    )
    parts = [header]
    if doc:
        parts.append(f"// Documentation:\n{doc.strip()}\n\n")
    parts.append(body[:2000])
    return "".join(parts)


# Bump when chunking changes: a repo indexed by an older parser is re-indexed in full on its next sync.
PARSER_VERSION = 3

PART_CHARS = 1500           # a long function is stored as consecutive parts of about this size
MAX_PARTS = 40              # ~2,000 lines; beyond this the rest is covered only by the file's rules chunk
MAX_RULE_LINES = 80

# Lines that state a rule a tester can check: validation, errors, permissions, routes, unsafe HTML.
RULE_LINE = re.compile(
    r"\[(?:Required|MaxLength|MinLength|StringLength|Range|EmailAddress|Phone|RegularExpression|Compare|Url"
    r"|Authorize|AllowAnonymous|Http(?:Get|Post|Put|Patch|Delete)|Route)\b"
    r"|RuleFor\(|\.(?:NotEmpty|NotNull|MaximumLength|MinimumLength|InclusiveBetween|ExclusiveBetween"
    r"|GreaterThan(?:OrEqualTo)?|LessThan(?:OrEqualTo)?|Matches|EmailAddress|Must|IsInEnum|NotEqual|Length"
    r"|WithMessage|WithErrorCode)\("
    r"|throw\s+new\s+\w+|\b(?:BadRequest|Unauthorized|Forbid|NotFound|Conflict|UnprocessableEntity)\("
    r"|StatusCodes\.Status4\d\d|\bstatus\(\s*4\d\d\s*\)"
    r"|@(?:IsNotEmpty|IsEmail|MaxLength|MinLength|Min|Max|Matches|IsEnum|Length|Roles|UseGuards)\b"
    r"|\.(?:min|max|email|regex|nonempty|positive|url)\(|\b(?:yup|z)\.(?:string|number|object|enum)\("
    r"|\b(?:required|isRequired|maxLength|minLength|pattern)\s*[:=]"
    r"|dangerouslySetInnerHTML|\.innerHTML\s*=|\beval\(|\bDOMPurify\b|\bsani[tz]i[sz]e\w*\(|\bescape(?:Html)?\("
    r"|\b(?:hasRole|isInRole|IsInRole|hasPermission|canAccess|isAdmin|IsAdmin)\b|\broles?\.includes\("
    r"|\b(?:errorMessage|helperText)\s*[:=]"
    r"|\bif\s*\(\s*!.{0,80}\)\s*(?:\{?\s*)?(?:throw|return\s+(?:BadRequest|Forbid|NotFound|Unauthorized|res\.status))"
)


def rule_lines(source: str, first_line: int = 1, limit: int = MAX_RULE_LINES) -> list[str]:
    """'L120: dangerouslySetInnerHTML={{' for each line of ``source`` that states a checkable rule."""
    out: list[str] = []
    for n, line in enumerate(source.splitlines(), first_line):
        text = line.strip()
        if not text or text.startswith(("//", "*", "/*", "#")) or not RULE_LINE.search(text):
            continue
        out.append(f"L{n}: {text[:160]}")
        if len(out) >= limit:
            break
    return out


def _rules_chunk(repo_name: str, repo_url: str, file_path: str, language: str, source: str) -> CodeChunk | None:
    lines = rule_lines(source)
    if not lines:
        return None
    return CodeChunk(
        id=_chunk_id(repo_name, file_path, "__rules__"),
        text=(f"# {repo_name}/{file_path} — rules and conditions (validation, errors, permissions)\n"
              f"Language: {language}  Type: rules\n\n" + "\n".join(lines)),
        chunk_type="rules", repo_name=repo_name, repo_url=repo_url, file_path=file_path,
        language=language, name="__rules__",
        line_start=int(lines[0][1:].split(":", 1)[0]), line_end=int(lines[-1][1:].split(":", 1)[0]),
    )


def _parts(source: str, start: int, end: int, size: int = PART_CHARS) -> list[tuple[int, int]]:
    """Split source[start:end] at line breaks into spans of about ``size`` characters."""
    spans: list[tuple[int, int]] = []
    pos = start
    while pos < end and len(spans) < MAX_PARTS:
        cut = min(end, pos + size)
        if cut < end:
            nl = source.rfind("\n", pos + size // 2, cut)
            cut = nl + 1 if nl != -1 else cut
        spans.append((pos, cut))
        pos = cut
    return spans


def _symbol_chunks(
    source: str, offsets: list[int], repo_name: str, repo_url: str, file_path: str, language: str,
    sym_type: str, name: str, id_name: str, doc: str, start: int, end: int, metadata: dict | None = None,
) -> list[CodeChunk]:
    """One chunk for a short symbol; consecutive parts (``name``, ``name@2`` …) for a long one, so nothing is cut off."""
    spans = _parts(source, start, end + 1)
    chunks = []
    for k, (a, b) in enumerate(spans, 1):
        first, last = _char_to_line(a, offsets), _char_to_line(max(a, b - 1), offsets)
        label = name if len(spans) == 1 else f"{name} (part {k}/{len(spans)}, lines {first}–{last})"
        chunks.append(CodeChunk(
            id=_chunk_id(repo_name, file_path, id_name if k == 1 else f"{id_name}@{k}"),
            text=_symbol_text(repo_name, file_path, language, sym_type, label, doc if k == 1 else "", source[a:b]),
            chunk_type=sym_type, repo_name=repo_name, repo_url=repo_url, file_path=file_path,
            language=language, name=name, line_start=first, line_end=last, metadata=dict(metadata or {}),
        ))
    return chunks


# ── C# parser ─────────────────────────────────────────────────────────────────

_CS_NAMESPACE = re.compile(r"namespace\s+([\w.]+)", re.MULTILINE)
_CS_USING = re.compile(r"^using\s+[\w.]+;", re.MULTILINE)
_CS_XML_DOC = re.compile(r"((?:[ \t]*///[^\n]*\n)+)", re.MULTILINE)
_CS_CLASS = re.compile(
    r"(?:///[^\n]*\n)*[ \t]*(?:public|internal|private|protected)?[ \t]*"
    r"(?:static\s+|abstract\s+|sealed\s+|partial\s+)*"
    r"(?:class|interface|struct|record)\s+(\w[\w<>, ]*?)\s*"
    r"(?::\s*[^{\n]+)?\s*\{",
    re.MULTILINE,
)
_CS_METHOD = re.compile(
    # One or more access/modifier keywords
    r"(?:public|private|protected|internal|static|virtual|override|abstract|async|sealed|new)"
    r"(?:\s+(?:public|private|protected|internal|static|virtual|override|abstract|async|sealed|new))*"
    r"\s+"
    # Return type: one "word" token (handles generics via \S+ bounded by length)
    r"[A-Za-z_][\w<>\[\],.? ]{0,80}\s+"
    # Method name + params (non-backtracking param capture up to 200 chars)
    r"([A-Za-z_]\w*)\s*\([^)]{0,200}\)"
    r"(?:\s*where\s+[^{]{0,100})?\s*\{",
    re.MULTILINE,
)


def _find_block_end(source: str, open_brace_pos: int) -> int:
    """Walk forward from the opening brace to find the matching closing brace."""
    depth = 0
    in_string = False
    string_char = ""
    i = open_brace_pos
    while i < len(source):
        ch = source[i]
        if in_string:
            if ch == "\\" and string_char != "@":
                i += 2
                continue
            if ch == string_char:
                in_string = False
        elif ch in ('"', "'", "`"):
            in_string = True
            string_char = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return len(source) - 1


def parse_csharp(source: str, repo_name: str, repo_url: str, file_path: str) -> list[CodeChunk]:
    language = "csharp"
    offsets = _line_offsets(source)
    chunks: list[CodeChunk] = []

    # Namespace context
    ns_match = _CS_NAMESPACE.search(source)
    namespace = ns_match.group(1) if ns_match else ""

    # File summary
    chunks.append(CodeChunk(
        id=_chunk_id(repo_name, file_path, "__file__"),
        text=_file_summary_text(repo_name, file_path, language, source),
        chunk_type="file_summary",
        repo_name=repo_name,
        repo_url=repo_url,
        file_path=file_path,
        language=language,
        name="",
        line_start=1,
        line_end=min(60, source.count("\n") + 1),
        metadata={"namespace": namespace},
    ))

    # Classes / interfaces / structs
    for m in _CS_CLASS.finditer(source):
        name = m.group(1).strip().split("<")[0]  # strip generics for display
        brace_pos = source.index("{", m.start())
        end_pos = _find_block_end(source, brace_pos)
        body = source[m.start():end_pos + 1][:2000]

        # Preceding XML doc
        doc = ""
        doc_m = _CS_XML_DOC.search(source, max(0, m.start() - 300), m.start())
        if doc_m and doc_m.end() >= m.start() - 5:
            doc = doc_m.group(1)

        chunks.append(CodeChunk(
            id=_chunk_id(repo_name, file_path, name),
            text=_symbol_text(repo_name, file_path, language, "class", name, doc, body),
            chunk_type="class",
            repo_name=repo_name,
            repo_url=repo_url,
            file_path=file_path,
            language=language,
            name=name,
            line_start=_char_to_line(m.start(), offsets),
            line_end=_char_to_line(end_pos, offsets),
            metadata={"namespace": namespace},
        ))

    # Methods
    seen_names: set[str] = set()
    for m in _CS_METHOD.finditer(source):
        name = m.group(1)
        if name in seen_names:
            continue
        seen_names.add(name)

        brace_pos = source.index("{", m.start())
        end_pos = _find_block_end(source, brace_pos)

        doc = ""
        doc_m = _CS_XML_DOC.search(source, max(0, m.start() - 300), m.start())
        if doc_m and doc_m.end() >= m.start() - 5:
            doc = doc_m.group(1)

        chunks += _symbol_chunks(source, offsets, repo_name, repo_url, file_path, language, "function",
                                 name, f"{name}()", doc, m.start(), end_pos, {"namespace": namespace})

    rules = _rules_chunk(repo_name, repo_url, file_path, language, source)
    if rules:
        chunks.append(rules)
    return chunks


# ── TypeScript / JavaScript parser ────────────────────────────────────────────

_TS_JSDOC = re.compile(r"(/\*\*.*?\*/)", re.DOTALL)
_TS_INLINE_COMMENT = re.compile(r"((?://[^\n]*\n)+)")
_TS_COMPONENT = re.compile(
    r"(?:export\s+(?:default\s+)?)?(?:const|function)\s+([A-Z]\w*)\s*"
    r"(?::\s*(?:React\.)?(?:FC|FunctionComponent|ReactElement)[^=]*)?=?\s*"
    r"(?:\([^)]{0,300}\)\s*(?::\s*[^\{]+)?=>|\([^)]{0,300}\)\s*\{|<)",
    re.MULTILINE,
)
_TS_HOOK = re.compile(
    r"(?:export\s+)?(?:const|function)\s+(use[A-Z]\w*)\s*"
    r"(?:=\s*(?:async\s*)?\([^)]{0,200}\)|(?:async\s*)?\([^)]{0,200}\))\s*"
    r"(?::\s*[^\{]+)?\s*(?:=>|)\s*\{",
    re.MULTILINE,
)
_TS_EXPORTED_FUNC = re.compile(
    r"export\s+(?:async\s+)?(?:const|function)\s+(\w+)\s*"
    r"(?:=\s*(?:async\s*)?\([^)]{0,200}\)|(?:async\s*)?\([^)]{0,200}\))",
    re.MULTILINE,
)
_TS_INTERFACE = re.compile(
    r"(?:export\s+)?(?:interface|type)\s+(\w+)\s*(?:<[^>]+>)?\s*(?:=\s*)?\{",
    re.MULTILINE,
)
_TS_API_ROUTE = re.compile(
    r"(?:router|app|server)\.(get|post|put|delete|patch)\s*\(\s*['\"`]([^'\"`)]+)['\"`]",
    re.MULTILINE,
)


def _ts_find_block_end(source: str, start: int) -> int:
    """Find closing brace/arrow-function end for TypeScript, tolerating arrow funcs."""
    # If starts with {, find matching }
    idx = source.find("{", start)
    arrow_idx = source.find("=>", start)
    if idx == -1 or (arrow_idx != -1 and arrow_idx < idx):
        # Arrow function returning expression
        end = source.find("\n\n", arrow_idx)
        return end if end != -1 else min(start + 1000, len(source))
    return _find_block_end(source, idx)


def parse_typescript(source: str, repo_name: str, repo_url: str, file_path: str) -> list[CodeChunk]:
    language = "typescript" if Path(file_path).suffix.lower() in (".ts", ".tsx") else "javascript"
    offsets = _line_offsets(source)
    chunks: list[CodeChunk] = []

    # File summary
    chunks.append(CodeChunk(
        id=_chunk_id(repo_name, file_path, "__file__"),
        text=_file_summary_text(repo_name, file_path, language, source),
        chunk_type="file_summary",
        repo_name=repo_name,
        repo_url=repo_url,
        file_path=file_path,
        language=language,
        name="",
        line_start=1,
        line_end=min(60, source.count("\n") + 1),
    ))

    # API routes — lightweight, extract as own chunk type
    route_lines: list[str] = []
    for m in _TS_API_ROUTE.finditer(source):
        route_lines.append(f"{m.group(1).upper()} {m.group(2)}")
    if route_lines:
        chunks.append(CodeChunk(
            id=_chunk_id(repo_name, file_path, "__routes__"),
            text=(
                f"# {repo_name}/{file_path} — API Routes\n"
                f"Language: {language}\n\n"
                + "\n".join(route_lines)
            ),
            chunk_type="api_routes",
            repo_name=repo_name,
            repo_url=repo_url,
            file_path=file_path,
            language=language,
            name="__routes__",
        ))

    def _preceding_doc(pos: int) -> str:
        # Try JSDoc first, then inline comments
        for pattern in (_TS_JSDOC, _TS_INLINE_COMMENT):
            dm = pattern.search(source, max(0, pos - 400), pos)
            if dm and dm.end() >= pos - 5:
                return dm.group(1)
        return ""

    seen: set[str] = set()

    def _add_func(m: re.Match, sym_type: str) -> None:
        name = m.group(1)
        if name in seen:
            return
        seen.add(name)
        end_pos = _ts_find_block_end(source, m.end())
        doc = _preceding_doc(m.start())
        chunks.extend(_symbol_chunks(source, offsets, repo_name, repo_url, file_path, language, sym_type,
                                     name, name, doc, m.start(), end_pos))

    for m in _TS_COMPONENT.finditer(source):
        _add_func(m, "component")
    for m in _TS_HOOK.finditer(source):
        _add_func(m, "hook")
    for m in _TS_EXPORTED_FUNC.finditer(source):
        _add_func(m, "function")

    # Interfaces & types
    for m in _TS_INTERFACE.finditer(source):
        name = m.group(1)
        if name in seen:
            continue
        seen.add(name)
        brace = source.find("{", m.start())
        if brace == -1:
            continue
        end_pos = _find_block_end(source, brace)
        body = source[m.start():end_pos + 1][:1000]
        doc = _preceding_doc(m.start())
        chunks.append(CodeChunk(
            id=_chunk_id(repo_name, file_path, name),
            text=_symbol_text(repo_name, file_path, language, "interface", name, doc, body),
            chunk_type="interface",
            repo_name=repo_name,
            repo_url=repo_url,
            file_path=file_path,
            language=language,
            name=name,
            line_start=_char_to_line(m.start(), offsets),
            line_end=_char_to_line(end_pos, offsets),
        ))

    rules = _rules_chunk(repo_name, repo_url, file_path, language, source)
    if rules:
        chunks.append(rules)
    return chunks


# ── Generic sliding-window parser ─────────────────────────────────────────────

def parse_generic(source: str, repo_name: str, repo_url: str, file_path: str) -> list[CodeChunk]:
    language = detect_language(file_path)
    lines = source.splitlines()
    chunks: list[CodeChunk] = []

    # File summary
    chunks.append(CodeChunk(
        id=_chunk_id(repo_name, file_path, "__file__"),
        text=_file_summary_text(repo_name, file_path, language, source),
        chunk_type="file_summary",
        repo_name=repo_name,
        repo_url=repo_url,
        file_path=file_path,
        language=language,
        name="",
        line_start=1,
        line_end=min(60, len(lines)),
    ))

    # Sliding window: 80-line chunks with 20-line overlap
    window, step = 80, 60
    for start in range(0, max(1, len(lines) - window // 2), step):
        end = min(start + window, len(lines))
        body = "\n".join(lines[start:end])
        chunks.append(CodeChunk(
            id=_chunk_id(repo_name, file_path, f"L{start + 1}"),
            text=(
                f"# {repo_name}/{file_path} lines {start + 1}–{end}\n"
                f"Language: {language}\n\n{body}"
            ),
            chunk_type="function",
            repo_name=repo_name,
            repo_url=repo_url,
            file_path=file_path,
            language=language,
            name=f"L{start + 1}",
            line_start=start + 1,
            line_end=end,
        ))
        if end == len(lines):
            break

    if language != "other":                  # source code, not docs or config
        rules = _rules_chunk(repo_name, repo_url, file_path, language, source)
        if rules:
            chunks.append(rules)
    return chunks


# ── Syntax-tree parser (tree-sitter) ──────────────────────────────────────────

def parse_with_syntax(source: str, repo_name: str, repo_url: str, file_path: str) -> list[CodeChunk] | None:
    """Chunks from the file's syntax tree, or None when tree-sitter cannot parse it."""
    from oapw.enterprise import syntax
    found = syntax.symbols(source, file_path)
    if found is None:
        return None
    language = detect_language(file_path)
    if language in ("typescript", "javascript"):
        language = "typescript" if Path(file_path).suffix.lower() in (".ts", ".tsx", ".mts", ".cts") else "javascript"
    ns = syntax.namespace(source, file_path)
    meta = {"namespace": ns} if ns else {}
    offsets = _line_offsets(source)
    chunks: list[CodeChunk] = [CodeChunk(
        id=_chunk_id(repo_name, file_path, "__file__"),
        text=_file_summary_text(repo_name, file_path, language, source),
        chunk_type="file_summary", repo_name=repo_name, repo_url=repo_url, file_path=file_path,
        language=language, name="", line_start=1, line_end=min(60, source.count("\n") + 1), metadata=dict(meta),
    )]
    if language in ("typescript", "javascript"):
        routes = [f"{m.group(1).upper()} {m.group(2)}" for m in _TS_API_ROUTE.finditer(source)]
        if routes:
            chunks.append(CodeChunk(
                id=_chunk_id(repo_name, file_path, "__routes__"),
                text=f"# {repo_name}/{file_path} — API Routes\nLanguage: {language}\n\n" + "\n".join(routes),
                chunk_type="api_routes", repo_name=repo_name, repo_url=repo_url, file_path=file_path,
                language=language, name="__routes__",
            ))
    used: dict[str, int] = {}
    members: dict[str, list[str]] = {}
    for s in found:
        if s.container:
            members.setdefault(s.container, []).append(f"{s.name}()" if s.kind in ("function", "hook", "component")
                                                         else s.name)
    for s in found:
        qual = f"{s.container}.{s.name}" if s.container else s.name
        base = f"{qual}()" if s.kind in ("function", "hook", "component") else qual
        used[base] = used.get(base, 0) + 1
        id_name = base if used[base] == 1 else f"{base}#{used[base]}"     # overloads keep their own chunk
        sym_meta = {**meta, **({"container": s.container} if s.container else {})}
        if s.kind in ("class", "interface", "type"):
            outline = members.get(s.name, [])
            body = source[s.start:s.end]
            text = _symbol_text(repo_name, file_path, language, s.kind, qual, s.doc,
                                (f"Members: {', '.join(outline[:60])}\n\n" if outline else "") + body)
            chunks.append(CodeChunk(
                id=_chunk_id(repo_name, file_path, id_name), text=text, chunk_type=s.kind if s.kind != "type" else "interface",
                repo_name=repo_name, repo_url=repo_url, file_path=file_path, language=language, name=qual,
                line_start=_char_to_line(s.start, offsets), line_end=_char_to_line(max(s.start, s.end - 1), offsets),
                metadata=sym_meta,
            ))
            continue
        chunks += _symbol_chunks(source, offsets, repo_name, repo_url, file_path, language, s.kind,
                                 qual, id_name, s.doc, s.start, max(s.start, s.end - 1), sym_meta)
    if not any(s.kind not in ("class", "interface", "type") for s in found) and not found:
        return None                      # nothing recognised: let the generic parser window the file
    rules = _rules_chunk(repo_name, repo_url, file_path, language, source)
    if rules:
        chunks.append(rules)
    return chunks


# ── Dispatcher ────────────────────────────────────────────────────────────────

def parse_file(
    source: str,
    repo_name: str,
    repo_url: str,
    file_path: str,
) -> list[CodeChunk]:
    """Parse a source file into indexable CodeChunk objects (syntax tree first, regex as the fallback)."""
    try:
        parsed = parse_with_syntax(source, repo_name, repo_url, file_path)
    except Exception:  # a grammar crash must not lose the file
        parsed = None
    if parsed is not None:
        return parsed
    lang = detect_language(file_path)
    if lang == "csharp":
        return parse_csharp(source, repo_name, repo_url, file_path)
    elif lang in ("typescript", "javascript"):
        return parse_typescript(source, repo_name, repo_url, file_path)
    else:
        return parse_generic(source, repo_name, repo_url, file_path)
