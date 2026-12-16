"""M6: answering from the user's documents (Hannah's research folder, see knowledge_fixtures.py).

No network: the "hash" embedder is used (no model download) and models are scripted fakes."""
import json
import os
import shutil
import time

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage

from assistant import config
from assistant.db import init_db
from assistant.knowledge import tables
from assistant.knowledge.loaders import load
from assistant.knowledge.retrieval import Retriever, eval_history, record_eval, run_eval
from assistant.llm.catalog import ModelInfo
from assistant.llm.fake import tool_call
from assistant.observability import obs
from assistant.repository import DataError
from assistant.services import AppContext
from tests.conftest import FAKE_KEY
from tests.knowledge_fixtures import QUESTIONS, make_research_folder

TOKEN = "test-token-0123456789abcdef0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


# ---- setup -----------------------------------------------------------------------------

@pytest.fixture
def world(tmp_path):
    research = make_research_folder(tmp_path / "home")
    return {"research": research, "hannah": research.parent, "accountant": research.parent / "accountant"}


def _config(isolated, world, **extra) -> None:
    isolated.mkdir(parents=True, exist_ok=True)
    (isolated / "config.json").write_text(json.dumps({
        "default_model": "fake-large", "llm_fallback_models": ["fake-small"], "llm_retry_wait_seconds": 0,
        "timezone": "Asia/Kolkata", "knowledge_embedder": "hash",
        "workspaces": {"research": str(world["research"])}, **extra}), encoding="utf-8")


def _add_fakes(ctx) -> None:
    ctx.gateway.sleep = lambda seconds: None
    ctx.gateway.catalog.add(ModelInfo("fake-large", "fake", "Fake large", 2.0, 10.0, tier=2))
    ctx.gateway.catalog.add(ModelInfo("fake-small", "fake", "Fake small", 0.1, 0.5, tier=1))


@pytest.fixture
def kctx(isolated, monkeypatch, fake, world):
    monkeypatch.setenv("DA_ANTHROPIC_API_KEY", FAKE_KEY)
    _config(isolated, world)
    manager = config.init_settings(env_file=None)
    config.ensure_data_dirs(manager.current)
    obs.configure(manager.current.runs_dir)
    engine = init_db(manager.current)
    ctx = AppContext(manager, engine, providers={"fake": fake})
    _add_fakes(ctx)
    yield ctx
    ctx.stop_background()
    engine.dispose()


def change(ctx, **values) -> None:
    """Change settings in config.json and apply them now (as the running app would)."""
    for key, value in values.items():
        config.save_config_value(ctx.settings, key, value)
    ctx.settings_manager._stamp = None
    ctx.settings_manager.reload_if_changed()


def index(ctx, source_id: str | None = None) -> dict:
    """Queue an index job for the folder and run it now. Returns the job's result."""
    with ctx.unit_of_work() as svc:
        job = ctx.queue.enqueue(svc.store.session, "knowledge.index", {"source_id": source_id})
        job_id = job.id
    ctx.worker.run_until_idle(kinds={"knowledge.index"})
    job = ctx.queue.get(job_id)
    assert job["status"] == "done", job
    return job["result"]


@pytest.fixture
def indexed(kctx):
    source = kctx.knowledge.add_source("research")
    first = index(kctx, source["id"])
    return kctx, source, first


def doc_paths(ctx, status: str | None = None) -> set[str]:
    return {d.path for d in ctx.knowledge.documents(status=status)}


def search(ctx, question: str, assistant: str | None = None, **kw):
    return Retriever(ctx.knowledge, ctx.queue).search(question, assistant=assistant, **kw)


# ---- reading many kinds of documents ----------------------------------------------------

