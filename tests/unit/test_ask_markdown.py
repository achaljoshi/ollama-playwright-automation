"""The Ask answer renderer (mdHtml in pages2.js): a safe markdown subset → HTML.

The renderer is plain JS with no DOM or app globals, so these tests extract
it from pages2.js and run it under node. The contract that matters: answer
text is escaped first (no markup in the answer can reach the page), and the
subset the bridge answers use — bold, code, headings, bullet/numbered lists,
paragraphs — becomes real HTML.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

PAGES2 = Path(__file__).resolve().parents[2] / "src" / "oapw" / "web" / "static" / "pages2.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _md_html(tmp_path: Path, *inputs: str) -> list[str]:
    src = PAGES2.read_text(encoding="utf-8")
    body = src.split("/* MDHTML:BEGIN", 1)[1].split("/* MDHTML:END */", 1)[0].split("*/", 1)[1]
    script = tmp_path / "mdhtml_check.js"
    script.write_text(
        body + "\nconst inputs = " + json.dumps(list(inputs)) + ";\n"
        "for (const i of inputs) console.log(JSON.stringify(mdHtml(i)));\n",
        encoding="utf-8")
    out = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return [json.loads(line) for line in out.stdout.splitlines()]


def test_answer_markup_is_escaped_never_emitted(tmp_path):
    (html,) = _md_html(tmp_path, '<script>alert(1)</script> and <img src=x onerror="pwn()">')
    assert "<script>" not in html and "<img" not in html
    assert html == "<p>&lt;script&gt;alert(1)&lt;/script&gt; and &lt;img src=x onerror=&quot;pwn()&quot;&gt;</p>"


def test_bold_and_code_spans(tmp_path):
    (html,) = _md_html(tmp_path, "A **bold** claim and `x<y` code, plus *light* emphasis.")
    assert html == "<p>A <strong>bold</strong> claim and <code>x&lt;y</code> code, plus <em>light</em> emphasis.</p>"


def test_bullet_and_numbered_lists(tmp_path):
    bullets, numbered = _md_html(
        tmp_path,
        "- **One** — first [1]\n- **Two** — second [2]",
        "1. step one\n2. step two")
    assert bullets == "<ul><li><strong>One</strong> — first [1]</li><li><strong>Two</strong> — second [2]</li></ul>"
    assert numbered == "<ol><li>step one</li><li>step two</li></ol>"


def test_headings_and_paragraphs(tmp_path):
    (html,) = _md_html(tmp_path, "Summary line.\n\n## Details\n\nA paragraph\nwrapped over lines.")
    assert html == "<p>Summary line.</p>\n<h4>Details</h4>\n<p>A paragraph wrapped over lines.</p>"


def test_ask_page_renders_answers_through_md_html():
    src = PAGES2.read_text(encoding="utf-8")
    assert "ansBox.innerHTML = mdHtml(r.answer)" in src
    assert 'class: "answer-md"' in src
