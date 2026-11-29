#!/usr/bin/env python3
"""Score the ranker against labeled incidents, and gate CI on regression.

The claim this project makes is that correlating against the change log beats
retrieving the most similar prior incident. A claim like that belongs in a
measurement, not in a README, so both rankers run on every build and the numbers
go into the output.

Metrics, and why each one is here:

  cause@1            Did the top candidate name the actual cause. The number
                     that matters, because nobody reads past the first one at
                     3am.
  cause@3            Was it anywhere in the report. Catches rankers that are
                     roughly right but badly ordered.
  evidence_precision Of the runbooks and postmortems attached to the top
                     hypothesis, how many belong to the alerting service. A
                     confident report citing another team's runbook is worse
                     than one citing nothing.
  abstain_correct    On the incident where no change explains the alert, did the
                     system say so. A system that always names a cause is not
                     useful, it is just confident.
  p95_ms, cost       Operational cost of running it, tracked so a quality gain
                     that triples latency is visible rather than silent.

Exit 1 on regression against baseline.json. Run with --update-baseline to lock
new numbers, deliberately a separate flag so it cannot happen by accident.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))

from correlate import Alert, Change          # noqa: E402
from rca import ABSTAIN_BELOW, investigate   # noqa: E402
from retrieve import Doc                     # noqa: E402

HERE = Path(__file__).resolve().parent
DATASET = HERE / "dataset.json"
BASELINE = HERE / "baseline.json"

def load():
    d = json.loads(DATASET.read_text(encoding="utf-8"))
    changes = [Change(**c) for c in d["changes"]]
    docs = [Doc(**doc) for doc in d["docs"]]
    return d, changes, docs


def run_one(inc, changes, docs, base_time, baseline_ranker):
    alert = Alert(
        service=inc["service"], metric=inc["metric"], fired_at=base_time,
        summary=inc["summary"], depends_on=inc["depends_on"], shared=inc["shared"])
    t0 = time.perf_counter()
    report = investigate(alert, changes, docs, offline=True, baseline=baseline_ranker)
    elapsed = (time.perf_counter() - t0) * 1000

    hyps = report.hypotheses
    top = hyps[0] if hyps else None
    truth = inc["ground_truth"]

    if truth is None:
        # Correct behaviour is to abstain: either no candidate at all, or a top
        # confidence low enough that the narrative says the log does not explain it.
        correct_1 = top is None or top["confidence"] < ABSTAIN_BELOW
        correct_3 = correct_1
    else:
        correct_1 = bool(top and top["change_id"] == truth)
        correct_3 = any(h["change_id"] == truth for h in hyps)

    ev = top["evidence"] if top else []
    relevant = sum(1 for e in ev if inc["service"] in
                   next((d.services for d in docs if d.id == e["id"]), []))
    ev_prec = relevant / len(ev) if ev else None

    return {
        "incident": inc["id"], "service": inc["service"],
        "truth": truth, "predicted": top["change_id"] if top else None,
        "confidence": top["confidence"] if top else 0.0,
        "cause@1": correct_1, "cause@3": correct_3,
        "evidence_precision": ev_prec, "ms": elapsed,
        "tokens": report.token_usage["input"] + report.token_usage["output"],
    }


def summarize(rows):
    evs = [r["evidence_precision"] for r in rows if r["evidence_precision"] is not None]
    lat = sorted(r["ms"] for r in rows)
    p95 = lat[max(0, int(len(lat) * 0.95) - 1)] if lat else 0.0
    return {
        "n": len(rows),
        "cause@1": round(sum(r["cause@1"] for r in rows) / len(rows), 4),
        "cause@3": round(sum(r["cause@3"] for r in rows) / len(rows), 4),
        "evidence_precision": round(statistics.mean(evs), 4) if evs else 0.0,
        "p95_ms": round(p95, 2),
        "tokens_total": sum(r["tokens"] for r in rows),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--update-baseline", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    d, changes, docs = load()
    base_time = d["base_time"]

    ours = [run_one(i, changes, docs, base_time, False) for i in d["incidents"]]
    naive = [run_one(i, changes, docs, base_time, True) for i in d["incidents"]]
    s_ours, s_naive = summarize(ours), summarize(naive)

    result = {"correlation_ranker": s_ours, "similarity_baseline": s_naive,
              "per_incident": ours}

    if args.json:
        print(json.dumps(result, indent=2))
    elif not args.quiet:
        print()
        print(f"  {'incident':<10} {'service':<14} {'truth':<8} {'predicted':<10} "
              f"{'conf':>5}  {'@1':<4}")
        print("  " + "-" * 60)
        for r in ours:
            mark = "ok" if r["cause@1"] else "MISS"
            print(f"  {r['incident']:<10} {r['service']:<14} "
                  f"{str(r['truth'] or 'none'):<8} {str(r['predicted'] or 'none'):<10} "
                  f"{r['confidence']:>5.2f}  {mark:<4}")
        print()
        print(f"  correlation ranker   cause@1 {s_ours['cause@1']:.2f}  "
              f"cause@3 {s_ours['cause@3']:.2f}  "
              f"evidence {s_ours['evidence_precision']:.2f}  "
              f"p95 {s_ours['p95_ms']:.1f}ms")
        print(f"  similarity baseline  cause@1 {s_naive['cause@1']:.2f}  "
              f"cause@3 {s_naive['cause@3']:.2f}  "
              f"evidence {s_naive['evidence_precision']:.2f}  "
              f"p95 {s_naive['p95_ms']:.1f}ms")
        lift = s_ours["cause@1"] - s_naive["cause@1"]
        print(f"  lift on cause@1      {lift:+.2f}")
        print()

    if args.update_baseline:
        BASELINE.write_text(json.dumps(
            {"correlation_ranker": s_ours, "similarity_baseline": s_naive},
            indent=2) + "\n", encoding="utf-8")
        print(f"baseline written to {BASELINE.name}", file=sys.stderr)
        return 0

    if not BASELINE.exists():
        print("no baseline.json; run with --update-baseline", file=sys.stderr)
        return 0

    want = json.loads(BASELINE.read_text(encoding="utf-8"))["correlation_ranker"]
    failures = []
    # Small tolerance so a latency wobble on a shared CI runner is not a failure,
    # while a real quality regression still is.
    for metric, tol in (("cause@1", 0.0), ("cause@3", 0.0), ("evidence_precision", 0.05)):
        if s_ours[metric] < want[metric] - tol:
            failures.append(f"{metric} {s_ours[metric]:.3f} < baseline {want[metric]:.3f}")

    if s_ours["cause@1"] <= s_naive["cause@1"]:
        failures.append(
            f"correlation ranker ({s_ours['cause@1']:.2f}) did not beat the "
            f"similarity baseline ({s_naive['cause@1']:.2f}), which is the "
            f"premise of this project")

    if failures:
        for f in failures:
            print(f"REGRESSION: {f}", file=sys.stderr)
        return 1
    print("eval passed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
