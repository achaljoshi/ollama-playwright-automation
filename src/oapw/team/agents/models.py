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


class CaseSource(BaseModel):
    """Where a case comes from: the story, a Jira ticket, a code file, a wiki page or an approved lesson."""
    tag: str = ""                           # STORY, JIRA-2, CODE-3, CONF-1, LEARNED-1, DOC-1
    kind: str = ""                          # story | jira | code | confluence | learned | document
    title: str = ""
    url: str = ""
    ref: str = ""                           # ABC-123, repo/path:L40-75 …


class DataNeed(BaseModel):
    """One piece of test data a case needs.

    ``input``: a value the test types or sends (generated from ``rule``, or written by the designer).
    ``existing``: a record that must already exist (from the run's setup or the Known test data list).
    """
    name: str
    about: str = ""
    kind: Literal["input", "existing"] = "input"
    rule: str = ""                          # for inputs: email, length:51, xss, number:1..10 … (see case_data.RULES)
    value: str = ""
    source: str = ""                        # generated | designer | setup | saved | missing

    @field_validator("kind", mode="before")
    @classmethod
    def _kind(cls, v):
        v = str(v or "input").lower()
        return "existing" if v in ("existing", "record", "lookup", "pool", "precondition") else "input"

    @field_validator("name", mode="before")
    @classmethod
    def _name(cls, v):
        import re
        return re.sub(r"[^a-z0-9]+", "_", str(v or "").strip().lower()).strip("_") or "value"

    @field_validator("value", "rule", "about", mode="before")
    @classmethod
    def _text(cls, v):
        return "" if v is None else str(v)


class TestCondition(BaseModel):
    """A behaviour or rule worth testing, with the sources that state it."""
    __test__ = False
    id: str = ""
    category: str = "happy path"
    text: str = ""
    priority: Literal["high", "medium", "low"] = "medium"
    sources: list[str] = Field(default_factory=list)

    @field_validator("priority", mode="before")
    @classmethod
    def _prio(cls, v):
        v = str(v or "medium").lower()
        return v if v in ("high", "medium", "low") else "medium"

    @field_validator("sources", mode="before")
    @classmethod
    def _tags(cls, v):
        return [v] if isinstance(v, str) else [str(x) for x in (v or [])]


class ConditionList(BaseModel):
    conditions: list[TestCondition] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)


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
    conditions: list[str] = Field(default_factory=list)   # ids of the TestConditions it covers
    sources: list[CaseSource] = Field(default_factory=list)
    data: list[DataNeed] = Field(default_factory=list)

    @field_validator("conditions", mode="before")
    @classmethod
    def _conds(cls, v):
        return [v] if isinstance(v, str) else [str(x) for x in (v or [])]

    @field_validator("sources", mode="before")
    @classmethod
    def _sources(cls, v):
        items = [v] if isinstance(v, str | dict) else list(v or [])
        return [{"tag": x} if isinstance(x, str) else x for x in items]

    @field_validator("data", mode="before")
    @classmethod
    def _data(cls, v):
        if isinstance(v, dict):                 # {"project_id": "123"} → [{"name": "project_id", "value": "123"}]
            v = [{"name": k, "value": "" if isinstance(x, dict | list) else x} for k, x in v.items()]
        return [{"name": x} if isinstance(x, str) else x for x in (v or [])]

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
    conditions: list[TestCondition] = Field(default_factory=list)   # filled in by the designer, not the model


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
    # Issue #14: which model actually judged this, and whether it was a
    # silent downgrade from the tier the intent asked for.
    model: str = ""
    downgraded: bool = False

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
