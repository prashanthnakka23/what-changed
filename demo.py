#!/usr/bin/env python3
"""Run one incident end to end and print the report. No API key, no services.

    python demo.py            # the shared-proxy incident
    python demo.py --incident i06
    python demo.py --list
    python demo.py --incident i07 --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "engine"))

from correlate import Alert, Change          # noqa: E402
from rca import investigate                  # noqa: E402
from retrieve import Doc                     # noqa: E402

DATASET = HERE / "eval" / "dataset.json"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--incident", default="i01")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--live", action="store_true",
                    help="use a model for narration; needs ANTHROPIC_API_KEY")
    args = ap.parse_args()

    d = json.loads(DATASET.read_text(encoding="utf-8"))

    if args.list:
        for inc in d["incidents"]:
            truth = inc["ground_truth"] or "none (no change explains it)"
            print(f"  {inc['id']}  {inc['service']:<14} {inc['summary']}")
            print(f"       cause: {truth} - {inc['note']}")
        return 0

    inc = next((i for i in d["incidents"] if i["id"] == args.incident), None)
    if inc is None:
        print(f"no incident {args.incident}; try --list", file=sys.stderr)
        return 2

    changes = [Change(**c) for c in d["changes"]]
    docs = [Doc(**doc) for doc in d["docs"]]
    alert = Alert(service=inc["service"], metric=inc["metric"],
                  fired_at=d["base_time"], summary=inc["summary"],
                  depends_on=inc["depends_on"], shared=inc["shared"])

    report = investigate(alert, changes, docs, offline=not args.live)

    if args.json:
        print(report.to_json())
        return 0

    print()
    print(f"  ALERT  {alert.service}  {alert.metric}")
    print(f"         {alert.summary}")
    print()
    print(report.narrative)
    print()
    print(f"  ranked {len(report.hypotheses)} candidates in "
          f"{report.stage_ms['total']}ms  "
          f"(correlate {report.stage_ms['correlate']}ms, "
          f"retrieve {report.stage_ms['retrieve']}ms)")
    print(f"  prompt {report.prompt_version}  mode {report.mode}  "
          f"tokens {report.token_usage['input'] + report.token_usage['output']}")
    if inc["ground_truth"]:
        top = report.hypotheses[0]["change_id"] if report.hypotheses else None
        print(f"  ground truth {inc['ground_truth']}  "
              f"{'HIT' if top == inc['ground_truth'] else 'MISS'}")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
