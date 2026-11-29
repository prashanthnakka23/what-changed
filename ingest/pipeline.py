#!/usr/bin/env python3
"""Build the corpus and the change log from whatever the customer already runs.

This is the forward-deployed half of the project. The engine is useless without
two inputs, and in every environment they live somewhere different:

    change log  - what changed, when, touching what
    corpus      - runbooks, postmortems, prior alerts

Nobody has these in one place, and nobody is going to build a new system to
produce them for a pilot. So adapters read from what already exists: the git
history, the CI deploy log, a Confluence export, a directory of markdown, the
Prometheus alert history. Each adapter is small, independent, and allowed to
fail without taking the others down.

The design rule is that a missing adapter degrades coverage, never the run. An
environment with only a git history and a folder of runbooks should still get a
useful report on day one, with the gaps named in the output rather than silently
absent. A pilot that requires three integrations before it produces anything is
a pilot that ends during the integrations.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

# Map a commit or deploy message to a change kind. Ordered: first match wins, so
# the specific patterns sit above the general ones.
KIND_PATTERNS = [
    ("schema_migration", r"\b(migration|migrate|alter table|drop column|add index|alembic)\b"),
    ("cert_rotation",    r"\b(cert|certificate|tls|x509|rotate.*key|signing)\b"),
    ("config_push",      r"\b(config|nginx|proxy|yaml|env var|helm values|terraform apply)\b"),
    ("infra_change",     r"\b(firewall|vpc|subnet|iam|security group|route|dns|quota)\b"),
    ("dependency_bump",  r"\b(bump|upgrade|dependabot|requirements|package-lock|go\.mod)\b"),
    ("scaling_change",   r"\b(replicas|scale|hpa|instance type|memory limit|cpu limit)\b"),
    ("feature_flag",     r"\b(flag|toggle|rollout|experiment)\b"),
    ("docs",             r"\b(readme|docs|comment|typo)\b"),
]


def classify(message: str) -> str:
    low = message.lower()
    for kind, pattern in KIND_PATTERNS:
        if re.search(pattern, low):
            return kind
    return "deploy"


# --------------------------------------------------------------------------
# adapters
# --------------------------------------------------------------------------

def from_git(repo: str, service: str, since: str = "7.days") -> list:
    """Change log from git history. The adapter that works everywhere.

    Every customer has git. Not every customer has a deploy tracker, a CMDB or a
    change-approval system, and the ones that do often have them half-populated.
    Commit history is the lowest common denominator and it is usually honest,
    because it is a byproduct of work rather than a thing someone has to remember
    to update.
    """
    try:
        out = subprocess.run(
            ["git", "-C", repo, "log", f"--since={since}",
             "--pretty=format:%H%x1f%ct%x1f%an%x1f%s"],
            capture_output=True, text=True, timeout=30, check=True).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        print(f"[git] skipped {repo}: {exc}", file=sys.stderr)
        return []

    changes = []
    for line in out.splitlines():
        parts = line.split("\x1f")
        if len(parts) != 4:
            continue
        sha, ts, author, subject = parts
        changes.append({
            "id": sha[:10], "kind": classify(subject), "service": service,
            "at": float(ts), "summary": subject, "touches": [service],
            "author": author, "ref": sha[:7],
        })
    return changes


def from_deploy_log(path: str) -> list:
    """Change log from a CI deploy record: JSONL, one deploy per line.

    Most teams have something like this even if they do not call it that. The
    adapter is forgiving about field names because every team's is different,
    and a pilot is not the moment to ask them to rename their columns.
    """
    changes = []
    p = Path(path)
    if not p.exists():
        print(f"[deploys] skipped, no file at {path}", file=sys.stderr)
        return []
    for i, line in enumerate(p.read_text(encoding="utf-8").splitlines()):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            print(f"[deploys] line {i + 1} is not JSON, skipped", file=sys.stderr)
            continue
        summary = d.get("summary") or d.get("message") or d.get("title") or "deploy"
        changes.append({
            "id": str(d.get("id") or d.get("sha") or f"deploy-{i}"),
            "kind": d.get("kind") or classify(summary),
            "service": d.get("service") or d.get("app") or "unknown",
            "at": float(d.get("at") or d.get("timestamp") or 0),
            "summary": summary,
            "touches": d.get("touches") or [d.get("service") or "unknown"],
            "author": d.get("author", ""), "ref": str(d.get("ref") or d.get("pr") or ""),
        })
    return changes


def from_markdown_dir(path: str, kind: str = "runbook") -> list:
    """Corpus from a directory of markdown.

    Service attribution comes from a `services:` line in frontmatter when it is
    there, and from the filename when it is not. Guessing from the filename is
    wrong often enough that the count of guessed documents is reported, because
    a runbook attributed to the wrong service becomes wrong evidence in a report,
    and wrong evidence is worse than none.
    """
    docs, guessed = [], 0
    root = Path(path)
    if not root.exists():
        print(f"[corpus] skipped, no directory at {path}", file=sys.stderr)
        return []
    for f in sorted(root.rglob("*.md")):
        text = f.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"^services:\s*\[?([^\]\n]+)\]?", text, re.M | re.I)
        if m:
            services = [s.strip().strip("\"'") for s in m.group(1).split(",") if s.strip()]
        else:
            services = [f.stem.split("-")[0]]
            guessed += 1
        title = next((l.lstrip("# ").strip() for l in text.splitlines()
                      if l.startswith("#")), f.stem)
        docs.append({"id": f.stem, "kind": kind, "title": title,
                     "body": text, "services": services})
    if guessed:
        print(f"[corpus] {guessed}/{len(docs)} documents had no services: line; "
              f"service guessed from filename. Verify these before trusting the "
              f"evidence attached to a report.", file=sys.stderr)
    return docs


def from_prometheus(base_url: str, hours: int = 72) -> list:
    """Prior firings from Prometheus, as corpus rather than as change log.

    Deliberately corpus. An alert is not a change, and treating past alerts as
    candidate causes is how a system ends up blaming a symptom for a symptom.
    They belong in retrieval as prior art and nowhere else.
    """
    try:
        import urllib.request
        url = f"{base_url.rstrip('/')}/api/v1/query?query=ALERTS"
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read())
    except Exception as exc:                      # noqa: BLE001
        print(f"[prometheus] skipped: {type(exc).__name__}: {exc}", file=sys.stderr)
        return []
    docs = []
    for r in data.get("data", {}).get("result", []):
        m = r.get("metric", {})
        name = m.get("alertname", "alert")
        svc = m.get("service") or m.get("job") or "unknown"
        docs.append({
            "id": f"alert-{name}-{svc}", "kind": "alert_history",
            "title": f"Prior firing: {name} on {svc}",
            "body": json.dumps(m), "services": [svc],
        })
    return docs


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--git", action="append", default=[], metavar="REPO:SERVICE")
    ap.add_argument("--deploys", help="JSONL deploy log")
    ap.add_argument("--runbooks", help="directory of markdown runbooks")
    ap.add_argument("--postmortems", help="directory of markdown postmortems")
    ap.add_argument("--prometheus", help="Prometheus base URL")
    ap.add_argument("--out", default="corpus.json")
    args = ap.parse_args()

    changes, docs, sources = [], [], []

    for spec in args.git:
        repo, _, service = spec.partition(":")
        got = from_git(repo, service or Path(repo).name)
        changes += got
        sources.append(f"git:{repo} ({len(got)})")
    if args.deploys:
        got = from_deploy_log(args.deploys)
        changes += got
        sources.append(f"deploys ({len(got)})")
    if args.runbooks:
        got = from_markdown_dir(args.runbooks, "runbook")
        docs += got
        sources.append(f"runbooks ({len(got)})")
    if args.postmortems:
        got = from_markdown_dir(args.postmortems, "postmortem")
        docs += got
        sources.append(f"postmortems ({len(got)})")
    if args.prometheus:
        got = from_prometheus(args.prometheus)
        docs += got
        sources.append(f"prometheus ({len(got)})")

    # Coverage gaps are stated, not hidden. A report built from a change log
    # with no config pushes in it will confidently blame a deploy, and the only
    # defence is saying out loud which sources were present.
    kinds = sorted({c["kind"] for c in changes})
    gaps = []
    if not changes:
        gaps.append("no change log at all: every report will say the log does not explain the alert")
    if "config_push" not in kinds:
        gaps.append("no config pushes seen: shared-config outages will be invisible")
    if "schema_migration" not in kinds:
        gaps.append("no migrations seen: data-layer causes will be invisible")
    if not docs:
        gaps.append("no corpus: hypotheses will carry no evidence")

    Path(args.out).write_text(json.dumps(
        {"changes": changes, "docs": docs, "sources": sources, "coverage_gaps": gaps},
        indent=2), encoding="utf-8")

    print(f"{len(changes)} changes, {len(docs)} documents -> {args.out}", file=sys.stderr)
    for s in sources:
        print(f"  source: {s}", file=sys.stderr)
    for g in gaps:
        print(f"  GAP: {g}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
