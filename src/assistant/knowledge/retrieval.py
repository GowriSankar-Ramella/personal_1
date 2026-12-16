"""Finding the passages that answer a question.

    hits = Retriever(kb).search("when did Ana join Project Atlas?", assistant="docs")

How (each step is visible in hit.why, so you can see why a passage ranked where it did):

 1. WHO MAY SEE WHAT (M3 boundary), BEFORE searching:
    only folders whose workspace is still in the settings, still points at the same
    place, and is allowed for this assistant (setting assistant_workspaces).
 2. TWO SEARCHES
    keyword  SQLite FTS5 (bm25; words are stemmed: "joined" finds "join")  top 30
    meaning  Chroma (cosine similarity of embeddings)                       top 30
    Keyword search is good at names, codes and exact terms; meaning search at paraphrases
    ("started working with" vs "joined").
 3. FUSE    Reciprocal Rank Fusion: score = sum of 1 / (60 + rank) over both lists.
            Ranks, not raw scores, so the two very different scales don't need calibrating.
 4. RE-RANK a small local formula over the fused candidates:
              0.45 x meaning similarity        (how close in meaning)
            + 0.30 x word coverage             (share of the question's words present)
            + 0.25 x fused rank score          (agreement of the two searches)
            + 0.05 exact phrase  + 0.05 x words in the title/heading
            A cross-encoder model would re-rank better but means another download
            and is slower; this is explainable and good enough to measure (see eval).
 5. CHECK EACH HIT AGAINST THE DISK
            file deleted / now excluded / now hidden / outside the boundary -> dropped
            file changed since it was indexed -> kept but marked stale, re-index queued
 6. ENOUGH?  the best passage must score at least knowledge_min_relevance AND either
            contain half of the question's words or be very close in meaning (similarity
            >= 0.6). Otherwise the answer is "the documents don't cover this" instead of
            guessing from weak passages ("expiry date of my passport" must not be answered
            from a spreadsheet just because it has a column called "Date").
"""
import json
import math
import re
from collections import OrderedDict
from dataclasses import asdict, dataclass, field

from sqlalchemy import text
from sqlalchemy.orm import Session

from assistant.boundary import OutsideBoundaryError
from assistant.domain import utc_now
from assistant.knowledge.indexer import excluded
from assistant.knowledge.store import embed_text
from assistant.store import open_store

CANDIDATES = 30
RRF_K = 60
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
STOPWORDS = set("""a an the and or but if of to in on at by for with from about as into over after before
is are was were be been being do does did have has had what which who whom whose when where why how
this that these those it its i me my we our you your he she they them their his her than then so
not no yes can could would should will shall may might must there here all any each some such
""".split())


def query_terms(query: str) -> list[str]:
    seen, out = set(), []
    for w in _WORD.findall(query.lower()):
        if w not in STOPWORDS and len(w) > 1 and w not in seen:
            seen.add(w)
            out.append(w)
    return out


def _stem(word: str) -> str:
    """A tiny stemmer for word coverage (FTS5 has its own): joined/joins/joining -> join."""
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


@dataclass
class Hit:
    chunk_id: str
    document_id: str
    workspace: str
    path: str
    title: str
    location: str
    text: str
    score: float = 0.0
    keyword_rank: int | None = None
    meaning_rank: int | None = None
    similarity: float = 0.0
    coverage: float = 0.0
    why: list[str] = field(default_factory=list)
    stale: bool = False
    version_group: str | None = None
    conflicts: list[dict] = field(default_factory=list)

    def to_dict(self, explain: bool = True) -> dict:
        d = asdict(self)
        d["score"] = round(self.score, 4)
        d["similarity"] = round(self.similarity, 4)
        d["coverage"] = round(self.coverage, 4)
        if not explain:
            d.pop("why")
        return d


@dataclass
class SearchResult:
    query: str
    hits: list[Hit]
    answerable: bool
    reason: str
    searched: dict

    def to_dict(self, explain: bool = True) -> dict:
        return {"query": self.query, "answerable": self.answerable, "reason": self.reason,
                "searched": self.searched, "hits": [h.to_dict(explain) for h in self.hits]}


