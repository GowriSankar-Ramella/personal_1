"""M2 demonstration: Marcus's year with the assistant, in a throw-away folder.

    python scripts/demo_m2.py
"""
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
data_dir = Path(tempfile.mkdtemp(prefix="da-demo-m2-"))
os.environ["DA_DATA_DIR"] = str(data_dir)

from assistant import retention                                     # noqa: E402
from assistant.config import ensure_data_dirs, load_settings         # noqa: E402
from assistant.db import current_revision, init_db                   # noqa: E402
from assistant.domain import Note, utc_now                            # noqa: E402
from assistant.observability import obs                               # noqa: E402
from assistant.repository import ConflictError                        # noqa: E402
from assistant.seed_import import SeedImporter                        # noqa: E402
from assistant.store import open_store                                # noqa: E402

settings = load_settings(env_file=None)
ensure_data_dirs(settings)
obs.configure(settings.runs_dir)
seed = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "mini-seed"

with obs.run("demo.m2"):
    engine = init_db(settings)
    print(f"1) Database created at structure {current_revision(engine)}")

    with open_store(engine) as store:
        result = SeedImporter(store, seed, settings.timezone).run()
    print(f"2) Seed import: {result.counts}\n   skipped: {result.skipped}")

    with open_store(engine) as store:
        print("3) Search 'cafe' (accent-insensitive):", [(h.kind, h.snippet) for h in store.search("cafe")])

    with open_store(engine) as store:
        note = store.notes.add(Note(title="Useful idea", body="Original: cache the regional extract"))
        note = store.notes.update(note.id, {"body": "Rewritten, idea lost"}, expected_version=note.version)
        print("4) History:", [(h.version, h.action) for h in store.notes.history(note.id)])
        back = store.notes.restore_version(note.id, 1, expected_version=note.version)
        print("   Restored v1 as new version", back.version, "->", back.body)

    with open_store(engine) as store:
        store.notes.update(note.id, {"title": "Useful idea (job)"}, expected_version=back.version)
    with open_store(engine) as store:   # interactive request still holding the old version
        merged = store.notes.update(note.id, {"tags": ["alpha"]}, expected_version=back.version)
        print("5) Different fields -> merged:", merged.title, merged.tags, "version", merged.version)
    try:
        with open_store(engine) as store:
            store.notes.update(note.id, {"title": "my title"}, expected_version=back.version)
    except ConflictError as err:
        print("   Same field -> refused:", err)

    with open_store(engine) as store:
        project = store.projects.list(name="Beacon")[0]
        store.projects.delete(project.id)
        print("6) Deleted project Beacon. Its tasks now:", store.tasks.list(project_id=project.id),
              "| its notes still visible:", [n.title for n in store.notes.list(project_id=project.id)])
        store.projects.undelete(project.id)
        print("   Restored it; tasks back:", [t.title for t in store.tasks.list(project_id=project.id)])

    with open_store(engine) as store:
        print("7) Rules:", *retention.explain_rules(settings), sep="\n   - ")
        later = retention.preview(store, settings, now=utc_now() + timedelta(days=400))
        print("   In 400 days these would expire:", [(i.kind, i.label) for i in later.records])
    engine.dispose()

print(f"\nDemo data folder (safe to delete): {data_dir}")
