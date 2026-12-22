#!/usr/bin/env python3
"""Backfill run outcomes (R5) — one-off, run once per project on 2026-12-22.

Stores a testing outcome (Pass / Fail / Partial / Unverified / In progress /
Not recorded, provenance "backfill") for every historical run, computed from
its own test record by ``oapw.team.outcomes.backfill``. A dated backup of
team.db is taken first, into the project's data folder; the per-run
before/after listing is written as JSON next to it (or to --listing).

    python scripts/muse/backfill_run_outcomes.py --project acme-portal [--listing PATH]

Idempotent: re-running leaves unchanged backfill rows untouched and never
overwrites an outcome the owner set by hand. Runs with no usable test record
get "not recorded" — an outcome is never invented.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from oapw import project as projects  # noqa: E402
from oapw.team import outcomes  # noqa: E402
from oapw.team.store import team_dir  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", required=True, help="project slug (e.g. acme-portal)")
    ap.add_argument("--listing", default="", help="where to write the JSON listing")
    args = ap.parse_args()

    projects.activate(args.project)
    db = team_dir() / "team.db"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = db.with_name(f"team.db.backup-{stamp}-pre-outcome-backfill")
    shutil.copy2(db, backup)
    print(f"backup: {backup}")

    listing = outcomes.backfill()
    out = Path(args.listing) if args.listing else db.with_name(f"outcome-backfill-{stamp}.json")
    out.write_text(json.dumps({"project": args.project, "backup": str(backup),
                               "runs": listing}, indent=1), encoding="utf-8")
    print(f"listing: {out} ({len(listing)} runs)")
    from collections import Counter
    print("outcomes:", dict(Counter(e["outcome"] for e in listing)))
    print("actions:", dict(Counter(e["action"] for e in listing)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
