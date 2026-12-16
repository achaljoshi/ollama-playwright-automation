"""Clear a specific repo's chunks from ChromaDB and reset its last-indexed SHA.

Usage:
    poetry run python scripts/clear_repo_cache.py fca-operations-api

After running this, the next `oapw kb sync --repo ... --branch qa` will do
a full re-index from scratch instead of skipping with "already up-to-date".
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.chdir(os.path.join(os.path.dirname(__file__), ".."))

from dotenv import load_dotenv
load_dotenv()

def main():
    if len(sys.argv) < 2:
        print("Usage: python scripts/clear_repo_cache.py <repo-name>")
        print("Example: python scripts/clear_repo_cache.py fca-operations-api")
        sys.exit(1)

    repo_name = sys.argv[1]

    from oapw.knowledge.vector_store import get_knowledge_store
    from oapw.cache.manager import get_cache

    # 1. Clear ChromaDB chunks for this repo
    store = get_knowledge_store()
    col = store._get_collection()

    try:
        results = col.get(where={"repo_name": repo_name})
        chunk_count = len(results["ids"]) if results and results["ids"] else 0
        if chunk_count:
            col.delete(ids=results["ids"])
            print(f"✓ Deleted {chunk_count:,} chunks for repo '{repo_name}' from ChromaDB")
        else:
            print(f"  No chunks found in ChromaDB for repo '{repo_name}'")
    except Exception as e:
        print(f"✗ ChromaDB delete error: {e}")

    # 2. Clear the last-indexed SHA from L2 cache
    cache = get_cache()
    sha_key = f"code:last_sha:{repo_name}"
    try:
        old_sha = cache.get_llm(sha_key)
        if old_sha:
            # Overwrite with empty string so next sync treats it as first sync
            cache.set_llm(sha_key, "")
            print(f"✓ Reset last-indexed SHA (was {old_sha[:8]}) for '{repo_name}'")
        else:
            print(f"  No cached SHA found for '{repo_name}'")
    except Exception as e:
        print(f"✗ Cache reset error: {e}")

    # 3. Show updated KB total
    try:
        total = col.count()
        print(f"\nKB total after clear: {total:,} documents")
    except Exception:
        pass

    print(f"\nNext step: poetry run oapw kb sync --repo git@bitbucket.org:<workspace>/{repo_name}.git --branch qa")


if __name__ == "__main__":
    main()
