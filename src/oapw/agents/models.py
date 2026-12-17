"""Shared Pydantic models for the agent layer."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class StepAction(str, Enum):
    CLICK = "click"
    FILL = "fill"
    SELECT = "select"
    HOVER = "hover"
    NAVIGATE = "navigate"
    WAIT = "wait"
    PRESS = "press"
    SCROLL = "scroll"
    ASSERT = "assert"
    EXTRACT = "extract"


class Step(BaseModel):
    action: StepAction
    target: str | None = Field(None, description="Intent description of the element to interact with")
    value: str | None = Field(None, description="Value to fill / URL to navigate to / key to press")
    description: str = Field(..., description="Human-readable step description")


class Plan(BaseModel):
    goal: str
    steps: list[Step]
    estimated_duration_s: float = Field(default=0.0)


class LocatorStrategy(str, Enum):
    CSS = "css"
    ROLE = "role"
    TEXT = "text"
    LABEL = "label"
    PLACEHOLDER = "placeholder"
    TESTID = "testid"


class LocatorCandidate(BaseModel):
    strategy: LocatorStrategy
    value: str = Field(..., description="CSS selector / text / placeholder / testid string")
    role: str | None = Field(None, description="ARIA role — only for strategy=role")
    name: str | None = Field(None, description="Accessible name — only for strategy=role")
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)


class LocatorProposal(BaseModel):
    locators: list[LocatorCandidate]
    reasoning: str = ""


class ExtractionResult(BaseModel):
    value: Any = None
    type: Literal["string", "number", "boolean", "list"] = "string"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reasoning: str = ""


class AssertionResult(BaseModel):
    passed: bool
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    explanation: str = ""
    screenshot: Any = Field(default=None, exclude=True)  # Path | None, not serialised


class StepResult(BaseModel):
    step: Step
    success: bool
    error: str | None = None
    extracted_value: Any = None
    locator_used: str | None = None
    # Issue #4: when the step's locator came from self-healing, record how
    # confident the heal was so reviewers can discount dependent criteria.
    heal_confidence: float | None = None
    heal_strategy: str | None = None
    duration_ms: float = 0.0
    attempt: int = Field(default=1, description="Attempt number (1 = first try)")
    screenshot: Any = Field(default=None, exclude=True)  # Path | None, not serialised


# ── Run-level models ──────────────────────────────────────────────────────────

class RunStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"
    LOOP_DETECTED = "loop_detected"
    BUDGET_EXCEEDED = "budget_exceeded"


class RunResult(BaseModel):
    """Aggregated result for a full AgentRunner.run() call."""

    goal: str
    status: RunStatus
    plan: Plan
    steps_executed: list[StepResult] = Field(default_factory=list)
    error: str | None = None
    duration_ms: float = 0.0
    loop_detected: bool = False
    human_override: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == RunStatus.COMPLETED

    @property
    def failed_steps(self) -> list[StepResult]:
        return [r for r in self.steps_executed if not r.success]
