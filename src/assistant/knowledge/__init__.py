"""M6: answering from the user's own documents.

    loaders.py    files -> sections of text (+ tables)
    embedder.py   text -> vectors, on this machine (MiniLM, or the no-download hash embedder)
    store.py      SQLite (the truth) + Chroma (vectors); check / repair / rebuild
    indexer.py    the "knowledge.index" job: only what changed, crash-safe
    retrieval.py  keyword + meaning search, fusion, re-ranking, boundary + staleness checks, eval
    conflicts.py  documents that disagree
    tables.py     read-only SQL over spreadsheets
"""
