"""Issue #29 — hygiene hardening: legacy reports escape markup, dangerous
URL schemes are inert, and zip members are size-capped before reading."""

from __future__ import annotations

import io
import zipfile

import pytest
from oapw.reporting.builder import RunReport, StepReport, _render_html


def test_legacy_report_escapes_markup_and_blocks_javascript_url(tmp_path):
    report = RunReport(
        goal="<script>alert(1)</script>", env="qa", url="javascript:alert(1)",
        mode="step", status="passed", duration_seconds=1.0,
        steps=[StepReport(action="click", description="<img src=x onerror=alert(1)>",
                          passed=True, error="<b>boom</b>")])
    html = _render_html(report, tmp_path)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html and "&lt;img" in html and "&lt;b&gt;boom" in html
    assert 'href="javascript:' not in html and 'href="#"' in html


def test_zip_member_over_cap_rejected_before_reading():
    from oapw.knowledge.documents import DocumentError, extract_text
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", " " * (33 * 1024 * 1024))
    with pytest.raises(DocumentError, match="decompresses to"):
        extract_text("bomb.docx", buf.getvalue(), rich=False)
