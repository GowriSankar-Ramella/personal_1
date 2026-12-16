"""M7 long-term memory: shared by every assistant, learned with its source, cleaned up over time,
explained on request, and under the user's control (correct, confirm, forget, never keep)."""
import json
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from assistant import config
from assistant.db import init_db
from assistant.domain import utc_now
from assistant.models import HistoryRow, MemoryBlockRow, MemoryRow
from assistant.observability import obs
from assistant.services import AppContext
from tests.conftest import FAKE_KEY
from tests.run_fixtures import Brain
from tests.test_knowledge import _add_fakes, index


@pytest.fixture
def mem(llm_ctx, fake):
    fake.default = Brain()
    return llm_ctx.memory


def by_content(mem, text, **kw) -> dict:
    return next(m for m in mem.list(**kw) if m["content"] == text)


def test_a_memory_records_where_it_came_from_and_explains_itself(mem):
    out = mem.remember("Prefers short emails", kind="preference")
    assert out["action"] == "added" and out["memory"]["confidence"] == 0.95
    why = mem.explain(out["memory"]["id"])
    assert "you said (user" in why["explanation"] and "Prefers short emails" in why["explanation"]
    assert why["history"][0]["action"] == "create"


def test_the_same_fact_again_confirms_it_instead_of_duplicating(mem):
    mem.remember("Lives in Lisbon", key="home_city")
    again = mem.learn({"content": "Lives in Lisbon", "key": "home_city"},
                      {"source": "conversation:c1/message:m1", "quote": "I live in Lisbon", "effect": "learned"},
                      0.7, stated=False, actor="test")
    assert again["action"] == "confirmed" and len(mem.list()) == 1
    assert len(again["memory"]["evidence"]) == 2


def test_a_new_answer_from_the_user_replaces_the_old_one(mem):
    old = mem.remember("Lives in Lisbon", key="home_city")["memory"]
    new = mem.remember("Lives in Porto", key="home_city")
    assert new["action"] == "replaced" and new["replaced"] == [old["id"]]
    assert [m["content"] for m in mem.list()] == ["Lives in Porto"]
    hidden = by_content(mem, "Lives in Lisbon", include_hidden=True)
    assert hidden["status"] == "superseded" and hidden["superseded_by"] == new["memory"]["id"]


def test_an_inferred_contradiction_marks_both_uncertain_until_the_user_decides(mem):
    stated = mem.remember("Lives in Lisbon", key="home_city")["memory"]
    out = mem.learn({"content": "Lives in Porto", "key": "home_city"},
                    {"source": "conversation:c1/message:m9", "quote": "back home in Porto", "effect": "learned"},
                    0.7, stated=False, actor="memory.learn")
    assert out["action"] == "conflict"
    assert {m["status"] for m in mem.list()} == {"conflict"}
    prompt = mem.for_prompt()
    assert all("[uncertain" in line for line in prompt)
    assert "this DISAGREES" in mem.explain(stated["id"])["explanation"]
    mem.confirm(stated["id"])                                       # the user settles it
    assert [(m["content"], m["status"]) for m in mem.list()] == [("Lives in Lisbon", "active")]


def test_memories_are_learned_from_conversations_only_with_a_real_quote(llm_ctx, fake):
    fake.default = Brain()
    reply = llm_ctx.chat.send("general", "I live in Lisbon and I prefer short emails. invented")
    llm_ctx.worker.run_until_idle(kinds={"memory.learn"})            # not yet: waits until it is quiet
    assert llm_ctx.memory.list() == []
    llm_ctx.worker.run_until_idle(now=utc_now() + timedelta(minutes=11), kinds={"memory.learn"})
    found = {m["content"]: m for m in llm_ctx.memory.list()}
    assert set(found) == {"Lives in Lisbon", "Prefers short emails"}       # "Owns a boat" had no real quote
    lisbon = found["Lives in Lisbon"]
    assert lisbon["confidence"] == 0.7 and lisbon["key"] == "home_city"
    assert lisbon["evidence"][0]["source"].startswith(f"conversation:{reply['conversation_id']}/message:")
    assert lisbon["evidence"][0]["quote"] == "I live in Lisbon"
    # running again learns nothing new from the same messages
    with Session(llm_ctx.engine) as s, s.begin():
        llm_ctx.queue.enqueue(s, "memory.learn", {"conversation_id": reply["conversation_id"]})
    llm_ctx.worker.run_until_idle(kinds={"memory.learn"})
    assert len(llm_ctx.memory.list()) == 2


def test_memories_reach_every_assistant(llm_ctx, fake):
    llm_ctx.memory.remember("Prefers short emails")
    for assistant in ("general", "tasks"):
        llm_ctx.chat.send(assistant, "hi")
        assert "Prefers short emails" in fake.calls[-1][1][0].content


def test_never_keep_removes_it_for_good_and_it_is_not_learned_again(mem):
    m = mem.remember("Is seeing a therapist", key="health")["memory"]
    out = mem.forget(m["id"], never_keep=True)
    assert out["blocked"]
    with Session(mem.ctx.engine) as s:
        assert s.get(MemoryRow, m["id"]) is None
        assert not s.scalars(select(HistoryRow).where(HistoryRow.entity_id == m["id"])).all()
        block = s.scalars(select(MemoryBlockRow)).one()
        assert "therapist" not in block.content_norm                 # only a fingerprint is kept
    again = mem.learn({"content": "Is seeing a therapist"}, {"source": "x", "quote": "", "effect": "learned"},
                      0.7, stated=False, actor="memory.learn")
    assert again["action"] == "blocked" and mem.list() == []
    # only the user asking again lifts the block
    assert mem.remember("Is seeing a therapist")["action"] == "added"


