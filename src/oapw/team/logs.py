"""Reading an environment's server logs for a time window (read-only).

Supported: Azure Application Insights (KQL), Seq, Elasticsearch / OpenSearch, Grafana Loki. The
access key lives in the OS keyring (``logs-<env>``). Only errors and exceptions are fetched, and only
for the few minutes a failed test ran.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import httpx

PROVIDERS = ("appinsights", "seq", "elastic", "loki")


class LogsError(RuntimeError):
    pass


def _utc(local_iso: str, shift_s: int = 0) -> dt.datetime:
    t = dt.datetime.fromisoformat(local_iso)
    if t.tzinfo is None:
        t = t.astimezone()                       # the board stores local time
    return (t + dt.timedelta(seconds=shift_s)).astimezone(dt.UTC)


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


async def fetch(source, key: str, start_local: str, end_local: str, limit: int = 20) -> list[dict[str, Any]]:
    """Errors between two board timestamps (with a margin): [{time, level, message, where}]."""
    start, end = _utc(start_local, -30), _utc(end_local, 60)
    async with httpx.AsyncClient(timeout=30) as c:
        if source.type == "appinsights":
            if not source.app_id or not key:
                raise LogsError("Application Insights needs the application id and an API key")
            q = (f"union exceptions, (traces | where severityLevel >= 3), (requests | where success == false) "
                 f"| where timestamp between (datetime({_iso(start)}) .. datetime({_iso(end)})) "
                 + (f"| where {source.query} " if source.query else "")
                 + f"| project timestamp, itemType, message=coalesce(outerMessage, message, name), "
                   f"where=coalesce(operation_Name, cloud_RoleName) | order by timestamp asc | take {limit}")
            r = await c.post(f"https://api.applicationinsights.io/v1/apps/{source.app_id}/query",
                             headers={"x-api-key": key}, json={"query": q})
            r.raise_for_status()
            table = (r.json().get("tables") or [{}])[0]
            cols = [col["name"] for col in table.get("columns", [])]
            rows = [dict(zip(cols, row, strict=False)) for row in table.get("rows", [])]
            return [{"time": x.get("timestamp", ""), "level": x.get("itemType", ""), "message": str(x.get("message", ""))[:500],
                     "where": x.get("where", "")} for x in rows]
        if source.type == "seq":
            flt = "@Level in ['Error', 'Fatal']" + (f" and ({source.query})" if source.query else "")
            r = await c.get(f"{source.url.rstrip('/')}/api/events", headers={"X-Seq-ApiKey": key} if key else {},
                            params={"count": limit, "fromDateUtc": _iso(start), "toDateUtc": _iso(end), "filter": flt,
                                    "render": "true"})
            r.raise_for_status()
            return [{"time": e.get("Timestamp", ""), "level": e.get("Level", ""),
                     "message": (e.get("RenderedMessage") or "")[:300] + (" | " + e["Exception"][:300] if e.get("Exception") else ""),
                     "where": next((p["Value"] for p in e.get("Properties", []) if p.get("Name") in ("RequestPath", "SourceContext")), "")}
                    for e in r.json()]
        if source.type == "elastic":
            query = source.query or "level:(error OR fatal OR ERROR OR FATAL) OR log.level:(error OR fatal)"
            body = {"size": limit, "sort": [{"@timestamp": "asc"}], "query": {"bool": {
                "filter": [{"range": {"@timestamp": {"gte": _iso(start), "lte": _iso(end)}}}],
                "must": [{"query_string": {"query": query}}]}}}
            r = await c.post(f"{source.url.rstrip('/')}/{source.index or '*'}/_search",
                             headers={"Authorization": f"ApiKey {key}"} if key else {}, json=body)
            r.raise_for_status()
            out = []
            for h in r.json().get("hits", {}).get("hits", []):
                s = h.get("_source", {})
                level = s.get("level") or (s.get("log") or {}).get("level", "")
                msg = s.get("message") or (s.get("error") or {}).get("message", "") or str(s)[:300]
                out.append({"time": s.get("@timestamp", ""), "level": level, "message": str(msg)[:500],
                            "where": (s.get("service") or {}).get("name", "") if isinstance(s.get("service"), dict) else ""})
            return out
        if source.type == "loki":
            selector = source.query or '{job=~".+"}'
            r = await c.get(f"{source.url.rstrip('/')}/loki/api/v1/query_range",
                            headers={"Authorization": f"Bearer {key}"} if key else {},
                            params={"query": f'{selector} |~ "(?i)(error|exception|fatal)"', "limit": limit,
                                    "start": str(int(start.timestamp() * 1e9)), "end": str(int(end.timestamp() * 1e9)),
                                    "direction": "forward"})
            r.raise_for_status()
            out = []
            for stream in r.json().get("data", {}).get("result", []):
                where = ",".join(f"{k}={v}" for k, v in list((stream.get("stream") or {}).items())[:2])
                for ts, line in stream.get("values", []):
                    out.append({"time": _iso(dt.datetime.fromtimestamp(int(ts) / 1e9, dt.UTC)), "level": "error",
                                "message": line[:500], "where": where})
            return sorted(out, key=lambda x: x["time"])[:limit]
    raise LogsError(f"unknown log source '{source.type}'")


async def test_connection(source, key: str) -> str:
    now = dt.datetime.now().isoformat(timespec="seconds")
    before = (dt.datetime.now() - dt.timedelta(hours=1)).isoformat(timespec="seconds")
    found = await fetch(source, key, before, now, limit=5)
    return f"connected: {len(found)} error(s) in the last hour"
