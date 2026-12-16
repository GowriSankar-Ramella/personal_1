"""The knowledge store: indexed folders, documents and passages; keyword index; vectors.

Where things are:
  SQLite (the app's database)   sources, documents, passages (text!), tables, conflicts,
                                the keyword index (FTS5), the embedding cache
  Chroma (<data_dir>/knowledge/chroma)
                                one vector per passage, nothing else that can't be rebuilt

So SQLite is the truth and Chroma is a derived copy. If Chroma is damaged or
out of step, `repair()` fixes it from SQLite; if SQLite's knowledge tables are
damaged, `rebuild` re-reads the folders.

Writing one document is crash-safe in this order:
  1. replace its vectors in Chroma (delete by document id, then add)
  2. ONE SQLite transaction: replace its passages + keyword rows + tables, update the
     document row (with the new file hash)
If the laptop dies between 1 and 2, the document still has its OLD hash in
SQLite, so the next run indexes it again; vectors without a passage are never
returned (search joins on SQLite) and repair() deletes them.
"""
import array
import hashlib
import shutil
import uuid
from datetime import datetime

from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from assistant.boundary import Boundary, OutsideBoundaryError, is_within
from assistant.domain import utc_now
from assistant.knowledge.embedder import get_embedder, model_ready
from assistant.knowledge.loaders import LoadedDoc
from assistant.models import (KbChunkRow, KbConflictRow, KbDocumentRow, KbEmbedCacheRow, KbSourceRow,
                              KbTableRow, JobRow)
from assistant.repository import DataError, NotFoundError

EMBED_BATCH = 64


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_hash(text_: str) -> str:
    return hashlib.sha256(text_.encode("utf-8")).hexdigest()


def chunk_id(document_id: str, ordinal: int, hash_: str) -> str:
    return hashlib.sha256(f"{document_id}:{ordinal}:{hash_}".encode()).hexdigest()[:32]


def embed_text(title: str, location: str, passage: str) -> str:
    """What is embedded: the passage WITH its title and place, so "Results" sections of
    different papers don't all look alike."""
    return f"{title}\n{location}\n{passage}".strip()


def fingerprint(text_: str, keep: int = 400) -> list[int]:
    """A small sample of the document's 5-word phrases, to spot versions of the same document."""
    words = [w.lower() for w in text_.split()]
    grams = {int(hashlib.blake2b(" ".join(words[i:i + 5]).encode(), digest_size=6).hexdigest(), 16)
             for i in range(max(0, len(words) - 4))}
    return sorted(grams)[:keep]                       # smallest hashes = a stable random sample


def similarity(a: list[int], b: list[int]) -> float:
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    return len(sa & sb) / len(sa | sb)


