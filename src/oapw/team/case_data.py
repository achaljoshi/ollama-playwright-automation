"""Test data for designed cases: what each case needs, where each value comes from, and what is missing.

A case lists its data (``TestCase.data``). The designer asks for a *rule* for values the test types or
sends (``length:51``, ``invalid_email``, ``xss`` …) and this module makes them, because a small model
cannot count characters or be trusted to write a harmless script payload. Records that must already
exist (``kind = existing``: a project id, a customer with an open job) come from the run's setup
(Test data recipes) or the project's *Known test data* for the environment; the model's guess is never
used for them. A case with an existing record that nobody has supplied is not run blind: it is reported
as needing that value, and the owner adds it once on the run page or the Test data page.

Cases refer to values as ``{{name}}`` in steps, criteria, preconditions, the API path and the body.
"""

from __future__ import annotations

import json
import random
import re
import uuid
from datetime import date, timedelta
from typing import Any

from oapw.team.agents.models import DataNeed, TestCase

# A harmless script marker: if it ever runs, it only sets a flag the Functional agent reads afterwards.
XSS_FLAG = "__qa_xss"
_MARK = f"window.{XSS_FLAG}=1;window.__qaXssRan&&window.__qaXssRan()"
_XSS = {
    "": f'<img src=x onerror="{_MARK}">',
    "img": f'<img src=x onerror="{_MARK}">',
    "script": f"<script>{_MARK}</script>",
    "svg": f'<svg onload="{_MARK}"></svg>',
    "link": f'<a href="javascript:{_MARK}">open</a>',
    "style": f'<div onmouseover="{_MARK}">hover</div>',
}

# Shown to the designer: the rules it may ask for.
RULES = {
    "text": "a short tagged text, e.g. a name or title",
    "length:N": "text of exactly N characters (boundaries: max, max+1, min-1)",
    "empty": "an empty value",
    "spaces": "only spaces",
    "email": "a valid email address",
    "invalid_email": "an email without @",
    "phone": "a valid phone number",
    "invalid_phone": "letters in a phone number",
    "number:A..B": "a whole number between A and B (use A-1 or B+1 for out-of-range)",
    "date:today|past|future": "an ISO date",
    "uuid": "a random UUID (an id that does not exist)",
    "unicode": "accented and non-Latin letters and an emoji",
    "special": "punctuation and symbols",
    "html": "harmless formatting markup (bold, italic, a paragraph)",
    "xss": "markup that tries to run script (img onerror); variants xss:script, xss:svg, xss:link, xss:style",
    "sql": "a SQL-injection style string",
}


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")


def generate(rule: str, run_tag: str, seed: str = "") -> str | None:
    """The value for an input rule, or None when the rule is unknown. Same seed, same value."""
    r = (rule or "").strip().lower()
    rnd = random.Random(f"{run_tag}:{seed}:{r}")
    tag = run_tag or "qa"
    if r in ("text", "name", "title"):
        return f"{tag} {seed.replace('_', ' ')}".strip()
    m = re.fullmatch(r"(?:length|len|chars?):?\s*(\d{1,5})", r)
    if m:
        n = int(m.group(1))
        base = f"{tag}-"
        return (base + "x" * n)[:n] if n >= len(base) else "a" * n
    if r == "long":
        return generate("length:256", run_tag, seed)
    if r in ("empty", "blank", "none"):
        return ""
    if r in ("spaces", "whitespace"):
        return "   "
    if r == "email":
        return f"{tag}.{seed or 'user'}@example.com".replace("_", "-").lower()
    if r in ("invalid_email", "bad_email"):
        return f"{tag}.{seed or 'user'}.example.com".replace("_", "-").lower()
    if r == "phone":
        return f"+44 7700 900{rnd.randint(100, 999)}"       # a range reserved for fiction
    if r in ("invalid_phone", "bad_phone"):
        return "07ab-cd"
    m = re.fullmatch(r"(?:number|int|integer):?\s*(-?\d+)\s*\.\.\s*(-?\d+)", r)
    if m:
        lo, hi = sorted((int(m.group(1)), int(m.group(2))))
        return str(rnd.randint(lo, hi))
    if r in ("number", "int", "integer"):
        return str(rnd.randint(1, 99))
    m = re.fullmatch(r"date:?\s*(today|past|future)?", r)
    if m:
        offset = {"today": 0, "past": -rnd.randint(30, 365), "future": rnd.randint(30, 365)}[m.group(1) or "today"]
        return (date.today() + timedelta(days=offset)).isoformat()
    if r == "uuid":
        return str(uuid.UUID(int=rnd.getrandbits(128), version=4))
    if r == "unicode":
        return f"{tag} Zoë Ñúñez Ærøskøbing 测试 🚀"
    if r == "special":
        return f"{tag} !@#$%^&*()_+{{}}|:\"<>?~`"
    if r == "html":
        return f"<p><b>{tag}</b> bold and <i>italic</i> text</p>"
    m = re.fullmatch(r"xss(?::(\w+))?", r)
    if m:
        return f"{tag} " + _XSS.get(m.group(1) or "", _XSS[""])
    if r in ("sql", "sqli"):
        return "' OR '1'='1' -- "
    return None


