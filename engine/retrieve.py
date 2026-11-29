"""Retrieval over the operational corpus: runbooks, postmortems, prior alerts.

Deliberately BM25 in pure Python, with vector search behind an interface rather
than in the default path. Three reasons, in order of how much they matter:

1. It has to run on day one in a customer environment. A retrieval layer that
   needs a model downloaded, a GPU, or an embedding API reachable through their
   proxy is a retrieval layer you cannot demo in the first week. BM25 needs
   nothing.

2. On this corpus it wins. Operational text is dense with exact tokens that
   matter and must match exactly: service names, error codes, `pg_stat_activity`,
   `ERR_CONN_RESET`, a specific DAG id. Embeddings are good at paraphrase and
   operational text rarely paraphrases. The eval harness measures both; see
   eval/baseline.json.

3. It is debuggable at 3am. When BM25 returns the wrong runbook you can see
   which term did it. When a vector search does, you cannot.

None of that means embeddings are useless here. Hybrid retrieval helps on the
long tail of postmortems written in prose rather than in error codes, which is
why `VectorIndex` exists as a protocol. It is simply not the default, and the
burden of proof sits on turning it on.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field

TOKEN = re.compile(r"[a-z0-9_./-]+")

# Words that carry no signal in operational text. Short list on purpose: most
# stopword lists strip tokens that matter here, like "down", "up" and "no".
STOP = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "are",
    "was", "were", "be", "been", "it", "this", "that", "with", "as", "at", "by",
    "from", "we", "our", "if", "then", "than", "but", "so",
}


def tokenize(text: str) -> list:
    return [t for t in TOKEN.findall(text.lower()) if t not in STOP and len(t) > 1]


@dataclass
class Doc:
    id: str
    kind: str              # runbook | postmortem | alert_history
    title: str
    body: str
    services: list = field(default_factory=list)
    tokens: list = field(default_factory=list)

    def __post_init__(self):
        if not self.tokens:
            # Title terms are weighted by repetition rather than by a separate
            # field score. Cruder than a fielded index, and it keeps the whole
            # scorer in one readable function.
            self.tokens = tokenize(self.title) * 3 + tokenize(self.body)


@dataclass
class Hit:
    doc: Doc
    score: float
    matched: list


class BM25:
    """Okapi BM25. No dependencies, no index build step worth caching."""

    def __init__(self, docs: list, k1: float = 1.5, b: float = 0.75):
        self.docs = docs
        self.k1, self.b = k1, b
        self.N = len(docs) or 1
        self.freqs = [Counter(d.tokens) for d in docs]
        self.lengths = [len(d.tokens) or 1 for d in docs]
        self.avg_len = sum(self.lengths) / self.N
        df = Counter()
        for f in self.freqs:
            df.update(f.keys())
        self.idf = {
            t: math.log(1 + (self.N - n + 0.5) / (n + 0.5))
            for t, n in df.items()
        }

    def search(self, query: str, limit: int = 5, services: list = None) -> list:
        q = tokenize(query)
        hits = []
        for i, doc in enumerate(self.docs):
            # A service filter is a hard gate, not a boost. A runbook for a
            # different service is not weak evidence, it is wrong evidence, and
            # wrong evidence in an RCA report is worse than none.
            if services and doc.services and not (set(doc.services) & set(services)):
                continue
            f, dl = self.freqs[i], self.lengths[i]
            score, matched = 0.0, []
            for t in q:
                if t not in f:
                    continue
                num = f[t] * (self.k1 + 1)
                den = f[t] + self.k1 * (1 - self.b + self.b * dl / self.avg_len)
                score += self.idf.get(t, 0.0) * num / den
                matched.append(t)
            if score > 0:
                hits.append(Hit(doc, score, sorted(set(matched))))
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:limit]


class VectorIndex:
    """Pluggable dense retrieval.

    Left unimplemented on purpose. Wire an embedding model in here when the
    corpus has enough prose postmortems to justify it, and prove the gain with
    the eval harness before making it the default. The interface exists so that
    decision is a config change rather than a rewrite.
    """

    def __init__(self, docs: list, embed_fn=None):
        self.docs, self.embed_fn = docs, embed_fn
        if embed_fn is None:
            raise NotImplementedError(
                "No embedding function supplied. BM25 is the default retriever; "
                "see the module docstring for why, and eval/baseline.json for "
                "the measurement that backs it.")


def hybrid(bm25: BM25, query: str, limit: int = 5, services: list = None,
           vector: VectorIndex = None, alpha: float = 0.7) -> list:
    """Reciprocal-rank fusion of lexical and dense results.

    With no vector index this is BM25, which is the default path. The fusion is
    rank-based rather than score-based because BM25 scores and cosine
    similarities are not on a comparable scale and normalising them invents a
    relationship that is not there.
    """
    lexical = bm25.search(query, limit=limit * 2, services=services)
    if vector is None:
        return lexical[:limit]

    dense = vector.search(query, limit=limit * 2, services=services)
    fused = {}
    for rank_i, h in enumerate(lexical):
        fused[h.doc.id] = fused.get(h.doc.id, 0) + alpha / (60 + rank_i)
    for rank_i, h in enumerate(dense):
        fused[h.doc.id] = fused.get(h.doc.id, 0) + (1 - alpha) / (60 + rank_i)

    by_id = {h.doc.id: h for h in lexical + dense}
    out = [Hit(by_id[i].doc, s, by_id[i].matched)
           for i, s in sorted(fused.items(), key=lambda kv: kv[1], reverse=True)]
    return out[:limit]
