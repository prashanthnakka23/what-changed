# what-changed

Root-cause analysis that asks the question an on-call engineer asks first.

```
python demo.py
```

No API key, no services, no install. Runs on the standard library.

## The argument

Most incident-AI systems embed the alert, retrieve the most similar past
incident, and present it as the cause.

Similarity is not causality. "Database connections exhausted" looks identical
whether the cause was a traffic spike, a connection leak shipped yesterday, or a
migration that dropped an index. The text is the same. The cause is not. A
retrieval system asked to tell them apart will confidently pick whichever one
somebody wrote up most vividly.

What actually resolves an incident at 3am is the first question any good on-call
engineer asks: **what changed?**

So this ranks *change events* against the alert, and uses retrieval only to
attach evidence to each candidate. Retrieval is corroboration, not the answer.

## It is measured, not asserted

Both rankers run on every CI build against 12 labeled incidents:

| | cause@1 | cause@3 | evidence precision |
|---|---|---|---|
| **Correlation ranker** | **0.75** | **1.00** | 1.00 |
| Similarity baseline | 0.50 | 0.58 | 1.00 |

`eval/harness.py` fails the build if the correlation ranker stops beating the
similarity baseline, because that comparison is the premise the project rests
on. A README claim that CI does not enforce is a README claim that rots.

Both rankers are in the codebase. `rank_by_similarity_only` is not a straw man
left in a comment; it runs every build and its score is in `eval/baseline.json`.

## How the ranking works

Four signals, each added because the ones before it were not enough.

**Temporal proximity.** A change made after the alert fired cannot have caused
it, hard zero. A change three days earlier probably did not, exponential decay
with a 45-minute half-life.

**Blast radius.** Direct scope (the change touched the alerting service) outranks
upstream, which outranks shared infrastructure. Shared never reaches zero,
because shared-config changes are exactly what produce the confusing
multi-service incidents.

**Change-type prior.** A schema migration is likelier to cause an outage than a
feature-flag flip. The numbers are in `CHANGE_RISK` in the source, as judgement
calls you can disagree with and edit, rather than hidden inside a model.

**Inverse change frequency.** This is the one that separates a demo from
something you would keep running. Without it, whichever service deploys most
often causes every incident, because it always has a recent change. The service
shipping 50 times a day is not 50 times more dangerous than the one shipping
weekly. Same intuition as IDF: a signal that fires constantly carries little
information.

The eval caught a real bug in that last one. The first version used a log curve
from n=1 and penalised a service with *two* changes by 41%, punishing ordinary
services instead of the noisy one. `cause@1` came out at 0.42, below the
similarity baseline it was supposed to beat. The fix and the reasoning are in
`engine/correlate.py`.

## It says "I don't know"

One of the 12 incidents has no cause in the change log. The correct answer is to
say so.

```
No change in the log plausibly explains this alert. The strongest candidate
scores below the threshold where naming it would be useful, so it is listed
as context rather than as a cause.

Most likely this is load, an external dependency, or a system that changes
without reporting into the change log.
```

A system that always names a cause is not useful, it is confident. CI asserts
this path still works.

An earlier version got this half right in the worst possible way: it scored the
abstain correctly while still printing "most likely cause" to the human. The
metric looked honest and the report was not. Both now read the same constant.

## Every hypothesis names an owner

```
Most likely cause (64%): deploy workflow regenerated shared nginx upstream map
(config_push, PR#2208). direct scope, 75% temporal, config_push risk 0.85,
frequency damping 1.00. Owner: platform.
Evidence: Edge proxy returns 502 for one app
          Postmortem: three apps 502 after unrelated release

Also consider:
  49% hrms release v4.8.1, roster UI copy changes (deploy, owner service-team)
  40% drop unused column billing.legacy_ref (schema_migration, owner data-team)
```

"The proxy config is wrong" sits in a channel for a week. "The proxy config is
wrong, platform owns it, here is the PR that changed it and the postmortem from
the last time" is a line item that gets assigned to someone.

Confidence is the ranker's absolute score, not a calibrated probability, and the
prompt is explicitly told not to present it as one.

## Deploying it into someone else's environment

