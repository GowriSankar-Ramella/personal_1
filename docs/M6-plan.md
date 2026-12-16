# M6 Plan: Answers from the user's own documents

## Goal
The assistants answer from the user's own documents:
- they show which passage each fact came from;
- they stay inside the folders the user allowed;
- they say so when the documents don't answer;
- they show disagreements instead of quietly choosing one side.

The index follows the files on disk (edits, renames and deletions), survives a crash part-way through, and can be checked and repaired. A score tells whether a change made retrieval better or worse.

## Decisions
- **Where things are kept.**
  - **SQLite** (the existing database) holds everything that matters: indexed folders, documents, passage text, the keyword index (FTS5), tables, conflicts and an embedding cache.
  - **Chroma** (course instruction) holds one vector per passage, and nothing else. It can always be rebuilt from SQLite.
- **Embeddings are made on this computer.**
  - `minilm`: Chroma's ONNX all-MiniLM-L6-v2 model. It is downloaded once, only when the user runs `assistant knowledge setup-model`.
  - `hash`: needs no download. Tests and the demo use it.
  - `knowledge_embedder=auto` uses MiniLM when it is present, and `hash` otherwise.
  - Chroma's telemetry is switched off. Documents never leave the machine.
- **Reading files:** txt, md, pdf (text layer), docx, csv and xlsx.
  - A scanned PDF is marked `needs_ocr`, not silently indexed as empty. There is no OCR (gap log).
  - Spreadsheets drop blank rows and warn about columns that look mislabelled.
- **Indexing is an M4 job** (`knowledge.index`), so it gets resume, cancel and progress for free.
  - Only what changed is processed (size + modified time, then a content hash).
  - A rename is recognised by its unchanged content, so only the path is updated.
  - A file that changes while it is being read is retried later.
  - Documents are removed only after a complete walk of the folder.
  - A system schedule refreshes every folder every 15 minutes.
- **Retrieval** runs a keyword search (FTS5 bm25) and a meaning search (Chroma, cosine). The two lists are fused with Reciprocal Rank Fusion, then re-ranked by a small, explained formula. Every hit carries a `why` list.
- **The boundary is checked twice.**
  - Before searching: the workspace must still be configured, still point at the same folder, and be allowed for this assistant (`assistant_workspaces`).
  - After searching: the file must still be reachable and not excluded. A changed file is flagged as stale and a re-index is queued.
- **"Not in the documents"** is decided by a threshold plus a word-coverage or similarity gate. The tool tells the model plainly.
- **Conflicts:**
  - Versions of the same paper are found by fingerprints, and sentences whose numbers differ are recorded. This costs nothing and runs on every index.
  - An optional scan asks the model about similar passages from different documents, each pair once.
  - Conflicts are shown next to the passages and listed in the API and CLI.
- **Assistants:**
  - `docs`: questions over documents.
  - `research`: list, search inside one document, read around a passage.
  - `tables`: describe, then read-only SQL.

  Passages are labelled `[S1]`… The code checks the citations and writes the "Sources:" footer.
- **Quality score:** `assistant knowledge eval` runs a question set and records hit@k, MRR, answerable-accuracy and an overall score. Each run is appended to `retrieval_evals.jsonl` and compared with the last run on the same questions ("better", "worse" or "about the same").

## Risks
- **The quality of the local embedder.** The hash embedder only matches words; MiniLM is small. The hybrid search and the eval keep this visible, and the embedder can be swapped without re-reading files (`rebuild`).
- **Thresholds suit one embedder but not another.** They are settings, and the eval shows the effect of changing them.
- **On Windows, Chroma locks its files.** It is closed (and garbage-collected) before repair moves a damaged store aside.
- **Contradictions are detected only partly.** Number differences between versions are found for free. Other contradictions need the model scan, which costs money and only runs when asked.

## Assumptions and unknowns
- The real seed-data's documents are not on this machine. The tests use a made-up folder with the same problems as Hannah's (`tests/knowledge_fixtures.py`).
- The question set for the real documents must be written by the user. An example is in `docs/retrieval-questions.example.json`.
- Scanned documents stay unanswerable until OCR is added (a later milestone or a plugin).

## Done when
- [x] A folder is indexed as a job (resume and cancel) into a local store; six file types.
- [x] Hybrid keyword + meaning retrieval with re-ranking, and the ranking is explained.
- [x] The M3 boundary is respected: no passage from outside an assistant's allowed workspaces, also after settings change.
- [x] Only what changed is processed; survives a crash; check, repair and rebuild for a damaged index.
- [x] A retrieval-quality score, recorded and compared with the previous run.
- [x] Contradictions are surfaced, not resolved.
- [x] Answers show their sources; made-up citations are caught.
- [x] docs, research and tables assistants; "the documents don't say" when they don't.
- [x] Stretch: index status (`knowledge status`, `GET /knowledge/status`); why a passage ranked where it did (`--explain`, `why`).