class Retriever:
    _query_vectors: "OrderedDict[tuple, list[float]]" = OrderedDict()     # small LRU, shared

    def __init__(self, kb, queue=None, engine=None):
        self.kb = kb
        self.queue = queue
        self.engine = engine or kb.engine

    # ---- 1. who may see what ---------------------------------------------------------------

    def allowed_sources(self, assistant: str | None) -> dict[str, object]:
        s = self.kb.settings
        allowed_ws = set(s.workspaces)
        if assistant and assistant in s.assistant_workspaces:
            allowed_ws &= set(s.assistant_workspaces[assistant])
        out = {}
        for d in self.kb.sources():
            source = self.kb.source(d["id"])
            if source.workspace in allowed_ws and self.kb.source_visible(source):
                out[source.id] = source
        return out

    # ---- 2. the two searches ----------------------------------------------------------------

    def _keyword(self, session, terms: list[str], source_ids: list[str], limit: int,
                 document_id: str | None) -> list[str]:
        if not terms:
            return []
        match = " OR ".join('"' + t.replace('"', "") + '"' for t in terms)
        sql = ("SELECT f.chunk_id FROM kb_chunks_fts f JOIN kb_chunks c ON c.id = f.chunk_id "
               "JOIN kb_documents d ON d.id = c.document_id "
               "WHERE kb_chunks_fts MATCH :m AND d.status = 'indexed' "
               "AND d.source_id IN (SELECT value FROM json_each(:sources)) "
               + ("AND d.id = :doc " if document_id else "") +
               "ORDER BY bm25(kb_chunks_fts, 0.0, 2.0, 1.5, 1.0) LIMIT :n")
        params = {"m": match, "sources": json.dumps(source_ids), "n": limit, "doc": document_id}
        return list(session.execute(text(sql), params).scalars())

    def query_vector(self, query: str) -> list[float]:
        embedder = self.kb.embedder()
        key = (embedder.name, query)
        cache = Retriever._query_vectors
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        vector = embedder.embed([query])[0]
        cache[key] = vector
        if len(cache) > 256:
            cache.popitem(last=False)
        return vector

    def _meaning(self, vector, workspaces: list[str], limit: int, document_id: str | None) -> list[tuple[str, float]]:
        collection = self.kb.collection()
        total = collection.count()
        if not total or not workspaces:
            return []
        where = {"document_id": document_id} if document_id else {"workspace": {"$in": workspaces}}
        found = collection.query(query_embeddings=[vector], n_results=min(limit, total), where=where)
        return [(i, 1 - d) for i, d in zip(found["ids"][0], found["distances"][0])]

    # ---- the whole thing ------------------------------------------------------------------

    def search(self, query: str, assistant: str | None = None, top_k: int | None = None,
               document_id: str | None = None, path_prefix: str | None = None) -> SearchResult:
        s = self.kb.settings
        top_k = top_k or s.knowledge_top_k
        sources = self.allowed_sources(assistant)
        terms = query_terms(query)
        searched = {"assistant": assistant, "folders": len(sources),
                    "workspaces": sorted({src.workspace for src in sources.values()})}
        if not sources:
            return SearchResult(query, [], False, "no indexed folders are available to this assistant", searched)
        vector = self.query_vector(query)
        with Session(self.engine) as session:
            keyword_ids = self._keyword(session, terms, list(sources), CANDIDATES, document_id)
            meaning = self._meaning(vector, searched["workspaces"], CANDIDATES * 2, document_id)
            ids = set(keyword_ids) | {i for i, _ in meaning}
            rows = {}
            if ids:
                rows = {r.id: r for r in session.execute(text(
                    "SELECT c.id, c.document_id, c.location, c.text, d.workspace, d.path, d.title, d.source_id, "
                    "d.size, d.mtime_ns, d.version_group FROM kb_chunks c JOIN kb_documents d ON d.id = c.document_id "
                    "WHERE d.status = 'indexed' AND c.id IN (SELECT value FROM json_each(:ids))"),
                    {"ids": json.dumps(sorted(ids))})}
        # only passages from allowed folders (Chroma's filter is by workspace; this is by folder)
        def ok(cid):
            r = rows.get(cid)
            return r is not None and r.source_id in sources and (not path_prefix or r.path.startswith(path_prefix))
        keyword_ids = [i for i in keyword_ids if ok(i)]
        meaning = [(i, sim) for i, sim in meaning if ok(i)][:CANDIDATES]
        searched.update({"keyword_candidates": len(keyword_ids), "meaning_candidates": len(meaning)})

        # ---- 3. fuse
        fused: dict[str, float] = {}
        k_rank = {cid: n for n, cid in enumerate(keyword_ids, 1)}
        m_rank = {cid: n for n, (cid, _) in enumerate(meaning, 1)}
        sims = dict(meaning)
        for cid in set(k_rank) | set(m_rank):
            fused[cid] = sum(1 / (RRF_K + r[cid]) for r in (k_rank, m_rank) if cid in r)
        # ---- 4. re-rank
        missing_sim = [cid for cid in fused if cid not in sims]
        if missing_sim:                                  # keyword-only hits: similarity from cached vectors
            vectors = self.kb.embed([embed_text(rows[c].title, rows[c].location, rows[c].text) for c in missing_sim])
            for cid, v in zip(missing_sim, vectors):
                sims[cid] = cosine(vector, v)
        phrase = " ".join(_WORD.findall(query.lower()))
        hits = []
        for cid, rrf in fused.items():
            r = rows[cid]
            body = f"{r.title} {r.path} {r.location} {r.text}".lower()
            body_stems = {_stem(w) for w in _WORD.findall(body)}
            covered = sorted(t for t in terms if _stem(t) in body_stems)
            coverage = len(covered) / len(terms) if terms else 0.0
            head_stems = {_stem(w) for w in _WORD.findall(f"{r.title} {r.path} {r.location}".lower())}
            in_heading = len([t for t in terms if _stem(t) in head_stems]) / len(terms) if terms else 0.0
            has_phrase = len(phrase.split()) >= 2 and phrase in " ".join(_WORD.findall(r.text.lower()))
            sim = max(0.0, sims.get(cid, 0.0))
            score = 0.45 * sim + 0.30 * coverage + 0.25 * (rrf / (2 / (RRF_K + 1))) \
                + (0.05 if has_phrase else 0.0) + 0.05 * in_heading
            why = []
            if cid in k_rank:
                why.append(f"keyword search #{k_rank[cid]}")
            if cid in m_rank:
                why.append(f"meaning search #{m_rank[cid]} (similarity {sim:.2f})")
            else:
                why.append(f"meaning similarity {sim:.2f}")
            why.append(f"has {len(covered)}/{len(terms)} of your words" + (f": {', '.join(covered)}" if covered else ""))
            if has_phrase:
                why.append("contains the exact phrase")
            if in_heading:
                why.append("your words are in its title/heading")
            why.append(f"score = 0.45x{sim:.2f} + 0.30x{coverage:.2f} + 0.25x{rrf / (2 / (RRF_K + 1)):.2f}"
                       f"{' + 0.05' if has_phrase else ''}{f' + 0.05x{in_heading:.2f}' if in_heading else ''}"
                       f" = {score:.3f}")
            hits.append(Hit(cid, r.document_id, r.workspace, r.path, r.title, r.location, r.text, score,
                            k_rank.get(cid), m_rank.get(cid), sim, coverage, why,
                            version_group=r.version_group))
            hits[-1]._disk = (r.source_id, r.size, r.mtime_ns)
        hits.sort(key=lambda h: (-h.score, h.path, h.location))

        # ---- 5. check against the disk, ---- 6. enough?
        final: list[Hit] = []
        for hit in hits:
            if len(final) >= top_k:
                break
            if self._visible_on_disk(hit, sources):
                final.append(hit)
        threshold = s.knowledge_min_relevance
        best = final[0] if final else None
        if best and best.score >= threshold and (best.coverage >= 0.5 or best.similarity >= 0.6):
            final = [h for h in final if h.score >= threshold * 0.6]
            answerable, reason = True, f"best passage scores {final[0].score:.2f} (needed {threshold:.2f})"
        elif best:
            answerable = False
            reason = (f"the closest passage scores {best.score:.2f} (needed {threshold:.2f}) and has "
                      f"{best.coverage:.0%} of your words at similarity {best.similarity:.2f} (needed half "
                      "the words, or similarity 0.60): the documents don't seem to cover this")
        else:
            answerable, reason = False, "nothing in the available documents matches"
        self._attach_conflicts(final, terms)
        for h in final:
            if hasattr(h, "_disk"):
                del h._disk
        return SearchResult(query, final if answerable else final[:2], answerable, reason, searched)

    def _visible_on_disk(self, hit: Hit, sources: dict) -> bool:
        source_id, size, mtime_ns = hit._disk
        source = sources[source_id]
        boundary = self.kb.boundary()
        try:
            real = boundary.resolve(hit.workspace, hit.path)           # hidden now? outside? -> refused
        except OutsideBoundaryError:
            return False
        folder_rel = source.path.rstrip("/")
        inside = hit.path[len(folder_rel) + 1:] if folder_rel else hit.path
        if excluded(hit.path, source.exclude or []) or excluded(inside, source.exclude or []):
            return False
        try:
            st = real.stat()
        except OSError:
            self._reindex(source_id, "a file was deleted since it was indexed")
            return False
        if (st.st_size, st.st_mtime_ns) != (size, mtime_ns):
            hit.stale = True
            hit.why.append("the file changed after it was indexed: this passage may be out of date "
                           "(re-indexing has been queued)")
            self._reindex(source_id, "a file changed since it was indexed")
        return True

    def _reindex(self, source_id: str, reason: str) -> None:
        if self.queue is None:
            return
        with open_store(self.engine) as store:
            self.queue.enqueue(store.session, "knowledge.index", {"source_id": source_id},
                               dedupe_key=f"knowledge.index:{source_id}", reason=reason)

    def _attach_conflicts(self, hits: list[Hit], terms: list[str]) -> None:
        """Show a disagreement next to a passage only when it is relevant there: the passage
        contains the disputed sentence, or (for ones the model found) the question is about its topic."""
        if not hits:
            return
        ids = {h.document_id for h in hits}
        squash = lambda t: " ".join(t.split()).lower()            # noqa: E731
        stems = {_stem(t) for t in terms}
        for c in self.kb.conflicts("open"):
            for h in hits:
                if h.document_id not in (c["a"]["document_id"], c["b"]["document_id"]):
                    continue
                mine, other = (c["a"], c["b"]) if h.document_id == c["a"]["document_id"] else (c["b"], c["a"])
                about_topic = bool(stems & {_stem(w) for w in _WORD.findall(c["topic"].lower())})
                if (mine["claim"] and squash(mine["claim"]) in squash(h.text)) or \
                        (c["kind"] != "numbers_differ" and about_topic):
                    h.conflicts.append({"id": c["id"], "kind": c["kind"], "topic": c["topic"],
                                        "other_path": other["path"], "other_says": other["claim"],
                                        "this_says": mine["claim"], "other_in_results": other["document_id"] in ids})


