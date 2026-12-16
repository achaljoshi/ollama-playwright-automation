"""A small OpenAPI (3.x and Swagger 2.0) reader and response validator — no extra dependency.

It covers what contract checks need: operations, servers/basePath, documented responses, and a JSON
Schema subset (``$ref``, ``type`` incl. lists and ``nullable``, ``required``, ``properties``,
``items``, ``enum``, ``allOf``/``oneOf``/``anyOf``). Unknown keywords are ignored rather than
guessed, so a check never fails for a rule it does not understand.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

METHODS = ("get", "put", "post", "delete", "patch", "head", "options")
MAX_ERRORS = 12


def load(text: str) -> dict[str, Any]:
    try:
        spec = json.loads(text)
    except ValueError:
        import yaml  # type: ignore[import-untyped]
        spec = yaml.safe_load(text)
    if not isinstance(spec, dict) or not (spec.get("openapi") or spec.get("swagger")):
        raise ValueError("this is not an OpenAPI or Swagger document")
    return spec


def resolve(spec: dict[str, Any], node: Any, depth: int = 0) -> Any:
    while isinstance(node, dict) and "$ref" in node and depth < 20:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            return {}
        cur: Any = spec
        for part in ref[2:].split("/"):
            cur = cur.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(cur, dict) else {}
        node, depth = cur, depth + 1
    return node


def operations(spec: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for path, item in (spec.get("paths") or {}).items():
        item = resolve(spec, item) or {}
        shared = item.get("parameters", [])
        for method in METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            params = [resolve(spec, p) for p in [*shared, *op.get("parameters", [])]]
            out.append({"method": method.upper(), "path": path, "id": op.get("operationId", ""),
                        "params": [p for p in params if isinstance(p, dict)], "responses": op.get("responses") or {},
                        "deprecated": bool(op.get("deprecated"))})
    return out


def summary(spec: dict[str, Any]) -> list[str]:
    return sorted(f"{o['method']} {o['path']}" for o in operations(spec))


def base_path(spec: dict[str, Any]) -> tuple[str, str]:
    """(absolute server URL or "", path prefix)."""
    if spec.get("swagger"):
        host = spec.get("host", "")
        scheme = (spec.get("schemes") or ["https"])[0]
        return (f"{scheme}://{host}" if host else ""), (spec.get("basePath") or "").rstrip("/")
    servers = spec.get("servers") or []
    url = (servers[0].get("url") if servers and isinstance(servers[0], dict) else "") or ""
    if url.startswith("http"):
        p = urlparse(url)
        return f"{p.scheme}://{p.netloc}", p.path.rstrip("/")
    return "", url.rstrip("/")


def example_for(spec: dict[str, Any], param: dict[str, Any]) -> Any:
    if "example" in param:
        return param["example"]
    examples = param.get("examples")
    if isinstance(examples, dict) and examples:
        first = resolve(spec, next(iter(examples.values())))
        if isinstance(first, dict) and "value" in first:
            return first["value"]
    schema = resolve(spec, param.get("schema") or {})
    for key in ("example", "default"):
        if isinstance(schema, dict) and key in schema:
            return schema[key]
    if isinstance(schema, dict) and schema.get("enum"):
        return schema["enum"][0]
    return None


def fill(spec: dict[str, Any], op: dict[str, Any]) -> tuple[str, str] | None:
    """(path with values, query string) when every required parameter has an example; else None."""
    path = op["path"]
    query = []
    for p in op["params"]:
        where, name = p.get("in"), p.get("name", "")
        value = example_for(spec, p)
        if where == "path":
            if value is None:
                return None
            path = path.replace("{" + name + "}", str(value))
        elif where == "query" and p.get("required"):
            if value is None:
                return None
            query.append(f"{name}={value}")
        elif where == "header" and p.get("required") and name.lower() not in ("authorization", "accept"):
            return None
    return path, "&".join(query)


def documented(responses: dict[str, Any], status: int) -> bool:
    codes = {str(k).upper() for k in responses}
    return str(status) in codes or f"{str(status)[0]}XX" in codes or "DEFAULT" in codes


def response_schema(spec: dict[str, Any], responses: dict[str, Any], status: int) -> dict[str, Any] | None:
    resp = None
    for key in (str(status), f"{str(status)[0]}XX", f"{str(status)[0]}xx", "default"):
        if key in responses:
            resp = resolve(spec, responses[key])
            break
    if not isinstance(resp, dict):
        return None
    if "schema" in resp:                                   # Swagger 2.0
        return resolve(spec, resp["schema"])
    content = resp.get("content") or {}
    for ctype, media in content.items():
        if "json" in ctype and isinstance(media, dict) and media.get("schema"):
            return resolve(spec, media["schema"])
    return None


_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool}


def _type_ok(t: str, value: Any) -> bool:
    if t == "null":
        return value is None
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    expected = _TYPES.get(t)
    return expected is None or isinstance(value, expected)


def validate(spec: dict[str, Any], schema: Any, value: Any, where: str = "$", depth: int = 0) -> list[str]:
    """Problems with ``value`` against ``schema`` (empty list: it matches)."""
    schema = resolve(spec, schema)
    if not isinstance(schema, dict) or depth > 40:
        return []
    errors: list[str] = []
    if value is None and (schema.get("nullable") or schema.get("x-nullable")):
        return []
    if "allOf" in schema:
        for sub in schema["allOf"]:
            errors += validate(spec, sub, value, where, depth + 1)
    for key in ("oneOf", "anyOf"):
        if key in schema:
            options = [validate(spec, sub, value, where, depth + 1) for sub in schema[key]]
            if options and all(options):
                errors.append(f"{where}: matches none of the {key} alternatives ({options[0][0]})")
    t = schema.get("type")
    types = t if isinstance(t, list) else [t] if t else []
    if types and not any(_type_ok(x, value) for x in types):
        got = "null" if value is None else type(value).__name__
        return errors + [f"{where}: expected {'/'.join(types)}, got {got}"]
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{where}: {json.dumps(value)[:40]} is not one of {schema['enum'][:6]}")
    if isinstance(value, dict):
        for name in schema.get("required", []) or []:
            if name not in value:
                errors.append(f"{where}: missing required '{name}'")
        for name, sub in (schema.get("properties") or {}).items():
            if name in value:
                errors += validate(spec, sub, value[name], f"{where}.{name}", depth + 1)
    if isinstance(value, list) and "items" in schema:
        for i, v in enumerate(value[:25]):
            errors += validate(spec, schema["items"], v, f"{where}[{i}]", depth + 1)
            if len(errors) >= MAX_ERRORS:
                break
    return errors[:MAX_ERRORS]