def test_forget_without_never_keep_goes_to_the_trash(mem):
    m = mem.remember("Likes jazz")["memory"]
    assert mem.forget(m["id"])["forgotten"] == "to the trash"
    assert mem.list() == []
    with mem.ctx.unit_of_work() as svc:
        svc.store.memories.undelete(m["id"])
    assert [x["content"] for x in mem.list()] == ["Likes jazz"]


def test_a_correction_is_recorded_and_wins(mem):
    m = mem.remember("Lives in Lisbn", key="home_city")["memory"]
    fixed = mem.correct(m["id"], "Lives in Lisbon")
    assert fixed["content"] == "Lives in Lisbon" and fixed["evidence"][-1]["effect"] == "corrected"
    assert "you corrected it" in mem.explain(m["id"])["explanation"]


def test_maintenance_merges_duplicates_expires_and_marks_stale(mem):
    ev = {"source": "conversation:c/message:m", "quote": "q", "effect": "learned"}
    with mem.ctx.unit_of_work() as svc:          # written directly, as an older version might have
        from assistant.domain import Memory
        old = utc_now() - timedelta(days=400)
        svc.store.memories.add(Memory(content="Drinks coffee every morning", confidence=0.7, evidence=[ev]))
        svc.store.memories.add(Memory(content="Drinks coffee every single morning", confidence=0.6, evidence=[ev]))
        svc.store.memories.add(Memory(content="Is in Berlin this week", evidence=[ev],
                                      expires_at=utc_now() - timedelta(days=1)))
        svc.store.memories.add(Memory(content="Plays squash", confidence=0.7, evidence=[ev], last_confirmed_at=old))
        svc.store.memories.add(Memory(content="Name is Omar", evidence=[{**ev, "effect": "stated"}],
                                      last_confirmed_at=old))
    report = mem.maintain(check_documents=False)
    assert (report["merged"], report["expired"], report["stale"]) == (1, 1, 1)
    coffee = by_content(mem, "Drinks coffee every morning")
    assert any(e["effect"] == "merged" for e in coffee["evidence"])
    assert by_content(mem, "Plays squash")["status"] == "stale"
    assert by_content(mem, "Name is Omar")["status"] == "active"       # the user said it: not stale
    assert "Plays squash" not in mem.for_prompt() and "Is in Berlin this week" not in mem.for_prompt()


@pytest.fixture
def doc_ctx(isolated, monkeypatch, fake, tmp_path):
    folder = tmp_path / "home" / "notes"
    folder.mkdir(parents=True)
    (folder / "profile.md").write_text("# About me\n\nOmar lives in Porto since 2025, near the river.\n",
                                       encoding="utf-8")
    monkeypatch.setenv("DA_ANTHROPIC_API_KEY", FAKE_KEY)
    isolated.mkdir(parents=True, exist_ok=True)
    (isolated / "config.json").write_text(json.dumps({
        "default_model": "fake-large", "llm_fallback_models": ["fake-small"], "llm_retry_wait_seconds": 0,
        "knowledge_embedder": "hash", "workspaces": {"notes": str(folder)}}), encoding="utf-8")
    manager = config.init_settings(env_file=None)
    config.ensure_data_dirs(manager.current)
    obs.configure(manager.current.runs_dir)
    engine = init_db(manager.current)
    ctx = AppContext(manager, engine, providers={"fake": fake})
    _add_fakes(ctx)
    fake.default = Brain()
    yield ctx
    ctx.stop_background()
    engine.dispose()


def test_a_memory_that_contradicts_the_users_documents_is_flagged_with_the_document(doc_ctx):
    source = doc_ctx.knowledge.add_source("notes")
    index(doc_ctx, source["id"])
    m = doc_ctx.memory.remember("Lives in Lisbon", key="home_city")["memory"]
    report = doc_ctx.memory.maintain()
    assert report["checked"] == 1 and report["contradicted"] == 1
    after = doc_ctx.memory.get(m["id"])
    assert after["status"] == "conflict" and after["confidence"] < 0.95
    assert after["evidence"][-1]["source"] == "document:notes/profile.md"
    assert "profile.md" in doc_ctx.memory.explain(m["id"])["explanation"]
    # checked once: the next maintenance does not ask again
    assert doc_ctx.memory.maintain()["checked"] == 0


def test_an_overview_of_what_the_assistant_knows(mem):
    mem.remember("Lives in Lisbon", key="home_city")
    mem.learn({"content": "Lives in Porto", "key": "home_city"},
              {"source": "conversation:c/message:m", "quote": "Porto", "effect": "learned"}, 0.7, False, "t")
    mem.remember("Prefers short emails", kind="preference")
    view = mem.overview()
    assert view["total"] == 3 and view["by_kind"] == {"fact": 2, "preference": 1}
    assert view["by_origin"] == {"conversation": 1, "user": 2}
    assert {m["content"] for m in view["needs_a_decision"]} == {"Lives in Lisbon", "Lives in Porto"}