def test_each_kind_of_document_is_read_into_sections(world, tmp_path):
    r = world["research"]
    md = load(r / "papers" / "heat-islands-v1.md")
    assert md.status == "ok" and md.title == "Urban Heat Islands in Lisbon"
    pdf = load(r / "papers" / "heat-islands-v2.pdf")
    assert [s.location for s in pdf.sections] == ["page 1", "page 2"] and "132 sites" in pdf.sections[0].text
    docx = load(r / "people" / "collaborations.docx")
    assert docx.title == "Collaborations" and any("Ravi joined in January 2024" in s.text for s in docx.sections)
    scan = load(r / "scans" / "chapter-3-scan.pdf")
    assert scan.status == "needs_ocr" and "OCR is not available" in scan.detail     # said, not silently empty
    xlsx = load(r / "data" / "hours.xlsx")
    [table] = xlsx.tables
    assert table.blank_rows == 2 and len(table.rows) == 4
    assert any("'Date'" in n and "mislabelled" in n for n in table.notes)
    (tmp_path / "x.csv").write_text("name;hours\nAna;3\n\nRavi;4\n", encoding="utf-8")
    csv_doc = load(tmp_path / "x.csv")
    assert csv_doc.tables[0].columns == ["name", "hours"] and csv_doc.tables[0].blank_rows == 1
    (tmp_path / "photo.jpg").write_bytes(b"\xff\xd8")
    assert load(tmp_path / "photo.jpg").status == "skipped"
    (tmp_path / "broken.pdf").write_bytes(b"%PDF-1.4 this is not really a pdf")
    assert load(tmp_path / "broken.pdf").status == "failed"


# ---- indexing: through the job queue, only what changed, crash-safe ---------------------

def test_indexing_a_folder_runs_as_a_job_and_reports_what_it_could_not_read(indexed):
    ctx, source, first = indexed
    assert first["indexed"] == 7 and first["needs_ocr"] == 1 and first["files"] == 8
    assert doc_paths(ctx, "needs_ocr") == {"scans/chapter-3-scan.pdf"}
    assert not any("accountant" in p or "tax" in p for p in doc_paths(ctx))     # one level up: never read
    status = ctx.knowledge.status()
    assert status["in_step"] and status["passages"] == status["vectors"] > 0
    assert status["not_indexed"][0]["status"] == "needs_ocr"
    assert ctx.knowledge.check()["healthy"]


def test_a_second_run_only_processes_what_changed(indexed):
    ctx, source, _ = indexed
    again = index(ctx, source["id"])
    assert again["unchanged"] == 8 and again["indexed"] == 0 and again["vectors_added"] == 0
    research = ctx.settings.workspaces["research"]
    notes = research / "notes" / "meeting-2024-03.md"
    notes.write_text(notes.read_text(encoding="utf-8") + "\nThe budget was 40,000 EUR.\n", encoding="utf-8")
    os.utime(research / "drafts" / "draft-intro.txt")                 # saved again, same content
    third = index(ctx, source["id"])
    assert third["indexed"] == 1 and third["touched"] == 1 and third["unchanged"] == 6
    assert search(ctx, "What was the budget of the Beacon project?").hits[0].path == "notes/meeting-2024-03.md"


def test_renamed_moved_and_deleted_files(indexed):
    ctx, source, _ = indexed
    research = ctx.settings.workspaces["research"]
    (research / "drafts" / "final").mkdir()
    shutil.move(research / "drafts" / "draft-intro.txt", research / "drafts" / "final" / "intro-v3 FINAL.txt")
    (research / "misc" / "lentil-soup.txt").unlink()
    result = index(ctx, source["id"])
    assert result["moved"] == 1 and result["removed"] == 1 and result["indexed"] == 0     # no re-reading
    assert "drafts/final/intro-v3 FINAL.txt" in doc_paths(ctx) and "misc/lentil-soup.txt" not in doc_paths(ctx)
    hit = search(ctx, "why tree cover matters for heat islands chapter introduction").hits
    assert "drafts/final/intro-v3 FINAL.txt" in [h.path for h in hit]
    assert ctx.knowledge.check()["healthy"]


