"""Jira ingestion pipeline — JQL → fetch → embed → upsert into knowledge store."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from oapw.enterprise.atlassian_client import AtlassianClient, JiraTicket, get_atlassian_client
from oapw.knowledge.vector_store import KnowledgeStore, get_knowledge_store

logger = logging.getLogger(__name__)


@dataclass
class IngestResult:
    total: int = 0
    added: int = 0
    skipped: int = 0
    errors: int = 0
    keys: set[str] = field(default_factory=set)  # keys fetched this run
    complete: bool = False  # the fetch saw the whole result set (no error, no cap hit)
    deleted: int = 0        # stale entries removed by reconciliation


class JiraIngestor:
    """Fetches Jira tickets and upserts them into the knowledge store."""

    def __init__(
        self,
        client: AtlassianClient | None = None,
        store: KnowledgeStore | None = None,
    ) -> None:
        self._client = client or get_atlassian_client()
        self._store = store or get_knowledge_store()

    def _ticket_to_doc(self, ticket: JiraTicket) -> dict:
        text_parts = [
            f"JIRA {ticket.key}: {ticket.summary}",
            f"Type: {ticket.issue_type}  Status: {ticket.status}  Priority: {ticket.priority}",
        ]
        if ticket.components:
            text_parts.append(f"Components: {', '.join(ticket.components)}")
        if ticket.labels:
            text_parts.append(f"Labels: {', '.join(ticket.labels)}")
        if ticket.description:
            text_parts.append(f"\nDescription:\n{ticket.description[:2000]}")
        if ticket.acceptance_criteria:
            text_parts.append(f"\nAcceptance Criteria:\n{ticket.acceptance_criteria}")
        return {
            "id": f"jira:{ticket.key}",
            "text": "\n".join(text_parts),
            "metadata": {
                "source": "jira",
                "jira_id": ticket.key,
                "jira_key": ticket.key,
                "title": f"JIRA {ticket.key}: {ticket.summary}",
                "url": ticket.url,
                "status": ticket.status,
                "issue_type": ticket.issue_type,
                "components": ",".join(ticket.components),
                "labels": ",".join(ticket.labels),
            },
        }

    async def ingest_ticket(self, issue_key: str) -> bool:
        """Fetch and ingest a single Jira ticket. Returns True if successful."""
        try:
            ticket = await self._client.get_jira_issue(issue_key)
            from oapw.knowledge import tickets
            await tickets.index(self._store, [tickets.jira_record(ticket)])
            logger.info("Ingested Jira ticket %s", issue_key)
            return True
        except Exception as exc:
            logger.warning("Failed to ingest %s: %s", issue_key, exc)
            return False

    async def ingest_query(
        self,
        jql: str,
        max_results: int = 0,
        progress_cb=None,
        connector_id: str = "",
        reconcile: bool = False,
        reconcile_jql: str | None = None,
        include_unstamped: bool = False,
    ) -> IngestResult:
        """Fetch all tickets matching a JQL query and ingest them.

        Streams results page-by-page so large result sets (thousands of tickets)
        are processed incrementally without holding everything in memory.

        With ``reconcile`` and a complete fetch, tickets that no longer match
        ``reconcile_jql`` (default: ``jql`` itself — pass the non-incremental
        query when ``jql`` carries an ``updated >=`` filter) are removed from
        the knowledge base, so deletions at the source propagate. A fetch error
        or a hit cap makes the run incomplete and deletes nothing.

        Args:
            jql:         JQL query string.
            max_results: Cap on total tickets to ingest. 0 (default) = no cap.
            progress_cb: Optional callable(ingested, total_so_far) for progress
                         reporting (called after each page is upserted).
        """
        result = IngestResult()
        fetch_ok = True
        try:
            async for page in self._client._iter_jira_pages(jql, page_size=100):
                if not page:
                    continue
                from oapw.knowledge import tickets
                records = []
                for issue in page:
                    record = tickets.jira_record(self._client._parse_jira_issue(issue))
                    if connector_id:
                        record.metadata["connector"] = connector_id
                    records.append(record)
                    result.keys.add(record.key)
                try:
                    await tickets.index(self._store, records)
                    result.added += len(records)
                except Exception as batch_exc:
                    logger.warning("Batch ingest failed, falling back: %s", batch_exc)
                    for record in records:
                        try:
                            await tickets.index(self._store, [record])
                            result.added += 1
                        except Exception:
                            result.errors += 1
                result.total += len(page)
                if progress_cb:
                    progress_cb(result.added, result.total)
                if max_results > 0 and result.total >= max_results:
                    break
        except Exception as exc:
            logger.error("JQL search failed: %s", exc)
            result.errors += 1
            fetch_ok = False
        capped = max_results > 0 and result.total >= max_results
        result.complete = fetch_ok and not capped
        if reconcile and result.complete:
            from oapw.knowledge import tickets
            live = result.keys
            if reconcile_jql is not None:
                try:
                    live = await self._client.list_jira_keys(reconcile_jql)
                except Exception as exc:
                    logger.warning("Deletion check skipped: key listing failed: %s", exc)
                    live = set()
            result.deleted = tickets.reconcile(
                self._store, "jira", live, connector_id=connector_id,
                include_unstamped=include_unstamped)
            if result.deleted:
                logger.info("Removed %d entries for deleted Jira tickets", result.deleted)
        return result