def resolve(case: TestCase, *, env: str, setup: dict[str, str] | None = None,
            known: dict[str, tuple[str, str]] | None = None, run_tag: str = "") -> TestCase:
    """Fill each data need of ``case`` with a value and where it came from (``missing`` if nobody has it)."""
    setup = {norm(k): str(v) for k, v in (setup or {}).items() if k != "run"}
    known = {norm(k): v for k, v in (known or {}).items()}
    out: list[DataNeed] = []
    for need in case.data:
        n = need.model_copy()
        n.name = norm(n.name)
        if n.kind == "existing":
            if n.name in setup:
                n.value, n.source = setup[n.name], "setup"
            elif n.name in known:
                n.value, n.source = known[n.name][0], "saved"
                n.about = n.about or known[n.name][1]
            else:
                n.value, n.source = "", "missing"     # never the model's guess: an invented id tests nothing
        elif n.source in ("generated", "designer") and (n.value or n.rule in ("empty", "blank")):
            pass                                        # resolved at design time: keep the same value
        else:
            made = generate(n.rule, run_tag, f"{case.id}_{n.name}".lower()) if n.rule else None
            if made is not None:
                n.value, n.source = made, "generated"
            elif n.value:
                n.source = "designer"
            elif n.name in setup:
                n.value, n.source = setup[n.name], "setup"
            elif n.name in known:
                n.value, n.source = known[n.name][0], "saved"
            else:
                n.value, n.source = generate("text", run_tag, n.name) or n.name, "generated"
        out.append(n)
    return case.model_copy(update={"data": out})


def missing(case: TestCase) -> list[DataNeed]:
    return [d for d in case.data if d.source == "missing"]


def values(case: TestCase) -> dict[str, str]:
    return {d.name: d.value for d in case.data if d.source != "missing"}


_VAR = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_ -]*)\s*\}\}")


def fill(text: str, vals: dict[str, str]) -> str:
    """Replace ``{{name}}`` with its value; unknown names are left as they are."""
    lookup = {norm(k): v for k, v in vals.items()}
    return _VAR.sub(lambda m: lookup.get(norm(m.group(1)), m.group(0)), text or "")


def _fill_any(value: Any, vals: dict[str, str]) -> Any:
    if isinstance(value, str):
        return fill(value, vals)
    if isinstance(value, list):
        return [_fill_any(v, vals) for v in value]
    if isinstance(value, dict):
        return {k: _fill_any(v, vals) for k, v in value.items()}
    return value


def apply(case: TestCase, extra: dict[str, str] | None = None) -> TestCase:
    """The case with every ``{{name}}`` filled from its data (and ``extra``, e.g. the run's setup values)."""
    vals = {**(extra or {}), **values(case)}
    upd: dict[str, Any] = {
        "title": fill(case.title, vals), "preconditions": fill(case.preconditions, vals),
        "steps": [fill(s, vals) for s in case.steps], "criteria": [fill(c, vals) for c in case.criteria],
    }
    if case.api is not None:
        upd["api"] = case.api.model_copy(update={"path": fill(case.api.path, vals),
                                                 "body": _fill_any(case.api.body, vals)})
    return case.model_copy(update=upd)


def describe(case: TestCase) -> str:
    """'Test data: customer_id = 123 (a customer with an open order); note = <generated>' for the agents."""
    parts = []
    for d in case.data:
        if d.source == "missing":
            continue
        shown = d.value if len(d.value) <= 120 else d.value[:117] + "…"
        parts.append(f"{d.name} = {json.dumps(shown) if shown.strip() != shown or not shown else shown}"
                     + (f" ({d.about})" if d.about else ""))
    return ("Test data: " + "; ".join(parts)) if parts else ""


def needs_note(need: list[DataNeed], env: str) -> str:
    names = ", ".join(f"{d.name}" + (f" ({d.about})" if d.about else "") for d in need)
    return (f"not run: needs test data {names}. Add the value for {env} on the run page "
            "(Test data needed) or on the Test data page, then run it again.")


def has_xss(case: TestCase) -> bool:
    return any(d.rule.lower().startswith("xss") for d in case.data)


def prepare(ctx: Any, case: TestCase) -> tuple[TestCase, list[DataNeed]]:
    """At run time: resolve the case's data again (values saved since the design count), fill it in.

    Returns the filled case and the data still missing. Existing records are looked up afresh; inputs
    keep the value generated at design time, so a re-run sends the same thing.
    """
    from oapw.project import current
    from oapw.team.agents.testdata import setup_vars
    project = current()
    setup = setup_vars(ctx.task.id)
    known = project.known_for(ctx.env.name) if project else {}
    case = resolve(case, env=ctx.env.name, setup=setup, known=known, run_tag=f"qa-{ctx.task.id.lower()}")
    return apply(case, {k: v for k, v in setup.items() if k != "run"}), missing(case)


XSS_BINDING = "__qaXssRan"


def xss_marker_script() -> str:
    """Page script the payloads call if they ever run (exposed by the Functional agent)."""
    return f"window.{XSS_FLAG}=1;window.{XSS_BINDING}&&window.{XSS_BINDING}()"
