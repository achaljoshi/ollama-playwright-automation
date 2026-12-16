"""Reading a test mailbox (read-only): Mailpit, MailHog, Mailosaur, or any IMAP inbox.

Used by the Email checker to find the message a test expected, received after the test started.
The password/API key is kept in the OS keyring (scope ``mailbox``).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import email
import email.utils
import imaplib
import re
from email.header import decode_header, make_header
from typing import Any

import httpx

TYPES = ("mailpit", "mailhog", "mailosaur", "imap")
_LINK = re.compile(r"""https?://[^\s"'<>)]+""")


class MailboxError(RuntimeError):
    pass


def _msg(subject: str, text: str, html: str, received: str, to: str) -> dict[str, Any]:
    body = text or re.sub(r"<[^>]+>", " ", html or "")
    links = list(dict.fromkeys(_LINK.findall(html or "") + _LINK.findall(text or "")))
    return {"subject": subject, "body": re.sub(r"\s+", " ", body).strip()[:5000], "links": links[:50],
            "received": received, "to": to}


async def messages(box, secret: str, to: str, since: dt.datetime, limit: int = 10) -> list[dict[str, Any]]:
    """Messages to ``to`` received after ``since`` (UTC-aware), newest first."""
    since = since.astimezone(dt.UTC)

    def after(stamp: str) -> bool:
        try:
            t = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            return (t if t.tzinfo else t.replace(tzinfo=dt.UTC)) >= since
        except ValueError:
            return True

    async with httpx.AsyncClient(timeout=20) as c:
        if box.type == "mailpit":
            base = box.url.rstrip("/")
            r = await c.get(f"{base}/api/v1/search", params={"query": f'to:"{to}"', "limit": limit},
                            auth=("api", secret) if secret else None)
            r.raise_for_status()
            out = []
            for m in r.json().get("messages", []):
                if not after(m.get("Created", "")):
                    continue
                full = (await c.get(f"{base}/api/v1/message/{m['ID']}", auth=("api", secret) if secret else None)).json()
                out.append(_msg(full.get("Subject", ""), full.get("Text", ""), full.get("HTML", ""), m.get("Created", ""), to))
            return out
        if box.type == "mailhog":
            r = await c.get(f"{box.url.rstrip('/')}/api/v2/search", params={"kind": "to", "query": to, "limit": limit})
            r.raise_for_status()
            out = []
            for m in r.json().get("items", []):
                if not after(m.get("Created", "")):
                    continue
                headers = (m.get("Content") or {}).get("Headers", {})
                subject = str(make_header(decode_header((headers.get("Subject") or [""])[0])))
                raw = (m.get("Content") or {}).get("Body", "")
                html = raw if "<html" in raw.lower() else ""
                out.append(_msg(subject, "" if html else raw, html, m.get("Created", ""), to))
            return out
        if box.type == "mailosaur":
            if not box.server_id or not secret:
                raise MailboxError("Mailosaur needs the server id and an API key")
            r = await c.post("https://mailosaur.com/api/messages/search", auth=(secret, ""),
                             params={"server": box.server_id, "receivedAfter": since.isoformat(), "itemsPerPage": limit},
                             json={"sentTo": to})
            r.raise_for_status()
            out = []
            for m in r.json().get("items", []):
                full = (await c.get(f"https://mailosaur.com/api/messages/{m['id']}", auth=(secret, ""))).json()
                out.append(_msg(full.get("subject", ""), (full.get("text") or {}).get("body", ""),
                                (full.get("html") or {}).get("body", ""), full.get("received", ""), to))
            return out
    if box.type == "imap":
        return await asyncio.to_thread(_imap, box, secret, to, since, limit)
    raise MailboxError(f"unknown mailbox type '{box.type}'")


def _imap(box, secret: str, to: str, since: dt.datetime, limit: int) -> list[dict[str, Any]]:
    with imaplib.IMAP4_SSL(box.url, int(box.port or 993)) as m:
        m.login(box.username, secret)
        m.select("INBOX", readonly=True)
        typ, data = m.search(None, "SINCE", since.strftime("%d-%b-%Y"), "TO", f'"{to}"')
        ids = (data[0] or b"").split()[-limit:]
        out = []
        for i in reversed(ids):
            typ, raw = m.fetch(i, "(RFC822)")
            first: Any = raw[0] if raw else None
            if not isinstance(first, tuple):
                continue
            msg = email.message_from_bytes(first[1])
            date = msg.get("Date")
            when = email.utils.parsedate_to_datetime(str(date)) if date else None
            if when and when.astimezone(dt.UTC) < since:
                continue
            text = html = ""
            for part in msg.walk():
                ctype = part.get_content_type()
                payload: Any = part.get_payload(decode=True)
                if not isinstance(payload, bytes):
                    continue
                decoded = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                if ctype == "text/plain" and not text:
                    text = decoded
                elif ctype == "text/html" and not html:
                    html = decoded
            out.append(_msg(str(make_header(decode_header(msg.get("Subject", "")))), text, html,
                            when.isoformat() if when else "", to))
        return out
