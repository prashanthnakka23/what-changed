"""Assemble a root-cause hypothesis: rank causes, attach evidence, name an owner.

Pipeline, in order:

    alert -> correlate against the change log  -> ranked candidate causes
          -> retrieve evidence per candidate   -> runbooks and prior postmortems
          -> narrate                           -> a hypothesis a human can act on

The narration step is the only one that touches a model, and it is the only one
that can be switched off. That ordering is deliberate: the ranking is the part
that has to be right, and it is deterministic, inspectable and testable without
an API key. If the model is unreachable, which in a customer environment it
frequently is on day one, you still get the ranked causes and the evidence. You
lose the prose.

That is also why `--offline` exists and why CI runs in it. An eval suite that
cannot run without a billed API call is an eval suite that stops being run.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from correlate import Alert, Change, rank, rank_by_similarity_only
from retrieve import BM25, Doc, hybrid

PROMPT_DIR = Path(__file__).parent / "prompts"

# Below this top confidence, decline to name a cause. Both the narrative and the
# eval harness read this constant, so the prose and the score can never disagree
# about whether the system found an answer.
ABSTAIN_BELOW = 0.45

# Who fixes it. Carried through from the alert's service ownership rather than
# guessed, because an RCA report without an owner is a document that gets read
# and not acted on.
PLATFORM, SERVICE_TEAM, DATA_TEAM, EXTERNAL = "platform", "service-team", "data-team", "external"

OWNER_BY_CHANGE_KIND = {
    "schema_migration": DATA_TEAM,
    "config_push": PLATFORM,
    "infra_change": PLATFORM,
    "cert_rotation": PLATFORM,
    "dependency_bump": SERVICE_TEAM,
    "deploy": SERVICE_TEAM,
    "scaling_change": PLATFORM,
    "feature_flag": SERVICE_TEAM,
}


@dataclass
class Hypothesis:
    rank: int
    change_id: str
    change_kind: str
    change_summary: str
    change_ref: str
    confidence: float
    reasoning: str
    owner: str
    evidence: list = field(default_factory=list)


@dataclass
class Report:
    alert: dict
    generated_at: float
    hypotheses: list
    narrative: str
    prompt_version: str
    stage_ms: dict
    token_usage: dict
    mode: str

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, default=str)


def prompt_version(name: str = "rca.v3.md") -> str:
    """Prompts are deployable artifacts, so they get a version you can diff.

    The hash goes into every report. When a report from three weeks ago reads
    oddly, the first question is which prompt produced it, and the only honest
    answer is a content hash.
    """
    path = PROMPT_DIR / name
    if not path.exists():
        return f"{name}@missing"
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    return f"{name}@{digest}"


def _confidence(candidates: list) -> list:
    """Confidence is the ranker's absolute score, not its share of the total.

    This started as a share and that was wrong in a way worth recording. With a
    share, a single weak candidate reports 100% simply because it is alone, so
    the one incident in the eval that no change explains came back as a
    confident answer. Confidence has to be able to say "nothing here is likely",
    and a normalised share structurally cannot.

    The raw score already lives in [0, 1]: it is a product of four factors each
    bounded by 1. It is not a calibrated probability and the prompt is told not
    to present it as one.
    """
    return [max(0.0, min(1.0, c.score)) for c in candidates]


def investigate(alert: Alert, changes: list, docs: list,
                offline: bool = True, baseline: bool = False) -> Report:
    stage_ms, t0 = {}, time.perf_counter()

    ranker = rank_by_similarity_only if baseline else rank
    candidates = ranker(alert, changes, limit=3)
    stage_ms["correlate"] = round((time.perf_counter() - t0) * 1000, 2)

    t1 = time.perf_counter()
    bm25 = BM25(docs)
    confidences = _confidence(candidates)
    hypotheses = []
    for i, (cand, conf) in enumerate(zip(candidates, confidences), 1):
        query = f"{alert.metric} {alert.summary} {cand.change.summary} {cand.change.kind}"
        hits = hybrid(bm25, query, limit=3, services=[alert.service])
        hypotheses.append(Hypothesis(
            rank=i,
            change_id=cand.change.id,
            change_kind=cand.change.kind,
            change_summary=cand.change.summary,
            change_ref=cand.change.ref,
            confidence=round(conf, 3),
            reasoning=cand.explain(),
            owner=OWNER_BY_CHANGE_KIND.get(cand.change.kind, EXTERNAL),
            evidence=[{"id": h.doc.id, "kind": h.doc.kind, "title": h.doc.title,
                       "matched": h.matched[:6]} for h in hits],
        ))
    stage_ms["retrieve"] = round((time.perf_counter() - t1) * 1000, 2)

    t2 = time.perf_counter()
    narrative, usage, mode = _narrate(alert, hypotheses, offline=offline)
    stage_ms["narrate"] = round((time.perf_counter() - t2) * 1000, 2)
    stage_ms["total"] = round((time.perf_counter() - t0) * 1000, 2)

    return Report(
        alert={"service": alert.service, "metric": alert.metric,
               "summary": alert.summary, "fired_at": alert.fired_at},
        generated_at=time.time(),
        hypotheses=[asdict(h) for h in hypotheses],
        narrative=narrative,
        prompt_version=prompt_version(),
        stage_ms=stage_ms,
        token_usage=usage,
        mode=mode,
    )


def _narrate(alert: Alert, hypotheses: list, offline: bool):
    """Turn the ranking into prose. Falls back rather than failing.

    A model being unreachable degrades the report; it does not fail the
    investigation. In a customer environment on day one the model is usually the
    least reachable thing you depend on.
    """
    if offline or not os.environ.get("ANTHROPIC_API_KEY"):
        return _template_narrative(alert, hypotheses), {"input": 0, "output": 0}, "offline"

    try:
        import urllib.error
        import urllib.request

        prompt = (PROMPT_DIR / "rca.v3.md").read_text(encoding="utf-8")
        payload = {
            "model": os.environ.get("RCA_MODEL", "claude-sonnet-4-5"),
            "max_tokens": 700,
            "system": prompt,
            "messages": [{"role": "user", "content": json.dumps({
                "alert": {"service": alert.service, "metric": alert.metric,
                          "summary": alert.summary},
                "candidates": [asdict(h) for h in hypotheses],
            }, default=str)}],
        }
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(payload).encode(),
            headers={"content-type": "application/json",
                     "x-api-key": os.environ["ANTHROPIC_API_KEY"],
                     "anthropic-version": "2023-06-01"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read())
        text = "".join(b.get("text", "") for b in body.get("content", []))
        usage = {"input": body.get("usage", {}).get("input_tokens", 0),
                 "output": body.get("usage", {}).get("output_tokens", 0)}
        return text.strip(), usage, "live"
    except Exception as exc:                      # noqa: BLE001
        fallback = _template_narrative(alert, hypotheses)
        note = f"\n\n[narration fell back to offline mode: {type(exc).__name__}]"
        return fallback + note, {"input": 0, "output": 0}, "offline-fallback"


def _template_narrative(alert: Alert, hypotheses: list) -> str:
    if not hypotheses:
        return (f"No change events in the lookback window touch {alert.service} "
                f"or anything it depends on. That is itself a finding: either the "
                f"change log is not wired to every system that can change this "
                f"service, or the cause is load rather than change.")

    # Abstain rather than present the least-bad candidate as an answer. The
    # scoring treats a top confidence under this threshold as "no cause found",
    # so the prose has to say the same thing. An earlier version scored it as an
    # abstain while still printing "most likely cause", which is the worst of
    # both: the metric looked honest and the report did not.
    if hypotheses[0].confidence < ABSTAIN_BELOW:
        lines = [
            f"{alert.service}: {alert.summary}",
            "",
            "No change in the log plausibly explains this alert. The strongest "
            "candidate scores below the threshold where naming it would be "
            "useful, so it is listed as context rather than as a cause.",
            "",
            "Most likely this is load, an external dependency, or a system that "
            "changes without reporting into the change log. Check those before "
            "working through the list below.",
            "",
            "Weak candidates, in order:",
        ]
        for h in hypotheses:
            lines.append(f"  {int(h.confidence * 100)}% {h.change_summary} "
                         f"({h.change_kind}, owner {h.owner})")
        return "\n".join(lines)

    lines = [f"{alert.service}: {alert.summary}", ""]
    top = hypotheses[0]
    lines.append(f"Most likely cause ({int(top.confidence * 100)}%): "
                 f"{top.change_summary} ({top.change_kind}, {top.change_ref or 'no ref'}). "
                 f"{top.reasoning}. Owner: {top.owner}.")
    if top.evidence:
        lines.append(f"Evidence: {', '.join(e['title'] for e in top.evidence)}")
    if len(hypotheses) > 1:
        lines.append("")
        lines.append("Also consider:")
        for h in hypotheses[1:]:
            lines.append(f"  {int(h.confidence * 100)}% {h.change_summary} "
                         f"({h.change_kind}, owner {h.owner})")
    spread = top.confidence - (hypotheses[1].confidence if len(hypotheses) > 1 else 0)
    if spread < 0.15:
        lines.append("")
        lines.append("Confidence is close between the top candidates. The change "
                     "log does not separate them, so rule them out by hand in "
                     "rank order rather than trusting the ordering.")
    return "\n".join(lines)
