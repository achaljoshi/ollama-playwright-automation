"""Structured outputs the agents ask the model for. Lenient defaults: small models omit fields."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class ApiCheck(BaseModel):
    method: str = "GET"
    path: str = "/"
    service: str = ""                       # empty = the project's main API service
    body: dict | list | None = None
    expected_status: list[int] = Field(default_factory=lambda: [200])
    expect_fields: list[str] = Field(default_factory=list)   # dot paths that must exist in a JSON body
    max_ms: int | None = None

    @field_validator("expected_status", mode="before")
    @classmethod
    def _as_list(cls, v):
        if v is None or v == "":
            return [200]
        return [int(x) for x in (v if isinstance(v, list) else [v])]

    @field_validator("method")
    @classmethod
    def _upper(cls, v: str) -> str:
        return (v or "GET").upper()


class EmailCheck(BaseModel):
    """An email the case expects the application to send (checked in the test mailbox)."""
    to: str = ""                            # address, or "{user}" for the case's test user
    subject_contains: str = ""
    body_contains: list[str] = Field(default_factory=list)
    link_contains: str = ""                 # a link in the email to open, e.g. "/reset-password"

    @field_validator("body_contains", mode="before")
    @classmethod
    def _as_list(cls, v):
        return [v] if isinstance(v, str) and v else (v or [])


class TestCase(BaseModel):
    __test__ = False                        # not a pytest class
    id: str = ""
    title: str
    type: Literal["functional", "api"] = "functional"
    priority: Literal["high", "medium", "low"] = "medium"
    role: str = ""                          # persona role needed ("" = any / none)
    preconditions: str = ""
    steps: list[str] = Field(default_factory=list)
    criteria: list[str] = Field(default_factory=list)
    api: ApiCheck | None = None
    email: EmailCheck | None = None
    kb_refs: list[str] = Field(default_factory=list)

    @field_validator("priority", mode="before")
    @classmethod
    def _prio(cls, v):
        v = str(v or "medium").lower()
        return v if v in ("high", "medium", "low") else "medium"

    @field_validator("type", mode="before")
    @classmethod
    def _type(cls, v):
        v = str(v or "functional").lower()
        return "api" if "api" in v else "functional"


class TestDesign(BaseModel):
    __test__ = False
    summary: str = ""
    cases: list[TestCase] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)


class Readiness(BaseModel):
    """The orchestrator's Definition of Ready check."""
    ready: bool = True
    focus: str = ""                         # one line: what this task is really about
    test_types: list[str] = Field(default_factory=lambda: ["functional", "api"])
    missing: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)


class CriterionJudgment(BaseModel):
    verdict: Literal["passed", "failed", "unverified"] = "unverified"
    confidence: float = 0.0
    explanation: str = ""

    @field_validator("verdict", mode="before")
    @classmethod
    def _verdict(cls, v):
        v = str(v or "").lower()
        if v in ("pass", "passed", "true", "yes"):
            return "passed"
        if v in ("fail", "failed", "false", "no"):
            return "failed"
        return "unverified"


class ReviewJudgment(CriterionJudgment):
    classification: Literal["none", "real_bug", "test_defect", "env_issue", "data_issue", "unclear"] = "none"

    @field_validator("classification", mode="before")
    @classmethod
    def _cls(cls, v):
        v = str(v or "none").lower().replace(" ", "_")
        allowed = ("none", "real_bug", "test_defect", "env_issue", "data_issue", "unclear")
        return v if v in allowed else "unclear"
