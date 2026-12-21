"""Issue #16 — verification checkers must not report success for work they
did not do: unmeasured vitals, auto-created baselines, WCAG levels."""

from __future__ import annotations

import pytest
from oapw.verification.accessibility import AccessibilityReport, AccessibilityViolation
from oapw.verification.performance import PerformanceMetrics


def test_unmeasured_lcp_is_not_a_pass():
    m = PerformanceMetrics(url="https://x.test/")
    assert m.lcp_ms is None and m.cls_score is None
    with pytest.raises(AssertionError, match="unverified"):
        m.assert_lcp_under(2500)
    with pytest.raises(AssertionError, match="unverified"):
        m.assert_cls_under(0.1)
    m2 = PerformanceMetrics(url="https://x.test/", lcp_ms=3000.0, cls_score=0.05)
    with pytest.raises(AssertionError, match="exceeds"):
        m2.assert_lcp_under(2500)
    m2.assert_cls_under(0.1)
    assert "LCP=n/a" in m.summary()


def _v(vid: str, impact: str, tags: list[str]) -> AccessibilityViolation:
    return AccessibilityViolation(id=vid, impact=impact, description="d",
                                  help_url="https://x", nodes_affected=1, tags=tags)


def test_wcag_failures_use_tags_not_impact_labels():
    moderate_wcag = _v("color-contrast", "moderate", ["wcag2aa", "wcag412"])
    minor_best_practice = _v("region", "minor", ["best-practice"])
    serious_wcag22 = _v("target-size", "serious", ["wcag22aa"])
    report = AccessibilityReport(url="https://x.test/",
                                 violations=[moderate_wcag, minor_best_practice, serious_wcag22],
                                 incomplete=[_v("contrast-incomplete", "serious", ["wcag2aa"])])
    failures = report.wcag_failures()
    assert {v.id for v in failures} == {"color-contrast", "target-size"}
    with pytest.raises(AssertionError, match="WCAG violations"):
        report.assert_no_wcag_failures()
    assert report.incomplete and report.incomplete[0].id == "contrast-incomplete"
    clean = AccessibilityReport(url="https://x.test/", violations=[minor_best_practice])
    clean.assert_no_wcag_failures()


async def test_missing_baseline_is_not_a_pass(tmp_path):
    from oapw.verification.visual import VisualChecker

    class FakePage:
        async def screenshot(self, path=None, full_page=True):
            from pathlib import Path
            Path(path).write_bytes(b"\x89PNG fake")

    checker = VisualChecker(baselines_dir=tmp_path)
    diff = await checker.compare(FakePage(), "home")  # type: ignore[arg-type]
    assert diff.passed is False
    assert "no baseline" in diff.note
    assert not (tmp_path / "home.png").exists() or diff.current_path != diff.baseline_path

    opted = VisualChecker(baselines_dir=tmp_path, allow_new_baseline=True)
    diff2 = await opted.compare(FakePage(), "home")  # type: ignore[arg-type]
    assert diff2.passed is True and "baseline created" in diff2.note
