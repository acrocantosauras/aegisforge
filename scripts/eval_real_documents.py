"""Retrieval evaluation on REAL third-party documents (open-source licence texts).

    python scripts/eval_real_documents.py --output out.json [--cache emb_cache.json]

Why licences: they are genuine, independently written, publicly available
documents that already ship inside the Python environment, so the run needs no
download and nobody can say the corpus was written to suit the retriever.  They
are legal prose with many near-duplicate passages across documents (GPL / LGPL /
MPL / Apache all talk about patents, warranty and termination), which is a fair
stress test for retrieval and for the answerability gate.

Ground truth: every answerable question names one or more gold documents and an
evidence regex.  A returned chunk is a HIT only if it comes from a gold document
AND its text matches the regex.  Each regex is checked against the real document
text before anything runs (and must fit inside a single chunk), so a mistake in
the ground truth fails loudly instead of silently lowering a score.
Unanswerable questions have no gold; success means nothing is returned.

Limits (also written into the output): ~7 documents, questions written by the
project author (not independent), one embedding model, gate thresholds taken from
a calibration on a DIFFERENT (synthetic) corpus.

Embedding provider comes from the environment: EMBEDDING_PROVIDER=openai with
EMBEDDING_API_KEY / EMBEDDING_BASE_URL / EMBEDDING_MODEL (OpenAI-compatible), or
deterministic (default; hash embedding, for a no-network smoke run).
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import random
import re
import sys
import sysconfig
import time

sys.path.insert(0, ".")
sys.path.insert(0, "src")

from aegisforge.domain.models import RetrievalQuery
from aegisforge.rag.embeddings import DeterministicEmbeddingProvider, OpenAIEmbeddingProvider
from aegisforge.rag.hybrid import HybridRetrievalService, get_reranker
from aegisforge.rag.ingestion import chunk_text
from aegisforge.rag.relevance import AnswerabilityPolicy
from aegisforge.rag.retrieval import RetrievalService
from aegisforge.rag.vector_store import InMemoryVectorStore, VectorStoreEntry

ORG = "org-eval"

# document id -> glob relative to site-packages
DOCS = {
    "gpl3": "pystray-*.dist-info/COPYING",
    "gpl2": "speechrecognition-*.dist-info/licenses/LICENSE-FLAC.txt",
    "lgpl21": "adodbapi/license.txt",
    "lgpl3": "psycopg-[0-9]*.dist-info/licenses/LICENSE.txt",
    "mpl2": "pathspec-*.dist-info/licenses/LICENSE",
    "apache2": "distro-*.dist-info/LICENSE",
    "psf": "typing_extensions-*.dist-info/licenses/LICENSE",
}

# (question, [gold docs], evidence regex on whitespace-normalised chunk text, kind)
# kind: direct = uses the document's own words; paraphrase = plain-language wording.
ANSWERABLE = [
    ("If someone sues over a patent in the work, what happens to the patent licenses?", ["apache2"], r"institute patent litigation", "paraphrase"),
    ("Do I have to pass on a copy of the license when I redistribute the Work?", ["apache2"], r"give any other recipients of the Work or Derivative Works a copy of this License", "direct"),
    ("Can I use the licensor's trade names or product names?", ["apache2"], r"does not grant permission to use the trade names", "paraphrase"),
    ("Is the licensor liable for damages arising from use of the Work?", ["apache2"], r"In no event and under no legal theory", "paraphrase"),
    ("Does the Apache license come with any warranty?", ["apache2"], r"WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND", "direct"),
    ("What happens to changes I submit back to the project unless I say otherwise?", ["apache2"], r"Unless You explicitly state otherwise, any Contribution intentionally submitted", "paraphrase"),
    ("May I charge money for support when I redistribute the Work?", ["apache2"], r"charge a fee for, acceptance of support, warranty, indemnity", "paraphrase"),
    ("What kind of copyright permission does each contributor give?", ["apache2"], r"perpetual, worldwide, non-exclusive, no-charge, royalty-free, irrevocable copyright license", "paraphrase"),
    ("How long must a written offer for source code stay valid?", ["gpl3", "gpl2"], r"at least three years", "direct"),
    ("Can my rights be reinstated after I violate the GPL terms?", ["gpl3"], r"reinstated", "direct"),
    ("May I add further restrictions on the rights granted to recipients?", ["gpl3"], r"You may not impose any further restrictions", "direct"),
    ("What is Installation Information for a User Product?", ["gpl3"], r"Installation Information", "direct"),
    ("What are essential patent claims?", ["gpl3"], r"essential patent claims", "direct"),
    ("Is there a special rule for combining with the Affero license?", ["gpl3"], r"GNU Affero General Public License", "direct"),
    ("What does it mean to propagate a work?", ["gpl3"], r"means to do anything with it that, without permission", "direct"),
    ("What notices must an interactive program display to users?", ["gpl3"], r"Appropriate Legal Notices", "direct"),
    ("Do modified files have to say that I changed them?", ["gpl2"], r"prominent notices stating that you changed the files", "paraphrase"),
    ("Am I forced to accept the GPL version 2 license?", ["gpl2"], r"You are not required to accept this License", "paraphrase"),
    ("What if a court judgment stops me from meeting the license conditions?", ["gpl2"], r"If, as a consequence of a court judgment", "paraphrase"),
    ("Who may publish new versions of the GPL version 2?", ["gpl2"], r"Free Software Foundation may publish revised and/or new versions", "paraphrase"),
    ("What should I do to use parts of the program in other free programs with different distribution terms?", ["gpl2"], r"write to the author to ask for permission", "paraphrase"),
    ("What is a work that uses the Library?", ["lgpl21"], r"work that uses the Library", "direct"),
    ("Can LGPL code be switched to the ordinary GPL?", ["lgpl21"], r"opt to apply the terms of the ordinary GNU General Public License", "paraphrase"),
    ("What must be provided so users can relink with a modified library?", ["lgpl21", "lgpl3"], r"relink", "direct"),
    ("How does LGPL version 3 relate to GPL version 3?", ["lgpl3"], r"incorporates the terms and conditions of version 3 of the GNU General Public License, supplemented by the additional permissions", "paraphrase"),
    ("What is a Combined Work?", ["lgpl3"], r"Combined Work", "direct"),
    ("What is the Larger Work provision?", ["mpl2"], r"Larger Work", "direct"),
    ("How many days do I have to fix a violation to keep my license?", ["mpl2"], r"30 days", "paraphrase"),
    ("What happens to patent licenses if I claim a Contributor Version infringes my patent?", ["mpl2"], r"directly or indirectly infringes", "paraphrase"),
    ("Under what terms must Source Code Form be distributed?", ["mpl2"], r"must be under the terms of this License", "paraphrase"),
    ("What is a Secondary License?", ["mpl2"], r"Secondary License", "direct"),
    ("What is the notice for code incompatible with secondary licenses?", ["mpl2"], r"Incompatible With Secondary Licenses", "direct"),
    ("Who created the Python language according to the history section?", ["psf"], r"Guido van Rossum", "paraphrase"),
    ("Can PSF trademarks be used in advertising under this license?", ["psf"], r"does not grant permission to use PSF trademarks", "paraphrase"),
    ("Must I summarize the changes I make to Python in derivative works?", ["psf"], r"brief summary of the changes made to Python", "paraphrase"),
    ("Which jurisdiction's law governs the PSF license agreement?", ["psf"], r"Commonwealth of Virginia", "paraphrase"),
    ("What is CNRI?", ["psf"], r"Corporation for National Research Initiatives", "direct"),
    ("What is the BeOpen license about?", ["psf"], r"BeOpen", "direct"),
    ("Is the GPL version 3 provided with any warranty?", ["gpl3"], r"Disclaimer of Warranty", "direct"),
    ("What does the GPL version 2 say about no warranty?", ["gpl2"], r"NO WARRANTY", "direct"),
]

UNANSWERABLE = [
    ("How much does a commercial license cost?", "off_topic"),
    ("What is the minimum supported Python version?", "off_topic"),
    ("How do I install the package with pip?", "off_topic"),
    ("Does the software support GPU acceleration?", "off_topic"),
    ("What is the customer support phone number?", "off_topic"),
    ("Is the software compliant with GDPR?", "off_topic"),
    ("What is the uptime SLA?", "off_topic"),
    ("Which cloud regions are supported?", "off_topic"),
    ("How do I report a security vulnerability?", "off_topic"),
    ("What database does the application use for storage?", "off_topic"),
    ("What is the refund policy for purchases?", "off_topic"),
    ("What is the company's remote work policy?", "off_topic"),
    ("How do I configure single sign-on with Okta?", "off_topic"),
    ("What is the capital of France?", "off_topic"),
    ("What is the recipe for chocolate cake?", "off_topic"),
    ("What were last quarter's revenue figures?", "off_topic"),
    ("How do I reset my password?", "off_topic"),
    ("What is the release schedule for the next version?", "off_topic"),
    ("How do I open a pull request on GitHub to contribute code?", "near_miss"),
    ("What fine in dollars is charged for violating the license?", "near_miss"),
    ("Does the license allow use in nuclear power plants?", "near_miss"),
    ("Which companies have been sued for violating the license?", "near_miss"),
]


def load_docs(docs_dir: str | None = None) -> dict[str, str]:
    """Documents by id: from ``docs_dir/<id>.txt`` if given, else from installed packages."""
    root = sysconfig.get_paths()["purelib"]
    docs = {}
    for doc_id, pattern in DOCS.items():
        if docs_dir:
            with open(os.path.join(docs_dir, f"{doc_id}.txt"), encoding="utf-8", errors="replace") as fh:
                docs[doc_id] = fh.read()
            continue
        found = sorted(glob.glob(os.path.join(root, pattern)))
        if not found:
            raise SystemExit(f"document {doc_id} not found: {pattern}")
        with open(found[0], encoding="utf-8", errors="replace") as fh:
            docs[doc_id] = fh.read()
    return docs


def norm(text: str) -> str:
    return " ".join(text.split())


class CachedEmbedder:
    """Wraps a provider with an on-disk cache and rate-limit retries."""

    def __init__(self, inner, cache_path: str | None) -> None:
        self.inner, self.path = inner, cache_path
        self.cache: dict[str, list[float]] = {}
        self.api_calls = 0
        if cache_path and os.path.exists(cache_path):
            with open(cache_path, encoding="utf-8") as fh:
                self.cache = json.load(fh)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        missing = [t for t in dict.fromkeys(texts) if t not in self.cache]
        for i in range(0, len(missing), 32):
            batch = missing[i : i + 32]
            for attempt in range(6):
                try:
                    vecs = self.inner.embed_texts(batch)
                    break
                except Exception as exc:
                    if "429" not in str(exc) or attempt == 5:
                        raise
                    time.sleep(8 * (attempt + 1))
            self.api_calls += 1
            self.cache.update(zip(batch, vecs))
        if missing and self.path:
            with open(self.path, "w", encoding="utf-8") as fh:
                json.dump(self.cache, fh)
        return [self.cache[t] for t in texts]

    def embed_text(self, text: str) -> list[float]:
        return self.embed_texts([text])[0]


def make_provider(cache: str | None):
    kind = (os.environ.get("EMBEDDING_PROVIDER") or "deterministic").lower()
    if kind == "deterministic":
        return DeterministicEmbeddingProvider(dimension=384), "deterministic hash embedding"
    inner = OpenAIEmbeddingProvider(
        api_key=os.environ["EMBEDDING_API_KEY"],
        model=os.environ.get("EMBEDDING_MODEL", "text-embedding-3-small"),
        dimension=384,
        base_url=os.environ.get("EMBEDDING_BASE_URL", "https://api.openai.com/v1"),
    )
    return CachedEmbedder(inner, cache), f"{os.environ.get('EMBEDDING_MODEL')} (384 dimensions)"


def bootstrap_ci(values: list[float], n: int = 2000, seed: int = 7) -> list[float]:
    if not values:
        return [0.0, 0.0]
    rng = random.Random(seed)
    means = sorted(sum(rng.choice(values) for _ in values) / len(values) for _ in range(n))
    return [round(means[int(0.025 * n)], 3), round(means[int(0.975 * n) - 1], 3)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--output", required=True)
    ap.add_argument("--cache", default=None, help="embedding cache file (re-runs cost nothing)")
    ap.add_argument("--docs-dir", default=None, help="folder with <id>.txt for each document id (default: installed packages)")
    ap.add_argument("--dump-docs", default=None, help="write the documents to this folder (so a run can be reproduced elsewhere) and exit")
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--gate", default="0.7,0.8,3", help="vector,coverage,matched for the 'gate' configuration")
    args = ap.parse_args()

    docs = load_docs(args.docs_dir)
    if args.dump_docs:
        os.makedirs(args.dump_docs, exist_ok=True)
        for doc_id, text in docs.items():
            with open(os.path.join(args.dump_docs, f"{doc_id}.txt"), "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
        print("wrote", len(docs), "documents to", args.dump_docs)
        return 0
    chunks = []
    for doc_id, text in docs.items():
        for c in chunk_text(text, document_id=doc_id, source=f"{doc_id}.txt", chunk_size=512, chunk_overlap=50):
            chunks.append((f"{doc_id}-{c.position}", doc_id, c.content))
    print(f"documents={len(docs)} chunks={len(chunks)} bytes={sum(len(t) for t in docs.values())}")

    # --- validate the ground truth against the real text ---------------------
    problems = []
    for q, gold, rx, _kind in ANSWERABLE:
        if not any(d in gold and re.search(rx, norm(t)) for _, d, t in chunks):
            problems.append(f"no single chunk of {gold} matches /{rx}/ for: {q}")
    if problems:
        print("GROUND TRUTH PROBLEMS:\n  " + "\n  ".join(problems))
        return 2

    provider, provider_name = make_provider(args.cache)
    store = InMemoryVectorStore()
    vecs = provider.embed_texts([t for _, _, t in chunks])
    store.add(
        [VectorStoreEntry(id=cid, content=t, embedding=v, metadata={"document_id": d, "source": f"{d}.txt", "organization_id": ORG})
         for (cid, d, t), v in zip(chunks, vecs)],
        organization_id=ORG,
    )
    qs = [q for q, *_ in ANSWERABLE] + [q for q, _ in UNANSWERABLE]
    provider.embed_texts(qs)  # one batched pass (cached)

    vs, cov, mt = args.gate.split(",")
    configs = {
        "no_gate": None,
        "gate": AnswerabilityPolicy(min_vector_score=float(vs), min_term_coverage=float(cov), min_matched_terms=int(mt)),
    }

    def run(policy):
        base = RetrievalService(provider, store, policy=policy)
        hybrid = HybridRetrievalService(semantic=base, vector_store=store, reranker=get_reranker("deterministic"), lexical_top_k=10)

        def query(text):
            return RetrievalQuery(query=text, organization_id=ORG, top_k=args.top_k, similarity_threshold=0.0)

        return {"vector": lambda t: base.retrieve(query(t)), "hybrid": lambda t: hybrid.retrieve(query(t)).results}

    report: dict = {
        "corpus": {"documents": {k: len(v) for k, v in docs.items()},
                   "sha256": {k: hashlib.sha256(v.encode("utf-8")).hexdigest()[:16] for k, v in docs.items()}, "chunks": len(chunks), "embeddings": provider_name,
                   "answerable_questions": len(ANSWERABLE), "unanswerable_questions": len(UNANSWERABLE), "top_k": args.top_k},
        "limits": [
            "7 licence documents (about 150 KB); questions written by the project author, not independent",
            "one embedding model; gate thresholds were calibrated on a different, synthetic corpus",
            "retrieval only: this does not test the model-written answer",
        ],
        "results": {},
    }
    for cname, policy in configs.items():
        for sname, fn in run(policy).items():
            per_q, rr = [], []
            by_kind: dict[str, list[float]] = {"direct": [], "paraphrase": []}
            ranks = {1: [], 3: [], 5: []}
            misses = []
            lenient, wrongly_declined = [], []
            for q, gold, rx, kind in ANSWERABLE:
                results = fn(q)
                rank = next((i for i, r in enumerate(results, 1)
                             if r.source.removesuffix(".txt") in gold and re.search(rx, norm(r.content))), None)
                # Lenient: licences copy each other's clauses, so evidence in ANY returned
                # chunk of any document counts (the strict rank above needs the gold document).
                lenient.append(1.0 if any(re.search(rx, norm(r.content)) for r in results) else 0.0)
                if not results:
                    wrongly_declined.append(q)
                for k, hits in ranks.items():
                    hits.append(1.0 if rank is not None and rank <= k else 0.0)
                rr.append(1.0 / rank if rank else 0.0)
                by_kind[kind].append(1.0 if rank is not None and rank <= args.top_k else 0.0)
                if rank is None:
                    misses.append({"question": q, "returned": len(results), "sources": [r.source for r in results]})
                per_q.append(rank)
            fp = [{"question": q, "kind": kind, "returned": len(fn(q))} for q, kind in UNANSWERABLE]
            declined = [x for x in fp if x["returned"] == 0]
            near = [x for x in fp if x["kind"] == "near_miss"]
            report["results"][f"{cname}/{sname}"] = {
                "recall@1": round(sum(ranks[1]) / len(ranks[1]), 3),
                "recall@3": round(sum(ranks[3]) / len(ranks[3]), 3),
                "recall@5": round(sum(ranks[5]) / len(ranks[5]), 3),
                "recall@5_ci95": bootstrap_ci(ranks[5]),
                "recall@5_lenient_any_document": round(sum(lenient) / len(lenient), 3),
                "recall@5_lenient_ci95": bootstrap_ci(lenient),
                "answerable_wrongly_declined": f"{len(wrongly_declined)}/{len(ANSWERABLE)}",
                "mrr": round(sum(rr) / len(rr), 3),
                "recall@5_direct": round(sum(by_kind["direct"]) / max(1, len(by_kind["direct"])), 3),
                "recall@5_paraphrase": round(sum(by_kind["paraphrase"]) / max(1, len(by_kind["paraphrase"])), 3),
                "unanswerable_declined": f"{len(declined)}/{len(fp)}",
                "unanswerable_declined_rate": round(len(declined) / len(fp), 3),
                "near_miss_declined": f"{sum(1 for x in near if x['returned'] == 0)}/{len(near)}",
                "unanswerable_wrongly_answered": [x["question"] for x in fp if x["returned"] > 0],
                "answerable_missed": misses,
            }
    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    for name, r in report["results"].items():
        print(f"{name:16s} R@1={r['recall@1']} R@3={r['recall@3']} R@5={r['recall@5']} {r['recall@5_ci95']} lenient={r['recall@5_lenient_any_document']} MRR={r['mrr']} wrong_decline={r['answerable_wrongly_declined']} "
              f"direct={r['recall@5_direct']} para={r['recall@5_paraphrase']} declined={r['unanswerable_declined']} near_miss={r['near_miss_declined']}")
    if isinstance(provider, CachedEmbedder):
        print("embedding API calls:", provider.api_calls)
    return 0


if __name__ == "__main__":
    sys.exit(main())
