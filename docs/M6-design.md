# M6 Design note: Answers from the user's documents

## The pieces

```
 folder on disk (inside a workspace)
       │  knowledge.index job (knowledge/indexer.py): list → decide → read → save → tidy
       ▼
 loaders.py   txt md pdf docx csv xlsx → sections ("page 3", "## Methods", "Hours rows 2-21") + tables
       │
 store.py     split (LangChain RecursiveCharacterTextSplitter) → embed (embedder.py, cached) →
              Chroma: one vector per passage          SQLite: documents, passages, FTS5, tables
       ▲                                                   (the truth; Chroma is derived)
       │
 retrieval.py  boundary → keyword (FTS5 bm25) + meaning (Chroma) → RRF → re-rank (why) → disk check → enough?
       │
 agents/tools.py   search_documents · list_documents · search_in_document · read_passage
                   list_tables · describe_table · query_table (tables.py: read-only SQL)
       │                       labels every passage [S1], [S2] ...
 agents/chat.py    checks the answer's citations, adds the "Sources:" footer
```

## Decisions and why

**SQLite is the truth; Chroma is a copy.** The passage text, the keyword index and the file hashes all live in the app's SQLite database. Chroma holds only vectors, keyed by passage id. So:
- one SQLite transaction decides whether a document is indexed;
- a damaged or missing vector store is rebuilt from SQLite, without reading any files (`repair`, `rebuild`);
- search joins every Chroma result back to SQLite. A vector whose passage is gone is never shown.

Writing a document happens in two steps: (1) replace its vectors in Chroma, (2) one SQLite transaction for its passages, keyword rows, tables and the document row with its new hash. If the process dies between the two, the document still has its old hash, so the next run indexes it again. `sync_vectors()` at the end of each run removes vectors that belong to no passage.

**Only what changed, and crash-safe.** One index run:

```
list    walk the folder via the boundary rules (no hidden files, no links out, exclusions)
decide  same size + time + chunk settings      -> unchanged          (no reading)
        same bytes as a file that disappeared  -> moved: path only    (no re-embedding)
        same bytes, new time                   -> note the time only
        otherwise                              -> read, split, embed, save
        size/time differ after reading         -> "changing": try again in 30 s
clean   ONLY if the walk finished: forget documents whose file is gone
tidy    version groups → number conflicts → every passage has a vector
```

Each document is saved on its own. If the laptop dies, the M4 lease runs out, the job is resumed, and "unchanged" skips everything already saved. A cancel or crash never deletes documents, because removal happens only after a complete walk. Embeddings are cached by text hash, so a document that is edited in one paragraph re-embeds one passage.

