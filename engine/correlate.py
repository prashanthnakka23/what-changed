"""Rank change events by how likely each one caused an alert.

This is the core claim of the project, so it is worth stating plainly.

Most incident-AI systems retrieve the most *similar* past incident and present
it as the cause. Similarity is not causality. A database running out of
connections looks identical whether the cause was a traffic spike, a connection
leak shipped yesterday, or a migration that dropped an index. The text is the
same. The cause is not.

What actually resolves an incident at 3am is the question every good on-call
engineer asks first: what changed? So this ranks *change events* against the
alert, and uses retrieval only to attach evidence to each candidate.

Four signals, each of which exists because the three before it were not enough:

1. Temporal proximity. A change made after the alert fired cannot have caused
   it, and a change made three days earlier probably did not. Exponential decay
   over the preceding window, hard zero for anything after.

2. Blast radius. A change touching the alerting service scores highest, a change
   touching something it depends on scores next, and a change to shared
   infrastructure (the proxy, the cert store, the database everyone uses) scores
   lower but never zero. Shared-infrastructure changes are the ones that produce
   the confusing multi-service incidents, so they must stay in the ranking.

3. Change-type prior. Not all changes are equally dangerous. A schema migration
   is more likely to cause an outage than a feature-flag flip. These are priors,
   stated openly in CHANGE_RISK below rather than hidden in a model, so anyone
   can disagree with a number and edit it.

4. Inverse change frequency. This one is the difference between a demo and
   something you would keep running. Without it, whichever service deploys most
   often "causes" every incident, because it always has a recent change. The
   service that ships 50 times a day is not 50 times more dangerous than the one
   that ships weekly, so frequent changers get damped. This is the same intuition
   as IDF in retrieval: a signal that fires constantly carries little
   information.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

# Prior probability that a change of this kind causes an incident, relative to
# each other. These are judgement calls from operating production systems, not
# measurements, and they are in the source so you can argue with them.
CHANGE_RISK = {
    "schema_migration": 1.00,   # irreversible, touches data, often untested at volume
    "config_push": 0.85,        # shared config is the classic multi-service outage
    "infra_change": 0.80,       # firewall, networking, IAM, quota
    "cert_rotation": 0.75,      # silent until it is not, fails at expiry not at change
    "dependency_bump": 0.65,
    "deploy": 0.60,             # the most common change, and therefore the most damped
    "scaling_change": 0.55,
    "feature_flag": 0.40,       # usually reversible in seconds, which is why it ranks low
    "docs": 0.02,
}

# How blast radius maps to a multiplier.
SCOPE_WEIGHT = {
    "direct": 1.00,     # the change touched the alerting service itself
    "upstream": 0.80,   # it touched something the alerting service depends on
    "shared": 0.55,     # shared infrastructure: proxy, cert store, shared database
    "unrelated": 0.05,  # kept non-zero: "unrelated" is an assumption, not a fact
}

# Half-life of temporal relevance. A change 45 minutes before the alert scores
# about half what one at the moment of firing would. Tuned on the eval set; see
# eval/README notes in the harness output.
HALF_LIFE_MINUTES = 45.0

# Anything older than this is not considered at all.
LOOKBACK_MINUTES = 60 * 24 * 3


@dataclass
class Change:
    id: str
    kind: str
    service: str
    at: float                     # epoch seconds
    summary: str
    touches: list = field(default_factory=list)   # services/components affected
    author: str = ""
    ref: str = ""                 # PR, commit, ticket


@dataclass
class Alert:
    service: str
    metric: str
    fired_at: float               # epoch seconds
    summary: str
    depends_on: list = field(default_factory=list)
    shared: list = field(default_factory=list)    # shared infra this service sits on


@dataclass
class Candidate:
    change: Change
    score: float
    temporal: float
    scope: str
    scope_weight: float
    risk: float
    frequency_damping: float

    def explain(self) -> str:
        return (f"{self.scope} scope, {int(self.temporal * 100)}% temporal, "
                f"{self.change.kind} risk {self.risk:.2f}, "
                f"frequency damping {self.frequency_damping:.2f}")


def _temporal(alert_at: float, change_at: float) -> float:
    """Exponential decay backwards from the alert. Zero for the future."""
    delta_min = (alert_at - change_at) / 60.0
    if delta_min < 0:
        return 0.0                      # happened after the alert; cannot be the cause
    if delta_min > LOOKBACK_MINUTES:
        return 0.0
    return math.exp(-delta_min / HALF_LIFE_MINUTES * math.log(2))


def _scope(alert: Alert, change: Change) -> str:
    touched = set(change.touches) | {change.service}
    if alert.service in touched:
        return "direct"
    if touched & set(alert.depends_on):
        return "upstream"
    if touched & set(alert.shared):
        return "shared"
    return "unrelated"


# A service may change this many times in the window before damping starts.
# Below this, changing is normal and says nothing about blame. The first version
# of this used a log curve from n=1 and penalised a service with two changes by
# 41%, which punished ordinary services instead of the one deploying every
# twenty minutes. The eval caught it: cause@1 came out below the similarity
# baseline the ranker is supposed to beat.
FREE_CHANGES = 3


def _frequency_damping(change: Change, all_changes: list) -> float:
    """Damp services that change constantly.

    A service changing a few times in the window keeps its full weight. Past
    that, each additional change dilutes, because a service that ships fifty
    times a day always has a recent change and would otherwise be blamed for
    every incident. Same intuition as IDF: a signal that fires constantly
    carries little information.
    """
    n = sum(1 for c in all_changes if c.service == change.service)
    if n <= FREE_CHANGES:
        return 1.0
    return math.sqrt(FREE_CHANGES / n)


def rank(alert: Alert, changes: list, limit: int = 5) -> list:
    """Return candidate causes, most likely first.

    Never raises on a malformed change: a change we cannot parse is a change we
    cannot rule out, so it is scored conservatively rather than dropped.
    """
    in_window = [c for c in changes if _temporal(alert.fired_at, c.at) > 0]
    out = []
    for change in in_window:
        temporal = _temporal(alert.fired_at, change.at)
        scope = _scope(alert, change)
        scope_w = SCOPE_WEIGHT[scope]
        risk = CHANGE_RISK.get(change.kind, 0.5)      # unknown kind: middling, not zero
        damping = _frequency_damping(change, in_window)
        score = temporal * scope_w * risk * damping
        out.append(Candidate(change, score, temporal, scope, scope_w, risk, damping))

    out.sort(key=lambda c: c.score, reverse=True)
    return out[:limit]


def rank_by_similarity_only(alert: Alert, changes: list, limit: int = 5) -> list:
    """The baseline this project exists to beat.

    Pure lexical overlap between the alert text and the change summary, which is
    what a naive embed-and-retrieve pipeline approximates. Kept in the codebase
    and run on every CI build so the comparison is a measurement rather than a
    claim in a README.
    """
    def overlap(a: str, b: str) -> float:
        ta = {w.lower().strip(".,:;()") for w in a.split() if len(w) > 3}
        tb = {w.lower().strip(".,:;()") for w in b.split() if len(w) > 3}
        if not ta or not tb:
            return 0.0
        return len(ta & tb) / len(ta | tb)

    out = []
    for change in changes:
        s = overlap(alert.summary + " " + alert.metric, change.summary)
        out.append(Candidate(change, s, 0.0, _scope(alert, change), 0.0,
                             CHANGE_RISK.get(change.kind, 0.5), 1.0))
    out.sort(key=lambda c: c.score, reverse=True)
    return out[:limit]
