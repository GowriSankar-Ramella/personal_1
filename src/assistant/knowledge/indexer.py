"""Indexing a folder, as a background job ("knowledge.index", payload {"source_id": ...}).

One run:
  1. LIST   walk the folder (inside the boundary; hidden files, links pointing outside
            and excluded patterns are left out) and note each file's size + modified time.
  2. DECIDE per file:
            same size, same time, same chunk settings      -> unchanged, nothing to do
            new path, but the same bytes as a file that's gone -> renamed/moved: change the path only
            same bytes, new time (saved again)             -> remember the new time only
            otherwise                                       -> read, split, embed, save
  3. CLEAN  documents whose file is gone are removed, but ONLY if the walk got to the end
            (a cancelled or crashed run must not delete what it simply hadn't looked at yet).
  4. TIDY   group versions of the same document, compare their numbers (conflicts.py),
            make sure every passage has a vector.

Crash part-way through? Each document is saved on its own (store.save_document), so
the next run (M4 resumes the job after its lease runs out) skips everything already
done: step 2 says "unchanged". Files edited while being read are noticed (size/time
before != after) and tried again a little later instead of being saved half-old.
"""
import fnmatch
import os
from datetime import timedelta
from pathlib import Path

from assistant.boundary import OutsideBoundaryError, is_within
from assistant.domain import utc_now
from assistant.jobs import JobKind, PermanentJobError, register
from assistant.knowledge.loaders import LoadedDoc, kind_of, load
from assistant.knowledge.store import sha256_of
from assistant.repository import NotFoundError
from assistant.store import open_store

ALWAYS_SKIP = ["~$*", ".~lock*", "*.tmp", "*.crdownload", "*.part", "Thumbs.db", "desktop.ini"]
RETRY_CHANGING_SECONDS = 30


def chunking_signature(settings) -> str:
    """When these change, every document must be split again."""
    return f"v1/{settings.knowledge_chunk_size}/{settings.knowledge_chunk_overlap}"


def excluded(relative: str, patterns: list[str]) -> bool:
    name = relative.rsplit("/", 1)[-1]
    for pattern in [*ALWAYS_SKIP, *patterns]:
        pattern = pattern.replace("\\", "/").strip("/")
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(relative, pattern) \
                or fnmatch.fnmatch(relative, pattern + "/*"):
            return True
    return False


def walk(boundary, workspace: str, folder: Path, patterns: list[str], include_hidden: bool):
    """Yield (path relative to the workspace, real path, size, mtime_ns) for each file to index."""
    root = boundary.root(workspace)
    for current, dirs, files in os.walk(folder):
        here = Path(current)
        keep = []
        for d in sorted(dirs):
            rel = (here / d).relative_to(root).as_posix()
            if (d.startswith(".") and not include_hidden) or excluded(rel, patterns):
                continue
            if not is_within((here / d).resolve(), root):
                continue                             # a link pointing outside the workspace
            keep.append(d)
        dirs[:] = keep
        for name in sorted(files):
            path = here / name
            rel = path.relative_to(root).as_posix()
            if (name.startswith(".") and not include_hidden) or excluded(rel, patterns):
                continue
            try:
                real = path.resolve()
                if not is_within(real, root):
                    continue
                st = real.stat()
            except OSError:                          # vanished while listing
                continue
            yield rel, real, st.st_size, st.st_mtime_ns


