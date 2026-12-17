"""Symbols from real syntax trees (tree-sitter), for the code knowledge base.

The official tree-sitter grammars (PyPI packages tree-sitter-c-sharp, -typescript, -javascript,
-python, -java, -go) parse each file; this module walks the tree and returns the classes, interfaces,
types, functions, methods, React components and hooks with exact start and end positions and the
comment block written right above each one. Nested functions stay inside the symbol that holds them.

``symbols()`` returns None when tree-sitter or the grammar is not installed (or the file does not
parse), and the caller falls back to the regular-expression parser.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any


@dataclass
class Symbol:
    kind: str          # class | interface | type | function | component | hook
    name: str
    start: int         # character offsets into the source (doc comment not included)
    end: int
    doc: str = ""
    container: str = ""


# grammar → (module, attribute that returns the language pointer)
_GRAMMARS = {
    "csharp": ("tree_sitter_c_sharp", "language"),
    "typescript": ("tree_sitter_typescript", "language_typescript"),
    "tsx": ("tree_sitter_typescript", "language_tsx"),
    "javascript": ("tree_sitter_javascript", "language"),
    "python": ("tree_sitter_python", "language"),
    "java": ("tree_sitter_java", "language"),
    "go": ("tree_sitter_go", "language"),
}

_CLASS = {"class_declaration", "struct_declaration", "record_declaration", "record_struct_declaration",
          "abstract_class_declaration", "class_definition", "enum_declaration", "class"}
_INTERFACE = {"interface_declaration"}
_TYPE = {"type_alias_declaration", "type_spec"}
_FUNCTION = {"method_declaration", "constructor_declaration", "local_function_statement", "function_declaration",
             "generator_function_declaration", "method_definition", "function_definition",
             "destructor_declaration", "operator_declaration"}
_FUNC_VALUES = {"arrow_function", "function_expression", "function", "generator_function"}
_COMMENTS = {"comment", "line_comment", "block_comment", "documentation_comment"}


def grammar_for(path: str) -> str | None:
    ext = Path(path).suffix.lower()
    return {".cs": "csharp", ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "tsx",
            ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
            ".py": "python", ".java": "java", ".go": "go"}.get(ext)


@cache
def _parser(grammar: str) -> Any:
    try:
        import importlib

        import tree_sitter
        module, attr = _GRAMMARS[grammar]
        lang = tree_sitter.Language(getattr(importlib.import_module(module), attr)())
        return tree_sitter.Parser(lang)
    except Exception:          # not installed, or an incompatible grammar build
        return None


def available(path: str) -> bool:
    g = grammar_for(path)
    return bool(g and _parser(g) is not None)


def _name(node: Any) -> str:
    n = node.child_by_field_name("name")
    if n is None:
        for c in node.named_children:
            if c.type in ("identifier", "type_identifier", "property_identifier", "field_identifier"):
                n = c
                break
    return n.text.decode("utf-8", "replace") if n is not None and n.text else ""


def _doc(node: Any) -> tuple[str, Any]:
    """The comment block right above ``node`` (no blank line between), and the first comment node."""
    parts: list[str] = []
    first = None
    prev, line = node.prev_named_sibling, node.start_point[0]
    while prev is not None and prev.type in _COMMENTS and prev.end_point[0] >= line - 1:
        parts.insert(0, prev.text.decode("utf-8", "replace"))
        first, line, prev = prev, prev.start_point[0], prev.prev_named_sibling
    return "\n".join(parts), first


def _func_kind(name: str, grammar: str | None) -> str:
    if name.startswith("use") and name[3:4].isupper():
        return "hook"
    if grammar in ("tsx", "javascript") and name[:1].isupper():
        return "component"
    return "function"


class _Offsets:
    """Byte offsets (tree-sitter) → character offsets (Python strings)."""

    def __init__(self, source: str, data: bytes) -> None:
        self.identity = len(source) == len(data)
        self.data = data

    def char(self, byte: int) -> int:
        return byte if self.identity else len(self.data[:byte].decode("utf-8", "ignore"))


def symbols(source: str, path: str) -> list[Symbol] | None:
    grammar = grammar_for(path)
    parser = _parser(grammar) if grammar else None
    if parser is None:
        return None
    data = source.encode("utf-8")
    try:
        tree = parser.parse(data)
    except Exception:
        return None
    if tree.root_node.has_error and tree.root_node.child_count == 0:
        return None
    offs = _Offsets(source, data)
    out: list[Symbol] = []

    def add(kind: str, name: str, node: Any, container: str, doc_node: Any = None) -> None:
        if not name:
            return
        doc, _ = _doc(doc_node or node)
        out.append(Symbol(kind, name, offs.char(node.start_byte), offs.char(node.end_byte), doc, container))

    def walk(node: Any, container: str, in_function: bool) -> None:
        for child in node.named_children:
            t = child.type
            if t == "export_statement" or t == "decorated_definition":
                inner = child.child_by_field_name("declaration") or child.child_by_field_name("definition")
                target = inner if inner is not None else child
                if target is not child:
                    _visit(target, container, in_function, doc_node=child)
                    continue
            _visit(child, container, in_function)

    def _visit(child: Any, container: str, in_function: bool, doc_node: Any = None) -> None:
        t = child.type
        if in_function:          # functions inside functions stay part of their parent
            return
        if t in _CLASS:
            name = _name(child)
            add("class", name, child, container, doc_node)
            body = child.child_by_field_name("body")
            walk(body if body is not None else child, name or container, False)
            return
        if t in _INTERFACE:
            add("interface", _name(child), child, container, doc_node)
            return
        if t in _TYPE:
            add("type", _name(child), child, container, doc_node)
            return
        if t == "type_declaration":          # Go: type X struct {...}
            for spec in child.named_children:
                if spec.type == "type_spec":
                    add("class" if any(c.type in ("struct_type", "interface_type") for c in spec.named_children)
                        else "type", _name(spec), spec, container, doc_node or child)
            return
        if t in _FUNCTION:
            name = _name(child)
            add(_func_kind(name, grammar) if not container else "function", name, child, container, doc_node)
            return
        if t in ("lexical_declaration", "variable_declaration"):
            for decl in child.named_children:
                if decl.type != "variable_declarator":
                    continue
                value = decl.child_by_field_name("value")
                if value is not None and value.type == "call_expression":     # memo(...), forwardRef(...)
                    args = value.child_by_field_name("arguments")
                    value = next((a for a in (args.named_children if args else []) if a.type in _FUNC_VALUES), None)
                if value is not None and value.type in _FUNC_VALUES:
                    name = _name(decl)
                    add(_func_kind(name, grammar), name, child, container, doc_node)
            return
        if t in ("public_field_definition", "field_definition"):   # class property holding an arrow function
            value = child.child_by_field_name("value")
            if value is not None and value.type in _FUNC_VALUES:
                add("function", _name(child), child, container, doc_node)
            return
        if t in ("namespace_declaration", "file_scoped_namespace_declaration", "module", "internal_module",
                 "declaration_list", "class_body", "block", "statement_block", "program", "compilation_unit"):
            walk(child, container, False)

    walk(tree.root_node, "", False)
    out.sort(key=lambda s: s.start)
    return out


def namespace(source: str, path: str) -> str:
    """C# namespace / Java package / Go package of a file ('' when there is none)."""
    grammar = grammar_for(path)
    parser = _parser(grammar) if grammar else None
    if parser is None:
        return ""
    tree = parser.parse(source.encode("utf-8"))
    for node in tree.root_node.named_children:
        if node.type in ("namespace_declaration", "file_scoped_namespace_declaration", "package_declaration",
                         "package_clause"):
            name = node.child_by_field_name("name")
            if name is None:
                name = next((c for c in node.named_children if c.type not in _COMMENTS), None)
            return name.text.decode("utf-8", "replace") if name is not None and name.text else ""
    return ""
