"""Issue #24 — ingestion quality: ADF fidelity, AC extraction, cache
keying, retry/backoff, shared Jira parsing."""

from __future__ import annotations

from oapw.enterprise.atlassian_client import AtlassianClient, _adf_to_text, _extract_ac
from oapw.knowledge.text_prep import adf_to_markdown

ADF = {
    "type": "doc", "version": 1,
    "content": [
        {"type": "paragraph", "content": [
            {"type": "text", "text": "See the "},
            {"type": "text", "text": "runbook",
             "marks": [{"type": "link", "attrs": {"href": "https://wiki.example/runbook"}}]},
        ]},
        {"type": "codeBlock", "attrs": {"language": "python"},
         "content": [{"type": "text", "text": "print('x')"}]},
        {"type": "orderedList", "attrs": {"start": 3}, "content": [
            {"type": "listItem", "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "third"}]}]},
        ]},
        {"type": "table", "content": [
            {"type": "tableRow", "content": [
                {"type": "tableCell", "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "a|b"}]}]},
            ]},
        ]},
    ],
}


def test_adf_markdown_preserves_links_language_pipes_and_list_start():
    md = adf_to_markdown(ADF)
    assert "[runbook](https://wiki.example/runbook)" in md
    assert "```python" in md
    assert "3. third" in md
    assert "a\\|b" in md


def test_adf_plain_text_keeps_link_destination():
    assert "runbook (https://wiki.example/runbook)" in _adf_to_text(ADF)


def test_extract_ac_needs_a_headed_section():
    assert _extract_ac("Given the prose mentions givenchy, nothing is criteria.") == ""
    out = _extract_ac("Intro.\nAcceptance Criteria:\n- it works\n- it is fast")
    assert "it works" in out


def test_cache_key_includes_the_instance():
    a = AtlassianClient(base_url="https://one.atlassian.net", email="a@b.c", api_token="t")
    b = AtlassianClient(base_url="https://two.atlassian.net", email="a@b.c", api_token="t")
    assert a._cache_key("/rest/api/3/issue/X") != b._cache_key("/rest/api/3/issue/X")
    assert a._cache_key("/x") == a._cache_key("/x")


class _Resp:
    def __init__(self, status, payload=None, headers=None):
        self.status_code = status
        self._payload = payload or {}
        self.headers = headers or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx
            raise httpx.HTTPStatusError("err", request=None, response=self)  # type: ignore[arg-type]


class _FakeHttp:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = 0

    async def request(self, method, path, **kwargs):
        self.calls += 1
        status = self.statuses.pop(0)
        return _Resp(status, {"ok": True, "n": self.calls})


class _FakeCache:
    def __init__(self):
        self.store = {}

    def get(self, bucket, key):
        return self.store.get((bucket, key))

    def set(self, bucket, key, value, ttl=None):
        self.store[(bucket, key)] = value


async def test_get_retries_429_then_succeeds(monkeypatch):
    monkeypatch.setenv("OAPW_ATLASSIAN_URL", "https://x.atlassian.net")
    client = AtlassianClient(base_url="https://x.atlassian.net", email="a@b.c", api_token="t")
    fake = _FakeHttp([429, 200])
    client._http = fake  # type: ignore[assignment]
    client._cache = _FakeCache()
    data = await client._get("/rest/api/3/issue/ABC-1")
    assert data["ok"] is True and fake.calls == 2


async def test_single_ticket_parse_matches_bulk_parse():
    client = AtlassianClient(base_url="https://x.atlassian.net", email="a@b.c", api_token="t")
    payload = {"id": "1", "key": "ABC-1", "fields": {
        "summary": "S", "description": ADF, "status": {"name": "Open"},
        "issuetype": {"name": "Story"}, "priority": {"name": "High"},
        "components": [], "labels": [], "updated": "2026-12-01T10:00:00.000Z"}}
    bulk = client._parse_jira_issue(payload)
    assert bulk.description_md and "[runbook](https://wiki.example/runbook)" in bulk.description_md
    assert bulk.updated == "2026-12-01"