def run_index(job) -> dict:
    app, settings = job.app, job.app.settings
    kb = app.knowledge
    try:
        source = kb.source(job.payload["source_id"])
    except (KeyError, NotFoundError):
        raise PermanentJobError("that indexed folder no longer exists") from None
    if not kb.source_visible(source):
        raise PermanentJobError("the folder is no longer inside the workspace boundary "
                                "(workspace removed or pointed somewhere else)")
    boundary = kb.boundary()
    try:
        folder = boundary.resolve(source.workspace, source.path)
    except OutsideBoundaryError:
        raise PermanentJobError("path not available") from None
    if not folder.is_dir():
        raise PermanentJobError("the folder does not exist any more")

    chunking = chunking_signature(settings)
    files = list(walk(boundary, source.workspace, folder, source.exclude or [], settings.include_hidden_files))
    on_disk = {rel for rel, *_ in files}
    known = {d.path: d for d in kb.documents(source.id)}
    vanished_by_sha = {d.sha256: d for path, d in known.items() if path not in on_disk and d.sha256}
    counts = {"files": len(files), "unchanged": 0, "indexed": 0, "moved": 0, "touched": 0, "removed": 0,
              "changing": 0, "needs_ocr": 0, "failed": 0, "skipped": 0}
    moved_from: set[str] = set()

    for n, (rel, real, size, mtime_ns) in enumerate(files, start=1):
        job.progress(n - 1, len(files), rel)                     # also where a cancel is noticed
        doc = known.get(rel)
        if doc and doc.size == size and doc.mtime_ns == mtime_ns and doc.chunking == chunking \
                and doc.status != "changing":
            counts["unchanged"] += 1
            continue
        if size > settings.knowledge_max_file_bytes:
            loaded = LoadedDoc(kind_of(real), real.stem, status="skipped",
                               detail=f"larger than knowledge_max_file_bytes ({size} bytes)")
            kb.save_document(source, rel, size, mtime_ns, None, loaded, chunking, doc.id if doc else None)
            counts["skipped"] += 1
            continue
        try:
            data = real.read_bytes()
        except FileNotFoundError:
            continue                                  # deleted just now: step 3 cleans it up
        except OSError as err:                        # locked by another program, permissions...
            loaded = LoadedDoc(kind_of(real), real.stem, status="failed", detail=f"could not read: {err}")
            kb.save_document(source, rel, size, mtime_ns, None, loaded, chunking, doc.id if doc else None)
            counts["failed"] += 1
            continue
        sha = sha256_of(data)
        if doc and doc.sha256 == sha and doc.chunking == chunking and doc.status == "indexed":
            kb.touch_document(doc.id, size, mtime_ns)
            counts["touched"] += 1
            continue
        old = vanished_by_sha.pop(sha, None) if doc is None else None
        if old is not None and old.chunking == chunking and old.path not in moved_from:
            kb.move_document(old.id, rel, size, mtime_ns)
            moved_from.add(old.path)
            counts["moved"] += 1
            continue
        loaded = load(real, data)
        try:
            after = real.stat()
            still_same = (after.st_size, after.st_mtime_ns) == (size, mtime_ns)
        except FileNotFoundError:
            continue
        if not still_same:
            # Edited while we were reading it: don't save a half-old copy; look again shortly.
            loaded = LoadedDoc(loaded.kind, loaded.title, status="changing",
                               detail="the file changed while it was being read; it will be read again")
            kb.save_document(source, rel, size, mtime_ns, None, loaded, chunking, doc.id if doc else None)
            counts["changing"] += 1
            continue
        saved = kb.save_document(source, rel, size, mtime_ns, sha, loaded, chunking, doc.id if doc else None)
        key = {"indexed": "indexed", "needs_ocr": "needs_ocr", "failed": "failed"}.get(saved.status, "skipped")
        counts[key] += 1

    job.progress(len(files), len(files), "tidying up")
    # The walk got to the end, so anything we know about that is not on disk any more is gone.
    gone = [d.id for path, d in known.items() if path not in on_disk and path not in moved_from]
    kb.remove_documents(gone)
    counts["removed"] = len(gone)

    from assistant.knowledge.conflicts import compare_versions
    counts["in_version_groups"] = kb.group_versions()
    counts["new_conflicts"] = compare_versions(kb)
    counts["vectors_added"] = kb.sync_vectors()

    if counts["changing"]:
        with open_store(app.engine) as store:
            app.queue.enqueue(store.session, "knowledge.index", {"source_id": source.id},
                              run_at=utc_now() + timedelta(seconds=RETRY_CHANGING_SECONDS),
                              dedupe_key=f"knowledge.index:{source.id}:again",
                              reason="some files were changing while being read")
    kb.finish_source(source.id, counts)
    app.feed.publish("knowledge", {"source_id": source.id, **counts})
    return counts


def run_refresh(job) -> dict:
    """The regular check (system schedule): one index job per folder, merged with any already waiting."""
    kb = job.app.knowledge
    queued = 0
    with open_store(job.app.engine) as store:
        for source in kb.sources():
            job.app.queue.enqueue(store.session, "knowledge.index", {"source_id": source["id"]},
                                  dedupe_key=f"knowledge.index:{source['id']}", reason="regular refresh")
            queued += 1
    return {"queued": queued}


def run_rebuild(job) -> dict:
    """Recover a damaged index. from_files: forget everything and read the folders again;
    otherwise: re-make the vectors from the stored passages (cheap, no files read)."""
    kb = job.app.knowledge
    if job.payload.get("from_files"):
        kb.forget_everything()
        with open_store(job.app.engine) as store:
            for source in kb.sources():
                job.app.queue.enqueue(store.session, "knowledge.index", {"source_id": source["id"]},
                                      dedupe_key=f"knowledge.index:{source['id']}", reason="rebuild")
        return {"reindexing": len(kb.sources())}
    return {"vectors": kb.reset_vectors()}


def run_conflict_scan(job) -> dict:
    from assistant.knowledge.conflicts import scan_with_model
    return scan_with_model(job.app, limit=job.payload.get("limit", 10))


for kind in (
    JobKind("knowledge.index", run_index, priority=4, max_running=1),
    JobKind("knowledge.refresh", run_refresh, priority=2, max_running=1, missed="merge",
            missed_why="one look at the folders covers all the missed ones"),
    JobKind("knowledge.rebuild", run_rebuild, priority=4, max_running=1),
    JobKind("knowledge.conflicts", run_conflict_scan, priority=2, max_running=1),
):
    register(kind)
