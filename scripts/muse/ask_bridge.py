#!/usr/bin/env python3
"""Ask bridge — the Muse side of the Ask-the-KB queue.

The web app's Ask page no longer calls a model: posting a question enqueues
it in the project's ``ask_questions`` table (see oapw.team.ask_queue). This
script is how the external answerer (Muse, on a schedule) works the queue:

    python scripts/muse/ask_bridge.py --project acme-portal list [--status pending]
    python scripts/muse/ask_bridge.py --project acme-portal answer A1 --answer-file ans.txt --sources-file src.json
    python scripts/muse/ask_bridge.py --project acme-portal fail A1 --reason "Nothing in the KB covers this."
    python scripts/muse/ask_bridge.py --project acme-portal requeue A1   # reset a finished row to pending (regenerate its answer)

``list`` prints JSON (all questions, or one status). ``answer`` expects the
sources file to be a JSON list in the same shape the Ask page renders:
[{"n": 1, "title": ..., "source": ..., "url": ..., "file": ..., "text": ...}].
Answers must be grounded in KB retrieval done by the caller — this script
only moves rows; it never invents content.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from oapw.project import profile  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", default="", help="project slug (default: the active project)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_list = sub.add_parser("list", help="list questions as JSON")
    p_list.add_argument("--status", default="", help="pending | answered | failed (default: all)")
    p_ans = sub.add_parser("answer", help="write back an answer for a pending question")
    p_ans.add_argument("id")
    p_ans.add_argument("--answer-file", required=True, help="file containing the answer text")
    p_ans.add_argument("--sources-file", default="", help="JSON file with the numbered sources list")
    p_fail = sub.add_parser("fail", help="mark a pending question failed with a short reason")
    p_fail.add_argument("id")
    p_fail.add_argument("--reason", required=True)
    p_req = sub.add_parser("requeue", help="reset a finished question back to pending")
    p_req.add_argument("id")
    args = ap.parse_args()

    slug = args.project or profile.active_slug()
    if not slug:
        print("no project given and none active", file=sys.stderr)
        return 2
    profile.activate(slug)

    from oapw.team import ask_queue

    try:
        if args.cmd == "list":
            rows = ask_queue.list_questions(slug, status=args.status or None)
            print(json.dumps(rows, indent=2))
        elif args.cmd == "answer":
            sources = (json.loads(Path(args.sources_file).read_text(encoding="utf-8"))
                       if args.sources_file else [])
            row = ask_queue.answer_question(
                args.id, Path(args.answer_file).read_text(encoding="utf-8"), sources)
            print(json.dumps(row, indent=2))
        elif args.cmd == "fail":
            print(json.dumps(ask_queue.fail_question(args.id, args.reason), indent=2))
        elif args.cmd == "requeue":
            print(json.dumps(ask_queue.requeue_question(args.id), indent=2))
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"ask_bridge: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
