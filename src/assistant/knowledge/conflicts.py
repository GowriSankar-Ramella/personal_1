"""Finding documents that disagree, and SHOWING it (never quietly picking a winner).

Two ways, from cheap to expensive:

1. compare_versions (free, no model, runs at the end of every index run):
   two versions of the same paper (a "version group", see store.group_versions) often
   say the same sentence with a different number: "we enrolled 120 participants" vs
   "we enrolled 132 participants". Sentences that match word-for-word apart from their
   numbers are recorded as a conflict of kind "numbers_differ".

2. scan_with_model (a job, "knowledge.conflicts", uses the model through the gateway):
   finds pairs of passages from DIFFERENT documents that are about the same thing
   (close vectors) and asks the model whether they contradict each other. Each pair
   is asked about once (a "checked" row remembers it), so re-running costs nothing new.

Conflicts are shown by `assistant knowledge conflicts`, the API, and next to any
passage the assistants quote from a document that has one.
"""
import json
import re

from langchain_core.messages import HumanMessage, SystemMessage
from sqlalchemy import select
from sqlalchemy.orm import Session

from assistant.models import KbChunkRow, KbConflictRow, KbDocumentRow

_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*%?")
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
MAX_PER_PAIR = 10


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE.split(text) if len(s.strip()) > 20]


def _shape(sentence: str) -> tuple[frozenset, tuple]:
    words = frozenset(w.lower() for w in _WORD.findall(sentence))
    numbers = tuple(_NUMBER.findall(sentence))
    return words, numbers


def _doc_sentences(session, document_id: str) -> list[tuple[str, frozenset, tuple]]:
    out = []
    for text in session.scalars(select(KbChunkRow.text).where(KbChunkRow.document_id == document_id)
                                .order_by(KbChunkRow.ordinal)):
        for s in _sentences(text):
            words, numbers = _shape(s)
            if numbers and len(words) >= 4:
                out.append((s, words, numbers))
    return out


def numbers_differ(a_sentences, b_sentences) -> list[tuple[str, str]]:
    """Pairs of sentences that are nearly the same words but carry different numbers."""
    found, used = [], set()
    for sa, wa, na in a_sentences:
        for sb, wb, nb in b_sentences:
            if na == nb or sb in used:
                continue
            overlap = len(wa & wb) / len(wa | wb)
            if overlap >= 0.75:
                found.append((sa, sb))
                used.add(sb)
                break
        if len(found) >= MAX_PER_PAIR:
            break
    return found


def compare_versions(kb) -> int:
    """Compare every pair of documents in the same version group. Returns new conflicts.

    Runs over ALL groups each time (not just what changed in this run), so a run that
    crashed after saving documents but before comparing them is made good by the next one.
    Already-recorded (or dismissed) conflicts are not added again."""
    with Session(kb.engine) as session:
        docs = {d.id: (d.path, d.version_group) for d in session.scalars(
            select(KbDocumentRow).where(KbDocumentRow.version_group.is_not(None)))}
        sentences = {doc_id: _doc_sentences(session, doc_id) for doc_id in docs}
    found = []                                     # read everything first, write afterwards:
    ids = sorted(docs)                             # never write while a read is still open
    for i, a_id in enumerate(ids):
        for b_id in ids[i + 1:]:
            if docs[a_id][1] != docs[b_id][1]:
                continue
            for sa, sb in numbers_differ(sentences[a_id], sentences[b_id]):
                found.append((a_id, b_id, sa, sb))
    added = 0
    for a_id, b_id, sa, sb in found:
        topic = " ".join(_NUMBER.sub("#", sa).split()[:12])
        if kb.add_conflict("numbers_differ", a_id, b_id, topic, sa, sb,
                           f"two versions of the same document ({docs[a_id][0]} / {docs[b_id][0]}) "
                           "give different numbers"):
            added += 1
    return added


# ---- with the model ----------------------------------------------------------------------

CHECKER = """\
You compare two passages from different documents of the same user.
Reply with JSON only: {"contradicts": true|false, "topic": "<what they disagree about, few words>",
"claim_a": "<what passage A says>", "claim_b": "<what passage B says>"}
"contradicts" is true only if both cannot be right at the same time (different dates, numbers,
names, conclusions about the same thing). Different topics, or one adding detail, is NOT a contradiction."""


def candidate_pairs(kb, limit: int) -> list[tuple[KbChunkRow, KbChunkRow, float]]:
    """Passages from different documents that are about the same thing, closest first,
    leaving out pairs that were already checked."""
    with Session(kb.engine) as session:
        checked = {(c.doc_a, c.doc_b, c.topic) for c in session.scalars(select(KbConflictRow))}
        chunks = {c.id: c for c in session.scalars(select(KbChunkRow))}
        for c in chunks.values():
            session.expunge(c)
    if len(chunks) < 2:
        return []
    collection = kb.collection()
    ids = list(chunks)
    pairs, seen = [], set()
    got = collection.get(ids=ids, include=["embeddings"])
    vectors = dict(zip(got["ids"], got["embeddings"]))
    for cid in ids:
        if cid not in vectors:
            continue
        hits = collection.query(query_embeddings=[vectors[cid]], n_results=min(5, len(vectors)))
        for other, distance in zip(hits["ids"][0], hits["distances"][0]):
            a, b = chunks[cid], chunks.get(other)
            if b is None or a.document_id == b.document_id:
                continue
            key = tuple(sorted((a.id, b.id)))
            if key in seen:
                continue
            seen.add(key)
            docs = tuple(sorted((a.document_id, b.document_id)))
            if (docs[0], docs[1], f"checked:{key[0]}:{key[1]}") in checked:
                continue
            similarity = 1 - distance
            if similarity >= 0.6:
                pairs.append((a, b, similarity))
    pairs.sort(key=lambda p: -p[2])
    return pairs[:limit]


def scan_with_model(app, limit: int = 10) -> dict:
    kb = app.knowledge
    found = checked = 0
    for a, b, _ in candidate_pairs(kb, limit):
        request = f"Passage A:\n{a.text[:3000]}\n\nPassage B:\n{b.text[:3000]}"
        result = app.gateway.invoke([SystemMessage(CHECKER), HumanMessage(request)], assistant="conflicts")
        checked += 1
        verdict = parse_verdict(result.message.content)
        key = sorted((a.id, b.id))
        if verdict and verdict.get("contradicts"):
            if kb.add_conflict("contradiction", a.document_id, b.document_id,
                               str(verdict.get("topic") or "disagreement"),
                               str(verdict.get("claim_a") or a.text[:300]),
                               str(verdict.get("claim_b") or b.text[:300]),
                               f"found by the model, passages {a.location} / {b.location}"):
                found += 1
        # Remember the pair was looked at, so the next scan does not pay for it again.
        kb.add_conflict("checked", a.document_id, b.document_id, f"checked:{key[0]}:{key[1]}", "", "",
                        status="checked")
    return {"pairs_checked": checked, "conflicts_found": found}


def parse_verdict(content) -> dict | None:
    text = content if isinstance(content, str) else " ".join(
        p.get("text", "") for p in content if isinstance(p, dict))
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return None
    try:
        value = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None
