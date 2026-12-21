"""Code repository ingestion pipeline.

Clones / pulls git repos, parses source files with language-aware chunkers,
and upserts both file-summary and function-level chunks into the knowledge store.

Incremental sync: tracks the last-indexed commit SHA per repo in L2 cache.
On re-sync only files changed since that SHA are re-indexed.

Usage (CLI):
  oapw kb sync --repo https://bitbucket.org/workspace/backend
  oapw kb sync --repo https://bitbucket.org/workspace/frontend --repo https://...

Programmatic:
  ingestor = CodeIngestor()
  ingestor.add_repo("https://bitbucket.org/workspace/backend", branch="main")
  result = await ingestor.sync_all()
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from oapw.enterprise.code_parser import CodeChunk, parse_file
from oapw.enterprise.connectors.bitbucket import (
    build_auth_url,
    load_credential,
    repo_slug,
)
from oapw.knowledge.vector_store import KnowledgeStore, get_knowledge_store

logger = logging.getLogger(__name__)

# File extensions to index (skip binaries, lockfiles, etc.)
_INDEXABLE_EXTENSIONS = {
    ".cs", ".ts", ".tsx", ".js", ".jsx",
    ".py", ".go", ".java", ".kt",
    ".md", ".txt",
}
_SKIP_DIRS = {
    # dependency / build artefacts
    "node_modules", ".git", "bin", "obj", "dist", "build",
    "__pycache__", ".next", "coverage", ".vscode", ".idea",
    "packages", "vendor", "target",
    # auto-generated — no business-logic value for KB
    "Migrations", "migrations",          # EF Core / Alembic DB migrations
    "Generated", "generated",
    "wwwroot",                           # static web assets
    "TestResults", "test-results",
    ".turbo", ".cache",
}
_MAX_FILE_BYTES = 300_000   # skip minified / generated files > 300 KB
_MAX_FILE_LINES = 3_000     # skip monster auto-generated files (e.g. snapshots)
_BATCH_SIZE = 20            # docs per ChromaDB upsert batch


@dataclass
class RepoConfig:
    url: str                          # clone URL (HTTPS)
    branch: str = "main"
    name: str = ""                    # override auto-detected slug
    username: str = ""                # Bitbucket username for auth
    local_path: Path | None = None    # if already cloned, skip git clone
    local_sha: str = ""                # commit the local_path mirror represents (non-git mirrors, e.g. Bitbucket REST sync)
    token_url: str = field(default="", repr=False)   # pre-authenticated clone URL (GitHub/GitLab/Bitbucket token)

    def __post_init__(self) -> None:
        if not self.name:
            self.name = repo_slug(self.url)


@dataclass
class SyncResult:
    repo_name: str
    files_indexed: int = 0
    chunks_added: int = 0
    files_skipped: int = 0
    errors: int = 0
    sha: str = ""
    error: str = ""                  # why the repository could not be updated (secrets removed)
    files_deleted: int = 0           # files whose chunks were removed (deleted/renamed away)
    chunks_deleted: int = 0          # stale chunks removed (vanished symbols, deleted files)
    full_sync: bool = False          # every file was re-indexed (first sync, or the diff was unusable)


class CodeIngestor:
    """Clones repos, parses source files, and upserts code chunks into ChromaDB."""

    def __init__(self, store: KnowledgeStore | None = None, cache=None) -> None:
        self._store = store or get_knowledge_store()
        self._cache = cache
        self._repos: list[RepoConfig] = []

    def _get_cache(self):
        if self._cache is None:
            from oapw.cache.manager import get_cache
            self._cache = get_cache()
        return self._cache

    def _repos_dir(self) -> Path:
        from oapw.core.config import get_config
        d = get_config().data_dir / "repos"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def add_repo(
        self,
        url: str,
        branch: str = "main",
        name: str = "",
        username: str = "",
        token_url: str = "",
    ) -> CodeIngestor:
        """Register a repository for syncing. Returns self for chaining."""
        self._repos.append(RepoConfig(url=url, branch=branch, name=name, username=username, token_url=token_url))
        return self

    # ── Git helpers ───────────────────────────────────────────────────────────

    def _run_git(self, args: list[str], cwd: Path | None = None) -> str:
        result = subprocess.run(
            ["git"] + args,
            capture_output=True,
            text=True,
            cwd=str(cwd) if cwd else None,
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()}")
        return result.stdout.strip()

    def _auth_url(self, repo: RepoConfig) -> str:
        """Return an authenticated clone URL if credentials are available.

        SSH URLs (git@bitbucket.org:...) are returned as-is — the local SSH
        key handles authentication transparently.
        """
        # SSH URLs need no credential injection
        if repo.url.startswith("git@") or repo.url.startswith("ssh://"):
            return repo.url
        if repo.token_url:
            return repo.token_url
        if not repo.username:
            return repo.url
        password = load_credential(repo.username)
        if not password:
            logger.warning("No Bitbucket credentials for user %s — trying unauthenticated", repo.username)
            return repo.url
        return build_auth_url(repo.url, repo.username, password)

    def _ensure_local_repo(self, repo: RepoConfig) -> Path:
        """Clone the repo if not present; pull if it is. Returns local path."""
        if repo.local_path is not None and repo.local_path.exists():
            return repo.local_path          # a mirror maintained elsewhere (e.g. Bitbucket REST sync)
        local = self._repos_dir() / repo.name
        if local.exists():
            logger.info("Updating %s ...", repo.name)
            # Fetch from the configured address (with its token), not whatever an old clone's origin points
            # at: hosts move (e.g. Bitbucket's SSH host) and clones made over SSH break when they do.
            auth_url = self._auth_url(repo)
            self._run_git(["fetch", "--quiet", auth_url, f"+refs/heads/{repo.branch}:refs/remotes/origin/{repo.branch}"],
                          cwd=local)
            self._run_git(["remote", "set-url", "origin", repo.url], cwd=local)     # no token at rest
            try:
                self._run_git(["checkout", repo.branch, "--quiet"], cwd=local)
            except RuntimeError:
                self._run_git(["checkout", "-b", repo.branch, f"origin/{repo.branch}", "--quiet"], cwd=local)
            # This clone is a read-only cache of the remote: follow it exactly.
            self._run_git(["reset", "--hard", "--quiet", f"origin/{repo.branch}"], cwd=local)
        else:
            logger.info("Cloning %s → %s ...", repo.url, local)
            auth_url = self._auth_url(repo)
            try:
                self._run_git([
                    "clone", "--branch", repo.branch,
                    "--depth", "500",        # shallow clone for speed
                    "--no-single-branch",    # fetch all remote branches (allows switching later)
                    "--quiet",
                    auth_url, str(local),
                ])
            except Exception:
                # Issue #20: a failed clone must not leave a .git/config
                # holding the credential-bearing URL behind.
                shutil.rmtree(local, ignore_errors=True)
                raise
            # No token at rest: origin goes back to the clean URL at once.
            self._run_git(["remote", "set-url", "origin", repo.url], cwd=local)
        return local

    def _current_sha(self, local: Path, repo: RepoConfig | None = None) -> str:
        if not (local / ".git").exists():
            return repo.local_sha if repo else ""       # non-git mirror: the sync that built it knows the commit
        return self._run_git(["rev-parse", "HEAD"], cwd=local)

    def _diff_files(self, local: Path, since_sha: str) -> tuple[list[str], list[str], bool]:
        """(changed, deleted, ok) between ``since_sha`` and HEAD, from ``git diff --name-status``.

        Renames count as delete-old + change-new. ``ok`` is False when the diff
        cannot be computed (rewritten history, shallow clone missing the old
        SHA): the caller must then do a full sync — treating a failed diff as
        "nothing changed" would silently freeze the index.
        """
        try:
            output = self._run_git(
                ["diff", "--name-status", "-M", since_sha, "HEAD"], cwd=local
            )
        except Exception as exc:
            logger.warning("git diff since %s failed (%s); falling back to a full sync", since_sha[:8], exc)
            return [], [], False
        changed: list[str] = []
        deleted: list[str] = []
        for line in output.splitlines():
            parts = line.split("\t")
            if not parts or not parts[0]:
                continue
            status = parts[0][0]
            if status in ("R", "C") and len(parts) >= 3:
                if status == "R":
                    deleted.append(parts[1])
                changed.append(parts[2])
            elif status == "D" and len(parts) >= 2:
                deleted.append(parts[1])
            elif len(parts) >= 2:
                changed.append(parts[1])
        return changed, deleted, True

    def _changed_files(self, local: Path, since_sha: str) -> list[str]:
        changed, _deleted, _ok = self._diff_files(local, since_sha)
        return changed

    def _state_key(self, repo: RepoConfig) -> str:
        # Parser version and Voyage layout are part of the key: a repo indexed by an
        # older parser/layout is re-indexed in full. URL + branch keep two repos that
        # share a slug (or one repo on two branches) from sharing sync state.
        from oapw.enterprise.code_parser import PARSER_VERSION
        from oapw.knowledge.embeddings import backend
        return (f"{repo.url}@{repo.branch}"
                + (f":p{PARSER_VERSION}" if PARSER_VERSION > 1 else "")
                + (":voyage" if backend() == "voyage" else ""))

    def _state_path(self) -> Path:
        from oapw.core.config import get_config
        return Path(get_config().data_dir) / "code_sync_state.json"

    def _load_state(self) -> dict:
        import json
        try:
            data = json.loads(self._state_path().read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _last_sha_key(self, repo_name: str) -> str:
        from oapw.enterprise.code_parser import PARSER_VERSION
        from oapw.knowledge.embeddings import backend
        return (f"code:last_sha:{repo_name}" + (f":p{PARSER_VERSION}" if PARSER_VERSION > 1 else "")
                + (":voyage" if backend() == "voyage" else ""))

    def _get_last_sha(self, repo: RepoConfig) -> str | None:
        """The last fully-indexed SHA, from durable state (never a TTL'd cache).

        Sync state in the 30-day LLM cache meant an idle month silently turned
        the next sync into a full one; the JSON state file has no expiry.
        Falls back once to the legacy cache entry and migrates it.
        """
        state = self._load_state()
        entry = state.get(self._state_key(repo)) or {}
        sha = str(entry.get("sha") or "")
        if sha:
            return sha
        try:
            legacy = self._get_cache().get_llm(self._last_sha_key(repo.name))
        except Exception:
            legacy = None
        if legacy:
            self._set_last_sha(repo, str(legacy))
            return str(legacy)
        return None

    def indexed_sha(self, repo: RepoConfig) -> str | None:
        """The last fully-indexed commit SHA for ``repo`` (None if never indexed)."""
        return self._get_last_sha(repo)

    def _set_last_sha(self, repo: RepoConfig, sha: str) -> None:
        import json
        state = self._load_state()
        state[self._state_key(repo)] = {"sha": sha, "repo": repo.name, "branch": repo.branch}
        path = self._state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)

    # ── File walking ──────────────────────────────────────────────────────────

    def _should_index(self, rel_path: str, abs_path: Path) -> bool:
        parts = Path(rel_path).parts
        if any(p in _SKIP_DIRS for p in parts):
            return False
        if Path(rel_path).suffix.lower() not in _INDEXABLE_EXTENSIONS:
            return False
        try:
            if abs_path.stat().st_size > _MAX_FILE_BYTES:
                logger.debug("Skipping large file: %s", rel_path)
                return False
        except OSError:
            return False
        # Skip files that exceed the line limit (e.g. EF Core snapshots)
        try:
            with abs_path.open("rb") as fh:
                lines = fh.read().count(b"\n")
            if lines > _MAX_FILE_LINES:
                logger.debug("Skipping high-line-count file (%d lines): %s", lines, rel_path)
                return False
        except OSError:
            return False
        return True

    def _walk_repo(self, local: Path) -> list[Path]:
        """Yield all indexable files in the repo."""
        result: list[Path] = []
        for p in local.rglob("*"):
            if p.is_file():
                rel = str(p.relative_to(local))
                if self._should_index(rel, p):
                    result.append(p)
        return result

    # ── Core sync logic ───────────────────────────────────────────────────────

    def _file_chunk_ids(self, repo: RepoConfig, rel_path: str) -> list[str]:
        try:
            got = self._store._get_collection().get(
                where={"$and": [{"repo_name": repo.name}, {"file_path": rel_path}]}, include=[])
            return list(got.get("ids") or [])
        except Exception:
            return []

    def _delete_file_chunks(self, repo: RepoConfig, rel_path: str) -> int:
        """Remove every chunk of a file that is gone (deleted, renamed away, unindexable)."""
        ids = self._file_chunk_ids(repo, rel_path)
        return self._store.delete_ids(ids) if ids else 0

    async def _ingest_file(
        self, abs_path: Path, repo: RepoConfig, local: Path
    ) -> tuple[int, int, int]:
        """Parse and upsert one file. Returns (chunks_added, errors, stale_chunks_removed).

        Chunk ids embed symbol names, so re-ingesting must delete chunks of
        symbols that no longer exist — otherwise renamed/removed code stays
        searchable forever. Stale chunks are removed only after the new ones
        landed cleanly; a failed embedding keeps the old chunks and counts as
        an error so the sync retries the file next time.
        """
        rel_path = str(abs_path.relative_to(local))
        try:
            source = abs_path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            logger.debug("Cannot read %s: %s", rel_path, exc)
            return 0, 1, 0

        try:
            # Run parse_file in a thread with a 10-second timeout to guard
            # against catastrophic regex backtracking on complex files.
            loop = asyncio.get_event_loop()
            chunks: list[CodeChunk] = await asyncio.wait_for(
                loop.run_in_executor(
                    None, parse_file, source, repo.name, repo.url, rel_path
                ),
                timeout=10.0,
            )
        except TimeoutError:
            logger.warning("Parse timeout (>10s), skipping: %s", rel_path)
            return 0, 1, 0
        except Exception as exc:
            logger.warning("Parse error %s: %s", rel_path, exc)
            return 0, 1, 0

        docs = [c.to_kb_doc() for c in chunks]
        # Upsert in batches to avoid overwhelming the embedding service
        added = 0
        errors = 0
        for i in range(0, len(docs), _BATCH_SIZE):
            batch = docs[i:i + _BATCH_SIZE]
            try:
                await self._store.add_batch(batch)
                added += len(batch)
            except Exception as exc:
                logger.warning("Batch upsert failed for %s: %s", rel_path, exc)
                # Fall back to individual adds; failures are errors, not silence —
                # the file must be retried, and its old chunks must survive until then.
                for doc in batch:
                    try:
                        await self._store.add(doc["id"], doc["text"], doc["metadata"])
                        added += 1
                    except Exception:
                        errors += 1

        removed = 0
        if not errors:
            new_ids = {d["id"] for d in docs}
            stale = [i for i in self._file_chunk_ids(repo, rel_path) if i not in new_ids]
            if stale:
                removed = self._store.delete_ids(stale)
        return added, errors, removed

    async def sync_repo(self, repo: RepoConfig) -> SyncResult:
        """Clone / pull one repo and re-index changed files."""
        result = SyncResult(repo_name=repo.name)
        try:
            local = self._ensure_local_repo(repo)
        except Exception as exc:
            message = re.sub(r"//[^/@\s]+@", "//***@", str(exc))          # never show a token
            logger.error("Failed to clone/pull %s: %s", repo.url, message)
            result.errors += 1
            result.error = message[:300]
            return result

        current_sha = self._current_sha(local, repo)
        last_sha = self._get_last_sha(repo)
        result.sha = current_sha

        if last_sha and current_sha and last_sha == current_sha:
            logger.info("%s: already up-to-date at %s", repo.name, current_sha[:8])
            return result

        full = True
        deleted_paths: list[str] = []
        files_to_index: list[Path] = []
        if last_sha and last_sha != current_sha and (local / ".git").exists():
            changed, deleted_paths, ok = self._diff_files(local, last_sha)
            if ok:
                full = False
                logger.info("%s: %d changed, %d deleted files since %s",
                            repo.name, len(changed), len(deleted_paths), last_sha[:8])
                for f in changed:
                    if self._should_index(f, local / f):
                        files_to_index.append(local / f)
                    elif (local / f).exists():
                        deleted_paths.append(f)   # grew past the limits / moved under a skipped dir
            else:
                logger.warning("%s: diff unusable; re-indexing every file", repo.name)
        if full:
            logger.info("%s: full sync, indexing all files ...", repo.name)
            files_to_index = self._walk_repo(local)
        result.full_sync = full

        for abs_path in files_to_index:
            added, errs, removed = await self._ingest_file(abs_path, repo, local)
            if added > 0:
                result.files_indexed += 1
                result.chunks_added += added
            result.chunks_deleted += removed
            if errs:
                result.errors += errs

        if result.errors:
            # The stored SHA must not advance past work that failed: the next sync
            # re-diffs from the old SHA and retries the failed files.
            logger.warning("%s: %d errors; keeping last indexed SHA at %s for retry",
                           repo.name, result.errors, (last_sha or "none")[:8])
            return result

        if full:
            # Reconcile: chunks of files that no longer exist (deleted, renamed,
            # or left behind by an older index) are removed.
            live = {str(p.relative_to(local)) for p in files_to_index}
            try:
                got = self._store._get_collection().get(
                    where={"repo_name": repo.name}, include=["metadatas"])
                stale = [doc_id for doc_id, meta in zip(got.get("ids") or [], got.get("metadatas") or [], strict=False)
                         if str((meta or {}).get("file_path") or "") not in live]
                if stale:
                    result.chunks_deleted += self._store.delete_ids(stale)
                    result.files_deleted += len({str((m or {}).get("file_path") or "")
                                                 for m in (got.get("metadatas") or [])
                                                 if str((m or {}).get("file_path") or "") not in live})
            except Exception as exc:
                logger.warning("%s: deletion reconciliation failed: %s", repo.name, exc)
                result.errors += 1
                return result
        else:
            for rel_path in deleted_paths:
                removed = self._delete_file_chunks(repo, rel_path)
                if removed:
                    result.files_deleted += 1
                    result.chunks_deleted += removed

        if current_sha:
            self._set_last_sha(repo, current_sha)
        logger.info(
            "%s: indexed %d files, %d chunks, removed %d stale chunks, %d errors",
            repo.name, result.files_indexed, result.chunks_added, result.chunks_deleted, result.errors,
        )
        return result

    async def sync_files(self, repo: RepoConfig, local: Path, changed: list[str],
                         deleted: list[str], new_sha: str) -> SyncResult:
        """Index only ``changed`` files under ``local`` and purge ``deleted`` ones.

        The incremental counterpart of :meth:`sync_repo` for callers that know
        the change set without git (e.g. the Bitbucket REST diffstat mirror):
        unchanged files are not re-parsed or re-embedded. The stored SHA
        advances only on a clean run, mirroring ``sync_repo``.
        """
        result = SyncResult(repo_name=repo.name, sha=new_sha, full_sync=False)
        for rel_path in changed:
            abs_path = local / rel_path
            if not abs_path.is_file():
                continue
            if not self._should_index(rel_path, abs_path):
                deleted.append(rel_path)      # grew past the limits / skipped dir
                continue
            added, errs, removed = await self._ingest_file(abs_path, repo, local)
            if added > 0:
                result.files_indexed += 1
                result.chunks_added += added
            result.chunks_deleted += removed
            result.errors += errs
        for rel_path in deleted:
            removed = self._delete_file_chunks(repo, rel_path)
            if removed:
                result.files_deleted += 1
                result.chunks_deleted += removed
        if result.errors:
            logger.warning("%s: %d errors; keeping last indexed SHA for retry",
                           repo.name, result.errors)
            return result
        if new_sha:
            self._set_last_sha(repo, new_sha)
        logger.info("%s: indexed %d changed files, %d chunks, removed %d stale chunks",
                    repo.name, result.files_indexed, result.chunks_added, result.chunks_deleted)
        return result

    async def sync_all(self) -> list[SyncResult]:
        """Sync all registered repositories sequentially (avoids OOM on 8GB)."""
        results: list[SyncResult] = []
        for repo in self._repos:
            results.append(await self.sync_repo(repo))
        return results

    def clear_repo(self, repo_name: str) -> None:
        """Delete all indexed chunks for a specific repo from the knowledge store."""
        # ChromaDB doesn't support 'where' on delete in all versions; iterate + delete
        # We store doc IDs as "code:{repo_name}:{path}#{name}" so we can identify them
        # by prefix — use a search to find them then delete
        try:
            col = self._store._get_collection()
            results = col.get(where={"repo_name": repo_name})
            if results and results["ids"]:
                self._store.delete_ids(results["ids"])
                logger.info("Deleted %d chunks for repo %s", len(results["ids"]), repo_name)
        except Exception as exc:
            logger.warning("Could not clear repo %s: %s", repo_name, exc)
