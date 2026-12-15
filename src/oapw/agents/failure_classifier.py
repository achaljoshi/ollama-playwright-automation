"""FailureClassifier — categorises a step failure so the runner can respond intelligently.

Classification drives the runner's retry strategy:
- TRANSIENT  → wait and retry the same step (backoff)
- LOCATOR    → let the self-healing resolver try again
- APP_ERROR  → page shows an error UI; stop and report
- LOGIC      → wrong input / unexpected state; replan
- ASSERT     → LLM assertion failed; replan or stop
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.async_api import Page

from oapw.agents.models import Step


class FailureType(str, Enum):
    TRANSIENT = "transient"
    LOCATOR   = "locator"
    APP_ERROR = "app_error"
    LOGIC     = "logic"
    ASSERT    = "assert"


_TRANSIENT_SIGNALS = (
    "timeout", "timed out", "network", "connection", "net::", "err_",
    "navigation", "load state",
)
_LOCATOR_SIGNALS = (
    "locator", "element", "not found", "no element", "selector",
    "locatornotfounderror", "strict mode",
)
_APP_ERROR_INDICATORS = (
    "error", "invalid", "failed", "not found", "unauthorized",
    "forbidden", "something went wrong", "please try again",
)


class FailureClassifier:
    """Fast rule-based failure classifier with optional page-content check."""

    async def classify(
        self,
        step: Step,
        error: str,
        page: "Page",
    ) -> FailureType:
        err_lower = error.lower()

        # Assertion failures are explicit
        if "assertionerror" in err_lower or step.action.value == "assert":
            return FailureType.ASSERT

        # Locator / element resolution errors
        if any(s in err_lower for s in _LOCATOR_SIGNALS):
            return FailureType.LOCATOR

        # Transient network / timing errors
        if any(s in err_lower for s in _TRANSIENT_SIGNALS):
            return FailureType.TRANSIENT

        # Check the page for visible error messages
        try:
            body_text = await page.inner_text("body", timeout=3000)
            body_lower = body_text.lower()
            if any(s in body_lower for s in _APP_ERROR_INDICATORS):
                return FailureType.APP_ERROR
        except Exception:
            pass

        return FailureType.LOGIC
