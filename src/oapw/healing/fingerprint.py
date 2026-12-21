"""Element fingerprinting — produces a stable descriptor that survives UI changes.

A fingerprint captures semantic identity (role, label, text, context) rather than
structural identity (id, class, XPath). This lets the healer match an element
even after IDs change, CSS classes are renamed, or elements move in the tree.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class ElementFingerprint:
    role: str = ""
    name: str = ""           # accessible name (aria-label / label / text)
    text: str = ""           # visible text content
    label: str = ""          # associated <label> text
    placeholder: str = ""
    tag: str = ""
    input_type: str = ""     # for <input> elements
    parent_role: str = ""    # immediate parent's role
    parent_text: str = ""    # abbreviated parent text for context
    href: str = ""           # for links — path only, not domain
    testid: str = ""
    # stable class fragments (skip things that look like BEM modifiers / hashes)
    stable_classes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ElementFingerprint:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def hash(self) -> str:
        """Deterministic 32-char hex digest — used as cache sub-key."""
        key = "|".join([
            self.role, self.name, self.text, self.label,
            self.placeholder, self.tag, self.input_type, self.href,
        ])
        return hashlib.blake2b(key.encode(), digest_size=16).hexdigest()


# ── Similarity scoring ────────────────────────────────────────────────────────

_WEIGHTS = {
    "role": 3.0,
    "name": 2.5,
    "text": 2.0,
    "label": 2.0,
    "placeholder": 1.5,
    "input_type": 1.0,
    "parent_role": 0.5,
    "parent_text": 1.0,
    "tag": 0.5,
    "stable_classes": 1.0,
    "href_path": 0.5,
    "testid": 1.5,
}
def _normalise(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


# Phrase/word synonyms canonicalised before comparison so a renamed control
# ("Delete account" -> "Remove account") scores as the same intent, while a
# decoy sharing only the destructive verb ("Delete item") does not.
_PHRASE_SYNONYMS = {
    "sign in": "login",
    "log in": "login",
    "sign up": "register",
    "create account": "register",
}
_WORD_SYNONYMS = {
    "remove": "delete",
    "discard": "delete",
    "signin": "login",
    "signup": "register",
    "send": "submit",
    "confirm": "submit",
    "save": "submit",
    "dismiss": "cancel",
    "close": "cancel",
}


def _canonical(s: str) -> str:
    text = _normalise(s)
    for phrase, canon in _PHRASE_SYNONYMS.items():
        text = text.replace(phrase, canon)
    return " ".join(_WORD_SYNONYMS.get(w, w) for w in text.split())


def _text_match(a: str, b: str) -> float:
    """Returns 1.0 for exact match, 0.5 for contains, 0.0 for no match."""
    a, b = _normalise(a), _normalise(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.5
    # Synonym-aware comparison: canonical forms match exactly, or share words.
    ca, cb = _canonical(a), _canonical(b)
    if ca == cb:
        return 0.9
    # Word overlap (on canonical forms so synonyms count as the same word)
    wa, wb = set(ca.split()), set(cb.split())
    if wa & wb:
        return len(wa & wb) / max(len(wa), len(wb)) * 0.7
    return 0.0


DESTRUCTIVE_WORDS = ("delete", "remove", "discard", "submit", "pay", "purchase", "confirm payment")


def is_destructive_intent(text: str) -> bool:
    """True when the intent/target names a destructive or committing action."""
    lowered = _normalise(text)
    return any(w in lowered for w in DESTRUCTIVE_WORDS)


def _href_path(href: str) -> str:
    """Strip scheme + domain, keep path."""
    m = re.sub(r"^https?://[^/]*", "", href)
    return m or href


def fingerprint_similarity(a: ElementFingerprint, b: ElementFingerprint) -> float:
    """Return a score in [0, 1] — only counts fields populated in at least one fingerprint.

    Empty-in-both fields are excluded from both numerator and denominator so a
    partially-populated fingerprint matched against itself always scores 1.0.
    """
    score = 0.0
    applicable = 0.0

    def _add(field: str, val_a: str, val_b: str, match: float) -> None:
        nonlocal score, applicable
        if not val_a and not val_b:
            return  # skip fields that are empty in both — no signal
        w = _WEIGHTS.get(field, 0.0)
        applicable += w
        score += w * match

    _add("role", a.role, b.role, _text_match(a.role, b.role))
    _add("name", a.name, b.name, _text_match(a.name, b.name))
    _add("text", a.text, b.text, _text_match(a.text, b.text))
    _add("label", a.label, b.label, _text_match(a.label, b.label))
    _add("placeholder", a.placeholder, b.placeholder, _text_match(a.placeholder, b.placeholder))
    _add("input_type", a.input_type, b.input_type,
         1.0 if a.input_type == b.input_type else 0.0)
    _add("parent_role", a.parent_role, b.parent_role, _text_match(a.parent_role, b.parent_role))
    # Issue #26: parent context, tag and stable classes were captured but
    # never scored, so identical "Delete" buttons in different rows scored
    # as perfect matches. They carry signal now.
    _add("parent_text", a.parent_text, b.parent_text, _text_match(a.parent_text, b.parent_text))
    _add("tag", a.tag, b.tag, 1.0 if a.tag == b.tag else 0.0)
    if a.stable_classes or b.stable_classes:
        sa, sb = set(a.stable_classes), set(b.stable_classes)
        w = _WEIGHTS["stable_classes"]
        applicable += w
        score += w * (len(sa & sb) / len(sa | sb) if sa | sb else 0.0)
    _add("href_path", _href_path(a.href), _href_path(b.href),
         _text_match(_href_path(a.href), _href_path(b.href)))
    _add("testid", a.testid, b.testid, _text_match(a.testid, b.testid))

    return round(score / applicable, 4) if applicable else 0.0


# ── Fingerprint from DOM element descriptor ───────────────────────────────────

def fingerprint_from_element(el: dict[str, Any]) -> ElementFingerprint:
    """Build a fingerprint from a DOM element descriptor (output of dom.py)."""
    role = el.get("role") or el.get("tag", "")
    name = (
        el.get("aria-label")
        or el.get("label")
        or el.get("text")
        or ""
    )
    href = el.get("href", "")
    # Strip domain from href
    href_path = re.sub(r"^https?://[^/]*", "", href) if href else ""

    # Stable class fragments: skip BEM modifiers, hashes, numbers
    raw_class = el.get("class", "")
    stable = [
        c for c in raw_class.split()
        if not re.match(r"^[a-f0-9]{5,}$", c)   # skip hashes
        and not re.match(r"^\d", c)               # skip number-starting
        and len(c) > 2
    ] if raw_class else []

    return ElementFingerprint(
        role=role,
        name=name,
        text=el.get("text", "") or "",
        label=el.get("label", "") or "",
        placeholder=el.get("placeholder", "") or "",
        tag=el.get("tag", "") or "",
        input_type=el.get("type", "") or "",
        parent_role=el.get("parent_role", "") or "",
        parent_text=(el.get("parent_text", "") or "")[:80],
        href=href_path,
        testid=el.get("testid", "") or "",
        stable_classes=stable[:5],
    )


def find_best_match(
    target: ElementFingerprint,
    candidates: list[dict[str, Any]],
    threshold: float = 0.7,
    margin: float = 0.15,
) -> tuple[dict[str, Any], float] | None:
    """Find the candidate element that best matches the target fingerprint.

    Issue #4 (P1): a heal is accepted only when the best candidate clears
    ``threshold`` AND beats the runner-up by ``margin``. An ambiguous page
    (two similarly-scoring elements) fails the heal instead of silently
    acting on whichever element happens to score marginally higher.
    Destructive intents should pass ``threshold=0.85``.

    Returns (element_dict, score) or None.
    """
    scored: list[tuple[float, dict[str, Any]]] = []
    for el in candidates:
        fp = fingerprint_from_element(el)
        scored.append((fingerprint_similarity(target, fp), el))
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best_el = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0
    if best_score >= threshold and best_score - runner_up >= margin:
        return best_el, best_score
    return None