The engine needs two inputs, and in every environment they live somewhere
different:

- **a change log** — what changed, when, touching what
- **a corpus** — runbooks, postmortems, prior alerts

Nobody has these in one place, and nobody will build a new system to produce
them for a pilot. So `ingest/pipeline.py` reads from what already exists:

```bash
python ingest/pipeline.py \
  --git /srv/checkout:checkout --git /srv/pricing:pricing \
  --deploys /var/log/deploys.jsonl \
  --runbooks ./runbooks --postmortems ./postmortems \
  --prometheus http://prometheus:9090
```

Every adapter is allowed to fail without taking the run down, and missing
coverage is stated rather than hidden:

```
38 changes, 12 documents -> corpus.json
  source: git:/srv/checkout (22)
  GAP: no config pushes seen: shared-config outages will be invisible
```

That gap line matters more than it looks. A change log with no config pushes in
it will confidently blame a deploy for every shared-config outage, and the only
defence is saying out loud which sources were present.

Prior alerts are ingested as *corpus*, never as change log. An alert is not a
change, and treating past alerts as candidate causes is how a system ends up
blaming a symptom for a symptom.

## Watching the engine itself

`observability/rca.rules.yml` has recording and alerting rules for the RCA
system. The one worth reading twice:

```yaml
- alert: RCAAbstainRateRising
  expr: rca:abstain:ratio5m > 0.4
```

A rising abstain rate almost never means incidents got mysterious. It means an
ingest adapter broke and part of the change log stopped arriving. The engine's
honesty is the early warning for its own data pipeline, which is the most useful
property it has.

## Why BM25 and not embeddings

Dense retrieval sits behind an interface and is not the default. Three reasons,
in order of how much they matter:

1. It has to run on day one. A retriever needing a model download, a GPU, or an
   embedding API reachable through their proxy is one you cannot demo in week
   one.
2. Operational text is dense with exact tokens that must match exactly: service
   names, `ERR_CONN_RESET`, a specific DAG id. Embeddings are good at paraphrase
   and operational text rarely paraphrases.
3. It is debuggable at 3am. When BM25 returns the wrong runbook you can see
   which term did it.

`VectorIndex` exists so turning it on is a config change rather than a rewrite.
Prove the gain with the harness before making it the default.

## Where it is wrong

Three of 12 incidents miss at rank 1, all recovered at rank 3. All three lose to
a shared-database migration that outranks a weak direct change.

The fix is blast-radius dilution: a shared change that could explain twelve
different alerts is weaker evidence for any one of them than a change that could
only explain one. That needs service topology the ranker does not currently
receive, so it is v2 rather than a tuning constant.

Not fixed by hand, deliberately. A ranker tuned until it scores 1.00 on its own
12-case eval has learned the eval.

Also honest about scope: the eval set is synthetic, shaped on real incident
patterns but not drawn from a real estate. The numbers prove the ranker beats
similarity *on this distribution*. Running it against a real change log is the
only thing that proves it generally, and that is the first thing to do in a
pilot.

## Layout

```
engine/correlate.py       the ranking, and the claim
engine/retrieve.py        BM25, with dense retrieval behind an interface
engine/rca.py             orchestration, narration, offline fallback
engine/prompts/rca.v3.md  versioned prompt, hash recorded in every report
ingest/pipeline.py        adapters for git, deploy logs, markdown, Prometheus
eval/dataset.json         12 labeled incidents, including distractors
eval/harness.py           scoring and the CI regression gate
observability/            Prometheus rules for the engine itself
```

```bash
make demo          # one incident, end to end
make list          # every incident and its labeled cause
make eval          # score both rankers
make check         # what CI runs
```

## Related

- [fde-preflight](https://github.com/prashanthnakka23/fde-preflight) — find out
  what breaks in a customer environment before you promise a date
- [gpu-truth](https://github.com/prashanthnakka23/gpu-truth) — alerting on GPU
  metrics that report healthy while the hardware sits idle
- [rag-platform](https://github.com/prashanthnakka23/rag-platform) — a RAG
  service instrumented for retrieval quality rather than uptime

One argument across all four: the signal everyone watches cannot tell working
from broken. Build the one that can.

## License

MIT