# ---- measuring retrieval quality --------------------------------------------------------

def run_eval(kb, questions: list[dict], k: int | None = None, assistant: str | None = None) -> dict:
    """questions: [{"id", "question", "relevant": ["path or part of a path", ...], "answerable": bool}]
    Measures:
      hit@k        share of answerable questions with a relevant document in the top k
      mrr          mean of 1/rank of the first relevant passage (1.0 = always first)
      answerable   share of questions where "answerable" was judged right (incl. no-answer ones)
      score        the mean of the three: one number to compare runs
    """
    retriever = Retriever(kb)
    k = k or kb.settings.knowledge_top_k
    rows, hit_sum, rr_sum, judged, n_answerable = [], 0.0, 0.0, 0, 0
    for q in questions:
        result = retriever.search(q["question"], assistant=assistant, top_k=k)
        expected = q.get("answerable", True)
        rank = None
        if expected:
            n_answerable += 1
            for n, h in enumerate(result.hits if result.answerable else [], 1):
                if any(rel.lower() in h.path.lower() for rel in q.get("relevant", [])):
                    rank = n
                    break
            hit_sum += rank is not None
            rr_sum += 1 / rank if rank else 0.0
        right = result.answerable == expected
        judged += right
        rows.append({"id": q.get("id"), "question": q["question"], "expected_answerable": expected,
                     "said_answerable": result.answerable, "first_relevant_rank": rank,
                     "top": [f"{h.path} ({h.location}) {h.score:.2f}" for h in result.hits[:3]]})
    hit = hit_sum / n_answerable if n_answerable else 0.0
    mrr = rr_sum / n_answerable if n_answerable else 0.0
    ans = judged / len(questions) if questions else 0.0
    s = kb.settings
    return {"at": utc_now().isoformat(), "questions": len(questions), "k": k,
            "hit_at_k": round(hit, 4), "mrr": round(mrr, 4), "answerable_accuracy": round(ans, 4),
            "score": round((hit + mrr + ans) / 3, 4),
            "config": {"embedder": kb.embedder().name, "chunk_size": s.knowledge_chunk_size,
                       "chunk_overlap": s.knowledge_chunk_overlap, "min_relevance": s.knowledge_min_relevance},
            "details": rows}


def question_set_id(questions: list[dict]) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(questions, sort_keys=True).encode()).hexdigest()[:12]


def record_eval(path, result: dict, questions: list[dict]) -> dict:
    """Append to the history file and compare with the last run on the SAME question set."""
    set_id = question_set_id(questions)
    previous = None
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("question_set") == set_id:
                previous = row
    result = {**result, "question_set": set_id}
    if previous:
        result["previous"] = {"at": previous["at"], "score": previous["score"]}
        result["change"] = round(result["score"] - previous["score"], 4)
        result["verdict"] = ("better" if result["change"] > 0.005 else
                             "worse" if result["change"] < -0.005 else "about the same")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({k: v for k, v in result.items() if k != "details"}) + "\n")
    return result


def eval_history(path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out