**Embedding locally, two choices.** Sending documents to an embeddings API would break "only model calls leave the machine" for the user's private files.
- **MiniLM** (Chroma's own ONNX model, 384 dimensions) is downloaded once, only by `assistant knowledge setup-model`.
- **`hash`** needs nothing: hashed words, word pairs and letter triples, 512 dimensions. It is weaker at paraphrases, but deterministic, which makes it right for tests.

Each embedder has its own Chroma collection (`chunks_minilm`, `chunks_hash`). Switching between them only needs `rebuild` (vectors from the stored passages), not re-reading files.

**Hybrid retrieval, then re-ranking.**

| Step | What | Why |
|------|------|-----|
| keyword | FTS5 bm25, title ×2, location ×1.5, text ×1, porter stemming | names, codes and exact terms |
| meaning | Chroma cosine, top 60, filtered to the allowed workspaces | paraphrases ("started working with" ≈ "joined") |
| fuse | RRF: Σ 1/(60 + rank) | the two scores are on different scales; ranks need no calibration |
| re-rank | 0.45·similarity + 0.30·word coverage + 0.25·fused rank + 0.05 exact phrase + 0.05·words in the heading | local, fast, and each part can be explained |

Every hit has a `why` list ("keyword search #2", "meaning search #1 (similarity 0.71)", "has 3/4 of your words: …", and the arithmetic). `assistant knowledge search … --explain` and `POST /knowledge/search` show it. A cross-encoder re-ranker would be more accurate but needs another model download. The eval would show whether it is worth it.

**When the documents don't answer.** The best passage must score at least `knowledge_min_relevance` (0.35), and it must either contain half of the question's words or have a meaning similarity of at least 0.6. Without that second rule, "the expiry date of my passport" matched a spreadsheet with a "Date" column. The tool then returns `NOT IN THE DOCUMENTS: <reason>`, and the prompt says to say so plainly, never to fill the gap from general knowledge as if it came from the documents. Half-answered questions get the part that is covered, with sources, plus a statement of what is missing.

**The boundary, before and after searching.** Before searching, a folder takes part only if:
- its workspace is still in `workspaces`;
- the workspace still points to the same place (the resolved root is stored when the folder is added, so re-pointing a workspace name hides the old passages);
- the assistant may use that workspace (`assistant_workspaces`; no entry means every workspace).

Filtering happens inside the SQL and the Chroma query, so passages from forbidden folders can't push allowed ones out of the top results. After searching, each hit's file is resolved through `Boundary.resolve` again:
- now hidden, excluded, deleted or outside → dropped (a deleted file also queues a re-index);
- changed since indexing → kept, marked stale, re-index queued.

So a settings change takes effect on the next question, not after the next index run.

**Versions and contradictions are shown, never resolved.**
- *Versions*: each document keeps a fingerprint (a sample of its 5-word phrases). Documents with Jaccard similarity ≥ 0.35 share a `version_group`. Passages from them are labelled "one of several versions" for the model.
- *Number differences*: in a version group, sentences whose words are ≥ 75 % the same but whose numbers differ become a conflict (`numbers_differ`). This is free and runs on every index run, over all groups, so it is crash-safe too.
- *Other contradictions* need understanding. `knowledge conflicts --scan` (a job) asks the model about pairs of similar passages from different documents and remembers each pair, so a re-scan pays only for new pairs.
- A conflict is attached to a hit only when that passage contains the disputed sentence, or when the question is about a model-found topic. The tool then says "DISAGREEMENT with …: show both". Dismissed conflicts stay dismissed.

**Citations are checked by code.** Tools label passages `S1, S2…` per answer (a passage seen twice keeps its label). After the answer, `ChatService.ground()`:
- keeps the cited labels that were really shown;
- lists the others as `invalid_citations`;
- sets `grounded` and `not_in_documents`;
- writes the "Sources:" footer itself, so the list of sources is always true even when the model's wording isn't.

**Tables get SQL, not text.** A model adding up rows it reads as text gets sums wrong. `query_table` copies one table into a private in-memory SQLite database and runs one statement:
- an authorizer allows only SELECT, reads, functions and recursive CTEs (no writes, ATTACH or PRAGMA);
- a progress handler stops it after 2 s;
- at most 200 rows come back.

Column names get SQL-safe forms ("Start Date" → `start_date`). The table's warnings (blank rows dropped, a "Date" column that holds names) go back with every result, and the prompt asks the assistant to say which column it assumed holds what.

**Checking and repairing.**
- `check()` changes nothing. It runs SQLite `quick_check`, compares passages with keyword rows, and compares passages with vectors (or reports that the vector store can't be read).
- `repair()` fixes these from SQLite: it rebuilds the keyword index, deletes orphan vectors and adds missing ones. An unreadable Chroma folder is closed, moved aside (`chroma.damaged-<time>`) and re-made.
- If SQLite itself is damaged: restore a backup, or `rebuild --from-files`.

**Measuring quality.** A question set (JSON) gives each question either the documents that answer it (`relevant`, matched on part of the path) or `answerable: false`. The eval measures:
- `hit@k`: answerable questions with a relevant document in the top k;
- `MRR`: mean of 1/rank of the first relevant passage;
- `answerable_accuracy`: whether "answerable" was judged right, including the no-answer questions;
- `score`: the mean of the three.

Each run is appended to `<data>/retrieval_evals.jsonl` with the configuration (embedder, chunk size, overlap, threshold). It is compared with the last run on the same question set (identified by its hash), giving "better", "worse" or "about the same" (±0.005). On Hannah's folder: hash embedder 1.0, MiniLM 0.97 (one relevant document came second). Raising `knowledge_min_relevance` to 0.9 drops the score to 0.10, and the eval says "worse".

## Hannah's scenario, mapped

| Her situation | What happens |
|---------------|--------------|
| drafts she keeps renaming | same bytes → path updated, nothing re-read; search shows the new name |
| two versions of the same paper | version group; "120 sites" vs "132 sites" recorded as a conflict and shown next to both passages |
| spreadsheet: blank rows, mislabelled column | blank rows dropped and counted; warning "'Date' … may be mislabelled"; tables assistant uses SQL |
| a scanned chapter | `needs_ocr`, listed in `knowledge status`; not silently empty |
| a stray file that isn't hers | `--exclude "misc/*"`; takes effect in answers at once, forgotten on the next run |
| the accountant's folder one level up | not in any workspace → unreachable; `../accountant` refused; per-assistant `assistant_workspaces` |
| half answered / answered differently / not answered | part answered with sources + "not covered"; both sides with labels; "the documents don't say" |
| edits, moves and deletes during indexing | re-stat after reading → "changing", tried again; deletions handled; stale hits flagged at answer time |
| the laptop dies mid-way | per-document saves + M4 lease recovery + "unchanged" skip; `check` / `repair` for the rest |
| "who worked with whom, on which project, and when" | research assistant: several searches, reads around passages, cites every part |
| "better or worse than last month?" | `assistant knowledge eval` → score and change vs the previous run |

## Not done (see the gap log)
OCR; images and other file types; a cross-encoder re-ranker; watching files live (a 15-minute refresh plus checks at answer time instead); a graph of who-worked-with-whom extracted ahead of time (the research assistant assembles it at question time, with citations).