class KnowledgeBase:
    def __init__(self, engine, get_settings):
        self.engine = engine
        self.get_settings = get_settings
        self._client = None
        self._client_path = None

    @property
    def settings(self):
        return self.get_settings()

    def boundary(self) -> Boundary:
        s = self.settings
        return Boundary(s.workspaces, s.include_hidden_files)

    def embedder(self):
        return get_embedder(self.settings)

    # ---- Chroma ------------------------------------------------------------------------

    def chroma_path(self):
        return self.settings.knowledge_dir / "chroma"

    def client(self):
        import chromadb
        from chromadb.config import Settings as ChromaSettings
        path = self.chroma_path()
        if self._client is None or self._client_path != path:
            path.mkdir(parents=True, exist_ok=True)
            # anonymized_telemetry=False: Chroma must not report anything over the internet.
            self._client = chromadb.PersistentClient(
                path=str(path), settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True))
            self._client_path = path
        return self._client

    def collection(self, embedder=None):
        embedder = embedder or self.embedder()
        return self.client().get_or_create_collection(
            f"chunks_{embedder.name}", metadata={"hnsw:space": "cosine"}, embedding_function=None)

    def close(self) -> None:
        if self._client is not None:
            try:
                from chromadb.api.shared_system_client import SharedSystemClient
                SharedSystemClient.clear_system_cache()      # releases its files (Windows can delete them)
            except Exception:
                pass
            self._client = None
            import gc
            gc.collect()           # Chroma lets go of its files only once its objects are gone (Windows)

    def _delete_vectors(self, document_ids: list[str]) -> None:
        if not document_ids:
            return
        for col in self.client().list_collections():
            collection = self.client().get_collection(getattr(col, "name", col))
            collection.delete(where={"document_id": {"$in": document_ids}})

    # ---- embeddings, with a cache ------------------------------------------------------------

    def embed(self, texts: list[str], embedder=None) -> list[list[float]]:
        """Vectors for texts. Ones seen before (same text, same embedder) come from the cache."""
        embedder = embedder or self.embedder()
        hashes = [text_hash(t) for t in texts]
        found: dict[str, list[float]] = {}
        with Session(self.engine) as session:
            for start in range(0, len(hashes), 500):
                rows = session.execute(select(KbEmbedCacheRow.text_hash, KbEmbedCacheRow.vector).where(
                    KbEmbedCacheRow.embedder == embedder.name,
                    KbEmbedCacheRow.text_hash.in_(hashes[start:start + 500])))
                found.update({h: array.array("f", v).tolist() for h, v in rows})
        missing = [(h, t) for h, t in dict(zip(hashes, texts)).items() if h not in found]
        for start in range(0, len(missing), EMBED_BATCH):
            batch = missing[start:start + EMBED_BATCH]
            vectors = embedder.embed([t for _, t in batch])
            with Session(self.engine) as session, session.begin():
                for (h, _), vector in zip(batch, vectors):
                    found[h] = vector
                    session.merge(KbEmbedCacheRow(text_hash=h, embedder=embedder.name,
                                                  vector=array.array("f", vector).tobytes()))
        return [found[h] for h in hashes]

    # ---- sources (indexed folders) ------------------------------------------------------------

    def add_source(self, workspace: str, path: str = "", exclude: list[str] | None = None) -> dict:
        boundary = self.boundary()
        folder = boundary.resolve(workspace, path)            # refuses anything outside the boundary
        if not folder.is_dir():
            raise DataError(f"'{path}' is not a folder in workspace '{workspace}'")
        relative = boundary.relative(workspace, folder) if folder != boundary.root(workspace) else ""
        root = str(boundary.root(workspace))
        with Session(self.engine) as session, session.begin():
            for other in session.scalars(select(KbSourceRow).where(KbSourceRow.workspace == workspace)):
                a, b = folder, boundary.root(workspace) / other.path if other.path else boundary.root(workspace)
                if is_within(a, b) or is_within(b, a):
                    raise DataError(f"this folder overlaps an indexed folder already ('{other.path or '/'}' "
                                    f"in '{workspace}', id {other.id}); change that one instead")
            row = KbSourceRow(id=uuid.uuid4().hex, workspace=workspace, path=relative, root=root,
                              exclude=list(exclude or []), created_at=utc_now())
            session.add(row)
            session.flush()
            return self._source_dict(row)

    @staticmethod
    def _source_dict(row: KbSourceRow) -> dict:
        return {"id": row.id, "workspace": row.workspace, "path": row.path, "exclude": row.exclude,
                "created_at": row.created_at, "last_indexed_at": row.last_indexed_at,
                "last_result": row.last_result}

    def sources(self) -> list[dict]:
        with Session(self.engine) as session:
            return [self._source_dict(r) for r in session.scalars(select(KbSourceRow).order_by(KbSourceRow.created_at))]

    def source(self, source_id: str) -> KbSourceRow:
        with Session(self.engine, expire_on_commit=False) as session:
            row = session.get(KbSourceRow, source_id)
            if row is None:
                raise NotFoundError(f"no indexed folder {source_id}")
            session.expunge(row)
            return row

    def set_exclude(self, source_id: str, exclude: list[str]) -> dict:
        with Session(self.engine) as session, session.begin():
            row = session.get(KbSourceRow, source_id)
            if row is None:
                raise NotFoundError(f"no indexed folder {source_id}")
            row.exclude = list(exclude)
            return self._source_dict(row)

    def remove_source(self, source_id: str) -> None:
        with Session(self.engine) as session:
            ids = list(session.scalars(select(KbDocumentRow.id).where(KbDocumentRow.source_id == source_id)))
        self._delete_vectors(ids)
        with Session(self.engine) as session, session.begin():
            self._delete_rows(session, ids)
            session.execute(delete(KbSourceRow).where(KbSourceRow.id == source_id))

    def source_visible(self, source: KbSourceRow) -> bool:
        """Is this folder still inside the boundary, AND the same folder it was when added?
        (If the user points the workspace name at another folder, old passages must not show.)"""
        try:
            return str(self.boundary().root(source.workspace)) == source.root
        except OutsideBoundaryError:
            return False

    # ---- documents --------------------------------------------------------------------------

    def documents(self, source_id: str | None = None, status: str | None = None) -> list[KbDocumentRow]:
        with Session(self.engine) as session:
            query = select(KbDocumentRow).order_by(KbDocumentRow.workspace, KbDocumentRow.path)
            if source_id:
                query = query.where(KbDocumentRow.source_id == source_id)
            if status:
                query = query.where(KbDocumentRow.status == status)
            rows = list(session.scalars(query))
            for row in rows:
                session.expunge(row)
            return rows

    def document(self, document_id: str) -> KbDocumentRow:
        with Session(self.engine) as session:
            row = session.get(KbDocumentRow, document_id)
            if row is None:
                raise NotFoundError(f"no document {document_id}")
            session.expunge(row)
            return row

    @staticmethod
    def _delete_rows(session, document_ids: list[str]) -> None:
        if not document_ids:
            return
        session.execute(text("DELETE FROM kb_chunks_fts WHERE chunk_id IN (SELECT id FROM kb_chunks WHERE "
                             "document_id IN (SELECT value FROM json_each(:ids)))"),
                        {"ids": _json(document_ids)})
        session.execute(delete(KbChunkRow).where(KbChunkRow.document_id.in_(document_ids)))
        session.execute(delete(KbTableRow).where(KbTableRow.document_id.in_(document_ids)))
        session.execute(delete(KbDocumentRow).where(KbDocumentRow.id.in_(document_ids)))

    def remove_documents(self, document_ids: list[str]) -> None:
        self._delete_vectors(document_ids)
        with Session(self.engine) as session, session.begin():
            self._delete_rows(session, document_ids)

    def move_document(self, document_id: str, new_path: str, size: int, mtime_ns: int) -> None:
        """Renamed or moved, same content: only the path changes; nothing is re-read or re-embedded."""
        with Session(self.engine) as session, session.begin():
            row = session.get(KbDocumentRow, document_id)
            row.path, row.size, row.mtime_ns = new_path, size, mtime_ns
            session.execute(text("UPDATE kb_chunks_fts SET title = :t WHERE chunk_id IN "
                                 "(SELECT id FROM kb_chunks WHERE document_id = :d)"),
                            {"t": f"{row.title} {new_path}", "d": document_id})

    def touch_document(self, document_id: str, size: int, mtime_ns: int) -> None:
        """Saved again without changes (same hash): remember the new time, nothing else."""
        with Session(self.engine) as session, session.begin():
            row = session.get(KbDocumentRow, document_id)
            row.size, row.mtime_ns = size, mtime_ns

    def save_document(self, source: KbSourceRow, path: str, size: int, mtime_ns: int, sha: str | None,
                      loaded: LoadedDoc, chunking: str, document_id: str | None = None) -> KbDocumentRow:
        from langchain_text_splitters import RecursiveCharacterTextSplitter
        s = self.settings
        document_id = document_id or uuid.uuid4().hex
        splitter = RecursiveCharacterTextSplitter(chunk_size=s.knowledge_chunk_size,
                                                  chunk_overlap=s.knowledge_chunk_overlap)
        passages: list[tuple[str, str]] = []
        if loaded.status == "ok":
            for section in loaded.sections:
                for piece in splitter.split_text(section.text):
                    if piece.strip():
                        passages.append((section.location, piece.strip()))
        chunks = [KbChunkRow(id=chunk_id(document_id, n, text_hash(p)), document_id=document_id, ordinal=n,
                             location=loc, text=p, text_hash=text_hash(p)) for n, (loc, p) in enumerate(passages)]
        embedder = self.embedder()
        vectors = self.embed([embed_text(loaded.title, c.location, c.text) for c in chunks], embedder)
        self._delete_vectors([document_id])                                     # step 1: Chroma
        if chunks:
            self.collection(embedder).upsert(
                ids=[c.id for c in chunks], embeddings=vectors,
                metadatas=[{"document_id": document_id, "workspace": source.workspace} for _ in chunks])
        now = utc_now()
        with Session(self.engine) as session, session.begin():                  # step 2: one transaction
            existing = session.get(KbDocumentRow, document_id)
            session.execute(text("DELETE FROM kb_chunks_fts WHERE chunk_id IN "
                                 "(SELECT id FROM kb_chunks WHERE document_id = :d)"), {"d": document_id})
            session.execute(delete(KbChunkRow).where(KbChunkRow.document_id == document_id))
            session.execute(delete(KbTableRow).where(KbTableRow.document_id == document_id))
            status = {"ok": "indexed"}.get(loaded.status, loaded.status)
            values = dict(source_id=source.id, workspace=source.workspace, path=path, kind=loaded.kind,
                          title=loaded.title[:500], size=size, mtime_ns=mtime_ns, sha256=sha, status=status,
                          detail=loaded.detail, chunks=len(chunks), chunking=chunking,
                          fingerprint=fingerprint(" ".join(c.text for c in chunks)),
                          indexed_at=now)
            if existing is None:
                existing = KbDocumentRow(id=document_id, created_at=now, **values)
                session.add(existing)
            else:
                for k, v in values.items():
                    setattr(existing, k, v)
            session.flush()
            session.add_all(chunks)
            session.flush()
            for c in chunks:
                session.execute(text("INSERT INTO kb_chunks_fts (chunk_id, title, location, text) "
                                     "VALUES (:i, :t, :l, :x)"),
                                {"i": c.id, "t": f"{loaded.title} {path}", "l": c.location, "x": c.text})
            for n, table in enumerate(loaded.tables):
                session.add(KbTableRow(id=f"{document_id}-{n}", document_id=document_id, name=table.name,
                                       columns=table.columns, rows=table.rows, blank_rows=table.blank_rows,
                                       notes=table.notes))
            session.flush()
            session.expunge(existing)
            return existing

    # ---- versions of the same document ----------------------------------------------------

    def group_versions(self, threshold: float = 0.35) -> int:
        """Mark documents that are mostly the same text (drafts, "v2", "final") as one version group.
        Returns how many documents are in a group."""
        docs = [d for d in self.documents(status="indexed") if d.fingerprint]
        group = {d.id: d.id for d in docs}

        def find(x):
            while group[x] != x:
                group[x] = group[group[x]]
                x = group[x]
            return x
        for i, a in enumerate(docs):
            for b in docs[i + 1:]:
                if similarity(a.fingerprint, b.fingerprint) >= threshold:
                    group[find(a.id)] = find(b.id)
        members: dict[str, list[str]] = {}
        for d in docs:
            members.setdefault(find(d.id), []).append(d.id)
        grouped = 0
        with Session(self.engine) as session, session.begin():
            for d in docs:
                ids = members[find(d.id)]
                label = min(ids) if len(ids) > 1 else None
                grouped += label is not None
                row = session.get(KbDocumentRow, d.id)
                if row.version_group != label:
                    row.version_group = label
        return grouped

    # ---- conflicts ---------------------------------------------------------------------------

    def add_conflict(self, kind: str, doc_a: str, doc_b: str, topic: str, claim_a: str, claim_b: str,
                     detail: str = "", status: str = "open") -> int | None:
        a, b = sorted([doc_a, doc_b])
        if a != doc_a:
            claim_a, claim_b = claim_b, claim_a
        with Session(self.engine) as session, session.begin():
            same = session.scalars(select(KbConflictRow).where(
                KbConflictRow.doc_a == a, KbConflictRow.doc_b == b,
                func.lower(KbConflictRow.topic) == topic.lower())).first()
            if same is not None:
                return None
            row = KbConflictRow(kind=kind, doc_a=a, doc_b=b, topic=topic[:500], claim_a=claim_a[:2000],
                                claim_b=claim_b[:2000], detected_at=utc_now(), detail=detail[:2000],
                                status=status)
            session.add(row)
            session.flush()
            return row.id

    def conflicts(self, status: str | None = "open") -> list[dict]:
        with Session(self.engine) as session:
            query = select(KbConflictRow).order_by(KbConflictRow.id.desc())
            if status:
                query = query.where(KbConflictRow.status == status)
            out = []
            for c in session.scalars(query):
                a, b = session.get(KbDocumentRow, c.doc_a), session.get(KbDocumentRow, c.doc_b)
                if a is None or b is None:
                    continue                          # one of the documents is gone
                out.append({"id": c.id, "kind": c.kind, "topic": c.topic, "status": c.status,
                            "a": {"document_id": a.id, "path": a.path, "claim": c.claim_a},
                            "b": {"document_id": b.id, "path": b.path, "claim": c.claim_b},
                            "detected_at": c.detected_at, "detail": c.detail})
            return out

    def set_conflict_status(self, conflict_id: int, status: str) -> None:
        with Session(self.engine) as session, session.begin():
            row = session.get(KbConflictRow, conflict_id)
            if row is None:
                raise NotFoundError(f"no conflict {conflict_id}")
            row.status = status

    # ---- the state of the index, checking and repairing ------------------------------------

    def status(self) -> dict:
        s = self.settings
        with Session(self.engine) as session:
            by_status = dict(session.execute(select(KbDocumentRow.status, func.count())
                                             .group_by(KbDocumentRow.status)).all())
            by_kind = dict(session.execute(select(KbDocumentRow.kind, func.count())
                                           .group_by(KbDocumentRow.kind)).all())
            chunks = session.scalar(select(func.count()).select_from(KbChunkRow)) or 0
            jobs = session.execute(select(JobRow.id, JobRow.kind, JobRow.status, JobRow.reason).where(
                JobRow.kind.like("knowledge.%"), JobRow.status.in_(("queued", "running")))).all()
            problems = list(session.execute(select(KbDocumentRow.path, KbDocumentRow.status, KbDocumentRow.detail)
                                            .where(KbDocumentRow.status != "indexed")))
            groups = session.scalar(select(func.count(func.distinct(KbDocumentRow.version_group)))) or 0
        try:
            embedder = self.embedder().name
            vectors = self.collection().count()
        except Exception as err:                      # e.g. damaged vector store: say so, don't crash
            embedder, vectors = f"unavailable ({err})", None
        return {
            "embedder": embedder, "embedder_setting": s.knowledge_embedder, "model_ready": model_ready(s),
            "documents": by_status, "kinds": by_kind, "passages": chunks, "vectors": vectors,
            "in_step": vectors == chunks, "version_groups": groups,
            "open_conflicts": len(self.conflicts("open")),
            "sources": [d | {"visible": self.source_visible(self.source(d["id"]))} for d in self.sources()],
            "not_indexed": [{"path": p, "status": st, "detail": d} for p, st, d in problems],
            "jobs": [{"id": i, "kind": k, "status": st, "reason": r} for i, k, st, r in jobs],
        }

    def check(self) -> dict:
        """Look for damage. Changes nothing. Returns {"healthy": bool, "problems": [...]}."""
        problems = []
        with Session(self.engine) as session:
            result = session.execute(text("PRAGMA quick_check")).scalar()
            if result != "ok":
                problems.append({"kind": "database", "detail": str(result)})
            chunk_ids = set(session.scalars(select(KbChunkRow.id)))
            fts_ids = set(session.execute(text("SELECT chunk_id FROM kb_chunks_fts")).scalars())
        if chunk_ids != fts_ids:
            problems.append({"kind": "keyword_index", "detail": f"{len(chunk_ids - fts_ids)} passages missing, "
                                                                f"{len(fts_ids - chunk_ids)} extra"})
        try:
            vector_ids = self._vector_ids()
        except Exception as err:
            problems.append({"kind": "vector_store", "detail": f"cannot be read: {type(err).__name__}: {err}"[:300]})
        else:
            if vector_ids != chunk_ids:
                problems.append({"kind": "vectors", "detail": f"{len(chunk_ids - vector_ids)} passages have no "
                                                              f"vector, {len(vector_ids - chunk_ids)} vectors "
                                                              "have no passage"})
        return {"healthy": not problems, "problems": problems}

    def _vector_ids(self) -> set[str]:
        collection, ids, offset = self.collection(), set(), 0
        while True:
            batch = collection.get(include=[], limit=5000, offset=offset)["ids"]
            ids.update(batch)
            if len(batch) < 5000:
                return ids
            offset += 5000

    def repair(self) -> dict:
        """Fix what check() finds, from SQLite (the truth). Returns what was done."""
        done = []
        with Session(self.engine) as session:
            if session.execute(text("PRAGMA quick_check")).scalar() != "ok":
                return {"done": done, "needs_rebuild": True,
                        "detail": "the database itself is damaged: restore a backup, or run "
                                  "`assistant knowledge rebuild --from-files`"}
        with Session(self.engine) as session, session.begin():
            chunk_ids = set(session.scalars(select(KbChunkRow.id)))
            fts_ids = set(session.execute(text("SELECT chunk_id FROM kb_chunks_fts")).scalars())
            if chunk_ids != fts_ids:
                session.execute(text("DELETE FROM kb_chunks_fts"))
                session.execute(text(
                    "INSERT INTO kb_chunks_fts (chunk_id, title, location, text) SELECT c.id, d.title || ' ' || "
                    "d.path, c.location, c.text FROM kb_chunks c JOIN kb_documents d ON d.id = c.document_id"))
                done.append(f"rebuilt the keyword index ({len(chunk_ids)} passages)")
        try:
            vector_ids = self._vector_ids()
        except Exception:
            self.close()
            damaged = self.chroma_path().with_name(f"chroma.damaged-{datetime.now():%Y%m%d%H%M%S}")
            shutil.move(str(self.chroma_path()), str(damaged))
            done.append(f"the vector store could not be read; moved it aside to {damaged.name}")
            vector_ids = set()
        extra = list(vector_ids - chunk_ids)
        if extra:
            self.collection().delete(ids=extra)
            done.append(f"deleted {len(extra)} vectors that belonged to no passage")
        missing = chunk_ids - vector_ids
        if missing:
            added = self.add_vectors(missing)
            done.append(f"added {added} missing vectors")
        return {"done": done, "needs_rebuild": False}

    def add_vectors(self, chunk_ids: set[str] | None = None) -> int:
        """Embed passages (all, or these) into the active embedder's collection."""
        embedder = self.embedder()
        collection = self.collection(embedder)
        with Session(self.engine) as session:
            query = select(KbChunkRow, KbDocumentRow).join(KbDocumentRow, KbDocumentRow.id == KbChunkRow.document_id)
            rows = [(c.id, c.location, c.text, d.id, d.workspace, d.title) for c, d in session.execute(query)
                    if chunk_ids is None or c.id in chunk_ids]
        for start in range(0, len(rows), 500):
            batch = rows[start:start + 500]
            vectors = self.embed([embed_text(t, loc, x) for _, loc, x, _, _, t in batch], embedder)
            collection.upsert(ids=[r[0] for r in batch], embeddings=vectors,
                              metadatas=[{"document_id": r[3], "workspace": r[4]} for r in batch])
        return len(rows)

    def sync_vectors(self) -> int:
        """After indexing: every passage has a vector, no vector lacks a passage (also cleans up
        after a crash between the Chroma write and the SQLite write). Returns vectors added."""
        with Session(self.engine) as session:
            chunk_ids = set(session.scalars(select(KbChunkRow.id)))
        vector_ids = self._vector_ids()
        extra = list(vector_ids - chunk_ids)
        if extra:
            self.collection().delete(ids=extra)
        missing = chunk_ids - vector_ids
        return self.add_vectors(missing) if missing else 0

    def finish_source(self, source_id: str, result: dict) -> None:
        with Session(self.engine) as session, session.begin():
            row = session.get(KbSourceRow, source_id)
            if row is not None:
                row.last_indexed_at, row.last_result = utc_now(), result

    def reset_vectors(self) -> int:
        """Throw away all vectors and make them again from the stored passages."""
        try:
            self.client().reset()
        except Exception:
            self.close()
            shutil.rmtree(self.chroma_path(), ignore_errors=True)
        self.close()
        return self.add_vectors()

    def forget_everything(self) -> None:
        """For rebuild --from-files: drop every document (folders stay), then index again."""
        with Session(self.engine) as session, session.begin():
            ids = list(session.scalars(select(KbDocumentRow.id)))
            self._delete_rows(session, ids)
        self.reset_vectors()


def _json(values) -> str:
    import json
    return json.dumps(list(values))