def test_a_crash_part_way_keeps_what_was_done_and_the_next_run_finishes(kctx, monkeypatch):
    source = kctx.knowledge.add_source("research")
    real_save = kctx.knowledge.save_document
    calls = {"n": 0}

    def dies_on_the_fourth(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 4:
            raise RuntimeError("laptop battery died")
        return real_save(*args, **kwargs)
    monkeypatch.setattr(kctx.knowledge, "save_document", dies_on_the_fourth)
    with kctx.unit_of_work() as svc:
        job_id = kctx.queue.enqueue(svc.store.session, "knowledge.index", {"source_id": source["id"]}).id
    kctx.worker.run_until_idle(kinds={"knowledge.index"})
    job = kctx.queue.get(job_id)
    assert job["status"] == "queued" and "battery" in job["last_error"]          # will be tried again
    assert len(kctx.knowledge.documents()) == 3                                  # the first three are kept
    monkeypatch.setattr(kctx.knowledge, "save_document", real_save)
    kctx.worker.run_until_idle(now=job["run_at"], kinds={"knowledge.index"})
    result = kctx.queue.get(job_id)["result"]
    assert result["unchanged"] == 3 and result["indexed"] + result["needs_ocr"] == 5
    assert kctx.knowledge.check()["healthy"]


def test_a_cancelled_run_does_not_delete_what_it_had_not_looked_at_yet(indexed, monkeypatch):
    ctx, source, _ = indexed
    research = ctx.settings.workspaces["research"]
    for p in list(research.rglob("*.md")) + list(research.rglob("*.txt")):
        p.write_text(p.read_text(encoding="utf-8") + "\nedited\n", encoding="utf-8")    # 4 files changed
    import assistant.knowledge.indexer as indexer
    real_load, seen = indexer.load, []

    def cancel_after_two(path, data=None):
        seen.append(path)
        if len(seen) == 2:
            ctx.queue.cancel(job_id)
        return real_load(path, data)
    monkeypatch.setattr(indexer, "load", cancel_after_two)
    with ctx.unit_of_work() as svc:
        job_id = ctx.queue.enqueue(svc.store.session, "knowledge.index", {"source_id": source["id"]}).id
    ctx.worker.run_until_idle(kinds={"knowledge.index"})
    assert ctx.queue.get(job_id)["status"] == "cancelled"
    assert len(ctx.knowledge.documents()) == 8                    # nothing removed by a half-finished walk


def test_a_file_edited_while_being_read_is_not_saved_half_old(indexed, monkeypatch):
    ctx, source, _ = indexed
    research = ctx.settings.workspaces["research"]
    notes = research / "notes" / "meeting-2024-03.md"
    notes.write_text("# Beacon\nRavi Menon joined in February 2024.\n", encoding="utf-8")
    import assistant.knowledge.indexer as indexer
    real_load = indexer.load

    def edit_while_reading(path, data=None):
        if path.name == notes.name:
            time.sleep(0.02)
            notes.write_text("# Beacon\nRavi Menon joined in March 2024, and left in May.\n", encoding="utf-8")
        return real_load(path, data)
    monkeypatch.setattr(indexer, "load", edit_while_reading)
    result = index(ctx, source["id"])
    assert result["changing"] == 1
    assert doc_paths(ctx, "changing") == {"notes/meeting-2024-03.md"}
    again = [j for j in ctx.queue.list(kind="knowledge.index") if j["status"] == "queued"]
    assert again and "changing" in again[0]["reason"]                          # looked at again shortly
    monkeypatch.setattr(indexer, "load", real_load)
    assert index(ctx, source["id"])["indexed"] == 1
    assert "March 2024" in search(ctx, "When did Ravi Menon join Beacon?").hits[0].text


def test_excluding_files_and_folders_that_are_not_hers(indexed):
    ctx, source, _ = indexed
    ctx.knowledge.set_exclude(source["id"], ["misc/*"])
    assert all(h.path != "misc/lentil-soup.txt" for h in search(ctx, "lentil soup recipe cumin").hits)  # at once
    result = index(ctx, source["id"])
    assert result["removed"] == 1 and "misc/lentil-soup.txt" not in doc_paths(ctx)


def test_folders_cannot_overlap_or_leave_the_boundary(kctx):
    kctx.knowledge.add_source("research", "papers")
    with pytest.raises(DataError, match="overlaps"):
        kctx.knowledge.add_source("research")
    from assistant.boundary import OutsideBoundaryError
    with pytest.raises(OutsideBoundaryError):
        kctx.knowledge.add_source("research", "../accountant")
    with pytest.raises(OutsideBoundaryError):
        kctx.knowledge.add_source("accountant")


# ---- the boundary in answers --------------------------------------------------------------

def test_answers_never_include_material_outside_what_the_assistant_may_reach(indexed, world):
    ctx, _, _ = indexed
    change(ctx, workspaces={"research": str(world["research"]), "accountant": str(world["accountant"])})
    tax = ctx.knowledge.add_source("accountant")
    index(ctx, tax["id"])
    question = "How much was the tax refund for 2025?"
    assert search(ctx, question).hits[0].path == "tax-2025.txt"              # the user (no assistant) sees it
    change(ctx, assistant_workspaces={"docs": ["research"], "research": ["research"], "tables": ["research"]})
    for assistant in ("docs", "research", "tables"):
        result = search(ctx, question, assistant=assistant)
        assert all(h.workspace == "research" for h in result.hits)
        assert not result.answerable                                          # "not in the documents"
    # the user removes the workspace: its passages disappear from every answer at once
    change(ctx, workspaces={"research": str(world["research"])}, assistant_workspaces={})
    assert all(h.workspace == "research" for h in search(ctx, question).hits)


def test_a_workspace_pointed_somewhere_else_does_not_leak_old_passages(indexed, tmp_path):
    ctx, _, _ = indexed
    other = tmp_path / "elsewhere"
    other.mkdir()
    change(ctx, workspaces={"research": str(other)})
    result = search(ctx, "Who worked with Ana Costa on Project Atlas?")
    assert result.hits == [] and not result.answerable


def test_deleted_and_changed_files_are_checked_at_answer_time(indexed):
    ctx, source, _ = indexed
    research = ctx.settings.workspaces["research"]
    (research / "people" / "collaborations.docx").unlink()
    result = search(ctx, "Who worked with Ana Costa on Project Atlas?")
    assert all(h.path != "people/collaborations.docx" for h in result.hits)
    notes = research / "notes" / "meeting-2024-03.md"
    notes.write_text(notes.read_text(encoding="utf-8") + "\nEdited.\n", encoding="utf-8")
    hit = next(h for h in search(ctx, "When did Ravi Menon join Project Beacon?").hits
               if h.path == "notes/meeting-2024-03.md")
    assert hit.stale and any("changed after it was indexed" in w for w in hit.why)
    queued = [j for j in ctx.queue.list(kind="knowledge.index") if j["status"] == "queued"]
    assert queued                                                              # re-index on its way
    index(ctx, source["id"])
    assert "people/collaborations.docx" not in doc_paths(ctx)


# ---- retrieval: hybrid, re-ranked, explained, measured -------------------------------------

def test_search_combines_keyword_and_meaning_and_explains_the_ranking(indexed):
    ctx, _, _ = indexed
    result = search(ctx, "Who worked with Ana Costa on Project Atlas?")
    top = result.hits[0]
    assert result.answerable and top.path == "people/collaborations.docx"
    assert top.keyword_rank and top.meaning_rank
    assert any(w.startswith("keyword search #") for w in top.why)
    assert any(w.startswith("meaning search #") for w in top.why)
    assert any(w.startswith("score = ") for w in top.why)                    # the arithmetic, in full
    assert [h.score for h in result.hits] == sorted((h.score for h in result.hits), reverse=True)


def test_questions_the_documents_do_not_answer_are_said_to_be_unanswered(indexed):
    ctx, _, _ = indexed
    for question in ("What is the expiry date of my passport?", "Which volcano erupted in Iceland in 1783?"):
        result = search(ctx, question)
        assert not result.answerable and "don't seem to cover" in result.reason


def test_retrieval_quality_is_scored_and_compared_with_the_last_run(indexed):
    ctx, _, _ = indexed
    path = ctx.settings.data_dir / "retrieval_evals.jsonl"
    first = record_eval(path, run_eval(ctx.knowledge, QUESTIONS), QUESTIONS)
    assert first["score"] == 1.0 and "change" not in first
    second = record_eval(path, run_eval(ctx.knowledge, QUESTIONS), QUESTIONS)
    assert second["change"] == 0 and second["verdict"] == "about the same"
    change(ctx, knowledge_min_relevance=0.95)                              # a bad change ...
    third = record_eval(path, run_eval(ctx.knowledge, QUESTIONS), QUESTIONS)
    assert third["verdict"] == "worse" and third["change"] < 0             # ... is caught
    assert [r["score"] for r in eval_history(path)] == [1.0, 1.0, third["score"]]


# ---- contradictions --------------------------------------------------------------------------

def test_two_versions_that_disagree_are_surfaced_not_resolved(indexed):
    ctx, source, first = indexed
    assert first["in_version_groups"] == 2 and first["new_conflicts"] == 2
    topics = {c["topic"] for c in ctx.knowledge.conflicts()}
    assert any("sites" in t for t in topics) and any("degrees" in t for t in topics)
    hit = next(h for h in search(ctx, "How many sites were measured in the heat island study?").hits
               if h.conflicts)
    assert {c["other_says"] for c in hit.conflicts} & {
        "The study measured surface temperatures at 120 sites across Lisbon between June and August 2022.",
        "The study measured surface temperatures at 132 sites across Lisbon between June and August 2022."}
    dismissed = ctx.knowledge.conflicts()[0]["id"]
    ctx.knowledge.set_conflict_status(dismissed, "dismissed")
    index(ctx, source["id"])
    assert dismissed not in {c["id"] for c in ctx.knowledge.conflicts()}   # stays dismissed after re-index


def test_the_model_checks_similar_passages_from_different_documents_once(indexed, fake):
    ctx, _, _ = indexed
    fake.script("fake-large", lambda messages: json.dumps(
        {"contradicts": "February 2024" in messages[-1].content and "January 2024" in messages[-1].content,
         "topic": "when Ravi joined Beacon", "claim_a": "January 2024", "claim_b": "February 2024"}))
    from assistant.knowledge.conflicts import scan_with_model
    first = scan_with_model(ctx, limit=50)
    assert first["pairs_checked"] > 0
    asked = len(fake.calls)
    again = scan_with_model(ctx, limit=50)
    assert again["pairs_checked"] == 0 and len(fake.calls) == asked          # nothing is paid for twice


# ---- a damaged index ---------------------------------------------------------------------------

def test_a_damaged_index_is_found_and_repaired(indexed):
    ctx, _, _ = indexed
    kb = ctx.knowledge
    n = kb.status()["passages"]
    some = kb.collection().get(limit=3)["ids"]
    kb.collection().delete(ids=some)                                      # vectors lost
    kb.collection().upsert(ids=["orphan"], embeddings=[[0.1] * 512], metadatas=[{"document_id": "x", "workspace": "research"}])
    from sqlalchemy import text
    with kb.engine.begin() as con:
        con.execute(text("DELETE FROM kb_chunks_fts WHERE rowid IN (SELECT rowid FROM kb_chunks_fts LIMIT 2)"))
    report = kb.check()
    assert not report["healthy"] and {p["kind"] for p in report["problems"]} == {"keyword_index", "vectors"}
    done = kb.repair()["done"]
    assert len(done) == 3 and kb.check()["healthy"] and kb.status()["vectors"] == n


def test_an_unreadable_vector_store_is_moved_aside_and_rebuilt(indexed):
    ctx, _, _ = indexed
    kb = ctx.knowledge
    kb.close()
    shutil.rmtree(kb.chroma_path())
    kb.chroma_path().mkdir()
    (kb.chroma_path() / "chroma.sqlite3").write_bytes(b"this is not a database")
    assert not kb.check()["healthy"]
    kb.repair()
    assert kb.check()["healthy"]
    assert search(ctx, "Who worked with Ana Costa on Project Atlas?").hits[0].path == "people/collaborations.docx"


def test_rebuild_from_files_starts_over(indexed):
    ctx, _, _ = indexed
    with ctx.unit_of_work() as svc:
        ctx.queue.enqueue(svc.store.session, "knowledge.rebuild", {"from_files": True})
    ctx.worker.run_until_idle(kinds={"knowledge.rebuild", "knowledge.index"})
    assert len(ctx.knowledge.documents()) == 8 and ctx.knowledge.check()["healthy"]


# ---- tables ----------------------------------------------------------------------------------

def test_tables_can_be_described_and_queried_read_only(indexed):
    ctx, _, _ = indexed
    [table] = tables.list_tables(ctx.knowledge)
    info = tables.describe(ctx.knowledge, table["id"])
    assert info["blank_rows_dropped"] == 2 and "mislabelled" in info["warnings"][0]
    assert [c["sql_name"] for c in info["columns"]] == ["date", "project", "hours"]
    result = tables.query(ctx.knowledge, table["id"],
                          "SELECT date AS person, SUM(hours) FROM t WHERE project = 'Beacon' GROUP BY 1 ORDER BY 1")
    assert result["rows"] == [("Ana Costa", 7.5), ("Ravi Menon", 16)]
    for bad in ("DELETE FROM t", "SELECT 1; DROP TABLE t", "ATTACH DATABASE 'x.db' AS x",
                "WITH x AS (SELECT 1) INSERT INTO t VALUES (1,2,3)", "PRAGMA table_info(t)"):
        with pytest.raises(DataError):
            tables.query(ctx.knowledge, table["id"], bad)
    with pytest.raises(DataError, match="longer than"):
        tables.query(ctx.knowledge, table["id"], "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) "
                                                 "SELECT count(*) FROM n")


# ---- the assistants -----------------------------------------------------------------------------

def _tool_text(messages) -> str:
    return [m for m in messages if isinstance(m, ToolMessage)][-1].content


def test_the_docs_assistant_answers_with_sources(indexed, fake):
    ctx, _, _ = indexed
    fake.script("fake-large", tool_call("search_documents", question="Who worked with Ana Costa on Atlas?"),
                lambda messages: "Hannah Weber worked with Ana Costa on Project Atlas from March 2022 to "
                                 "June 2023 [S1]." if "[S1] people/collaborations.docx" in _tool_text(messages)
                else "unexpected")
    reply = ctx.chat.send("docs", "Who worked with Ana on Atlas?")
    assert reply["grounded"] and reply["invalid_citations"] == [] and not reply["not_in_documents"]
    assert reply["sources"][0]["path"] == "people/collaborations.docx"
    assert reply["reply"].endswith("Sources:\n[S1] people/collaborations.docx, Who worked with whom")


def test_made_up_citations_are_caught(indexed, fake):
    ctx, _, _ = indexed
    fake.script("fake-large", tool_call("search_documents", question="Atlas"), "Atlas started in 2019 [S9].")
    reply = ctx.chat.send("docs", "When did Atlas start?")
    assert reply["invalid_citations"] == ["S9"] and not reply["grounded"] and "Sources:" not in reply["reply"]


def test_when_the_documents_do_not_say_the_assistant_is_told_so(indexed, fake):
    ctx, _, _ = indexed
    fake.script("fake-large", tool_call("search_documents", question="passport expiry date"),
                lambda messages: "Your documents don't say." if _tool_text(messages).startswith("NOT IN THE DOCUMENTS")
                else "guessed")
    reply = ctx.chat.send("docs", "When does my passport expire?")
    assert reply["reply"] == "Your documents don't say." and reply["not_in_documents"]


def test_disagreements_reach_the_assistant(indexed, fake):
    ctx, _, _ = indexed
    seen = {}

    def answer(messages):
        seen["tool"] = _tool_text(messages)
        return "The versions disagree: 120 sites [S1] or 132 sites [S2]."
    fake.script("fake-large", tool_call("search_documents", question="How many sites were measured?"), answer)
    reply = ctx.chat.send("research", "How many sites were measured?")
    assert "DISAGREEMENT with" in seen["tool"] and "several versions" in seen["tool"]
    assert len(reply["sources"]) == 2


def test_the_tables_assistant_computes_with_sql(indexed, fake):
    ctx, _, _ = indexed
    [table] = tables.list_tables(ctx.knowledge)
    fake.script("fake-large", tool_call("describe_table", table_id=table["id"]),
                tool_call("query_table", table_id=table["id"],
                          sql="SELECT SUM(hours) FROM t WHERE date = 'Ravi Menon'"),
                lambda messages: f"Ravi logged {json.loads(_tool_text(messages))['rows'][0][0]} hours [S1].")
    reply = ctx.chat.send("tables", "How many hours did Ravi log?")
    assert reply["reply"].startswith("Ravi logged 16 hours [S1].")
    assert reply["sources"][0]["kind"] == "table" and reply["sources"][0]["path"] == "data/hours.xlsx"
    assert fake.tools_seen[-1] == ["remember", "list_tables", "describe_table",
                                                             "query_table", "search_documents"]


def test_the_research_assistant_can_list_look_inside_and_read_around(indexed, fake):
    ctx, _, _ = indexed
    fake.script("fake-large", tool_call("list_documents"),
                tool_call("search_in_document", document="collaborations", question="Beacon"),
                tool_call("read_passage", label="S1"), "Done [S1].")
    reply = ctx.chat.send("research", "Who worked on Beacon?")
    tool_messages = [m.content for m in fake.calls[-1][1] if isinstance(m, ToolMessage)]
    assert "heat-islands-v2.pdf" in tool_messages[0] and "needs_ocr" in tool_messages[0]
    assert tool_messages[1].startswith("[S1] people/collaborations.docx")
    assert "Beacon | Ana Costa, Ravi Menon" in tool_messages[2] and "Project list" in tool_messages[2]
    assert reply["grounded"]


# ---- API and CLI --------------------------------------------------------------------------------

@pytest.fixture
def api(isolated, monkeypatch, fake, world):
    from assistant.api.app import create_app
    monkeypatch.setenv("DA_API_TOKEN", TOKEN)
    monkeypatch.setenv("DA_ANTHROPIC_API_KEY", FAKE_KEY)
    _config(isolated, world)
    app = create_app(config.init_settings(env_file=None), background=False, providers={"fake": fake})
    ctx = app.state.ctx
    _add_fakes(ctx)
    yield TestClient(app, base_url="http://127.0.0.1"), ctx
    ctx.stop_background()


def test_the_knowledge_api(api):
    client, ctx = api
    assert client.get("/api/v2/knowledge/status").status_code == 401
    r = client.post("/api/v2/knowledge/sources", headers=AUTH, json={"workspace": "research", "path": ""})
    assert r.status_code == 202 and r.json()["job"]["kind"] == "knowledge.index"
    ctx.worker.run_until_idle(kinds={"knowledge.index"})
    assert client.get("/api/v2/knowledge/status", headers=AUTH).json()["documents"] == {"indexed": 7, "needs_ocr": 1}
    found = client.post("/api/v2/knowledge/search", headers=AUTH,
                        json={"query": "Who worked with Ana Costa on Project Atlas?"}).json()
    assert found["answerable"] and found["hits"][0]["why"]
    assert client.post("/api/v2/knowledge/search", headers=AUTH,
                       json={"query": "x", "assistant": "nobody"}).status_code == 404
    assert client.post("/api/v2/knowledge/check", headers=AUTH).json()["healthy"]
    assert len(client.get("/api/v2/knowledge/conflicts", headers=AUTH).json()) == 2
    ev = client.post("/api/v2/knowledge/eval", headers=AUTH, json={"questions": QUESTIONS}).json()
    assert ev["score"] == 1.0 and len(client.get("/api/v2/knowledge/eval/history", headers=AUTH).json()) == 1
    [table] = client.get("/api/v2/knowledge/tables", headers=AUTH).json()
    q = client.post(f"/api/v2/knowledge/tables/{table['id']}/query", headers=AUTH, json={"sql": "DELETE FROM t"})
    assert q.status_code == 400
    assert client.post("/api/v2/knowledge/sources", headers=AUTH,
                       json={"workspace": "research", "path": "../accountant"}).status_code == 404


def test_the_knowledge_cli(isolated, world, capsys, monkeypatch):
    from assistant.cli import main
    _config(isolated, world)
    assert main(["knowledge", "add", "research", "--exclude", "misc/*"]) == 0
    out = capsys.readouterr().out
    assert "knowledge.index: done" in out and "indexed 6" in out
    assert main(["knowledge", "search", "Who", "worked", "with", "Ana", "on", "Atlas?", "--explain"]) == 0
    out = capsys.readouterr().out
    assert "people/collaborations.docx" in out and "score = " in out
    assert main(["knowledge", "status"]) == 0 and "needs_ocr" in capsys.readouterr().out
    assert main(["knowledge", "check"]) == 0
    (isolated / "q.json").write_text(json.dumps(QUESTIONS[:3]), encoding="utf-8")
    assert main(["knowledge", "eval", "--questions", str(isolated / "q.json")]) == 0
    assert "score 1.000" in capsys.readouterr().out
    assert main(["knowledge", "conflicts"]) == 0 and "numbers_differ" in capsys.readouterr().out


def test_indexing_and_search_never_use_the_network(kctx, monkeypatch):
    """Local-first: documents, passages and vectors never leave the machine (Chroma's
    telemetry is off; embeddings are computed locally). Any outside connection fails the test."""
    import socket
    tried = []
    real_connect = socket.socket.connect

    def local_only(self, address):
        host = address[0] if isinstance(address, tuple) else str(address)
        if host not in ("127.0.0.1", "::1", "localhost"):
            tried.append(host)
            raise OSError("network blocked by test")
        return real_connect(self, address)

    def no_lookup(host, *args, **kwargs):
        tried.append(host)
        raise OSError("network blocked by test")
    monkeypatch.setattr(socket.socket, "connect", local_only)
    monkeypatch.setattr(socket, "getaddrinfo", no_lookup)
    source = kctx.knowledge.add_source("research")
    index(kctx, source["id"])
    assert search(kctx, "Who worked with Ana Costa on Project Atlas?").answerable
    assert kctx.knowledge.repair()["done"] == [] and kctx.knowledge.check()["healthy"]
    assert tried == []


def test_the_example_question_set_matches_the_test_folder():
    from pathlib import Path
    example = Path(__file__).parents[1] / "docs" / "retrieval-questions.example.json"
    assert json.loads(example.read_text(encoding="utf-8")) == QUESTIONS
