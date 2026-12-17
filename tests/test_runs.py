"""M7 multi-step runs: Omar's meeting (twice, and a month later), a presentation that survives a
restart, partial parallel failures, the self-check limit, replay / branch / compare, and an email
with secrets in it. The model is a scripted fake (tests/run_fixtures.Brain): no network."""
import re
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from assistant import config
from assistant.domain import TaskStatus, utc_now
from assistant.llm.errors import ProviderError
from assistant.models import CommitmentRow
from assistant.repository import DataError
from assistant.runs import meeting as meetings
from assistant.runs.email import luhn, parse_email, screen_text
from assistant.runs.engine import RunService
from assistant.runs.slides import check_deck, load_brand, render, resolve_template
from tests.run_fixtures import EMAIL, FOLLOW_UP, SCAM, TRANSCRIPT, Brain


@pytest.fixture
def brain(fake):
    b = Brain()
    fake.default = b
    return b


@pytest.fixture
def ctx(llm_ctx, brain):
    config.save_config_value(llm_ctx.settings, "user_name", "Omar Haddad")
    config.save_config_value(llm_ctx.settings, "user_aliases", ["Omar"])
    return llm_ctx


def run(ctx, kind, data, **kw) -> dict:
    out = ctx.runs.start(kind, data, **kw)
    ctx.worker.run_until_idle(kinds={"run.execute"})
    return ctx.runs.get(out["run"]["id"])


def tasks(ctx) -> list:
    with ctx.unit_of_work() as svc:
        return svc.tasks.list(status=None, limit=None)


def count(ctx, row) -> int:
    with Session(ctx.engine) as s:
        return s.scalar(select(func.count()).select_from(row))


# ---- the meeting notes analyzer ------------------------------------------------------------------

def test_a_meandering_meeting_becomes_actions_with_owners_sources_and_tasks(ctx):
    r = run(ctx, "meeting", {"transcript": TRANSCRIPT, "title": "Weekly", "held_on": "2026-12-14"})
    assert r["status"] == "done", r["error"]
    result = r["result"]
    actions = {a["task"]: a for a in result["actions"]}
    # the same person under two names ("Omar" / "Omar Haddad") is one person, the user
    assert result["people"] == ["Lena Fischer", "Omar Haddad", "Raj Mehta"]
    budget = actions["send the revised budget to finance"]
    assert budget["owner"] == "Lena Fischer" and budget["due_text"] == "Friday"
    assert budget["sources"][0]["speaker"] == "Lena Fischer" and "revised budget" in budget["sources"][0]["quote"]
    # the owner changed half-way: the final owner wins and the change is recorded
    contract = actions["look at the vendor contract"]
    assert contract["owner"] == "Raj Mehta"
    assert any("Lena Fischer -> Raj Mehta" in c for c in contract["changes"])
    # "I'll sort that" without a date is still a promise; nobody owning a job is flagged
    assert actions["sort the launch checklist"]["owner"] == "Omar Haddad"
    assert "sort the launch checklist" in result["no_date"]
    assert result["unclear_owner"] == ["book the interview rooms"]
    # tasks only for the user's own actions and for ones nobody owns
    titles = sorted(t.title for t in tasks(ctx))
    assert titles == ["Find out who will: book the interview rooms", "sort the launch checklist"]
    note = next(t for t in tasks(ctx) if t.title == "sort the launch checklist").notes
    assert "Omar Haddad said" in note and "No date was given" in note
    assert result["topics"] == ["budget", "launch", "hiring", "vendor contract"]


def test_running_the_same_transcript_again_creates_nothing_twice(ctx):
    first = run(ctx, "meeting", {"transcript": TRANSCRIPT, "title": "Weekly"})
    again = ctx.runs.start("meeting", {"transcript": TRANSCRIPT, "title": "Weekly"})
    assert again["duplicate"] and again["run"]["id"] == first["id"] and "nothing was created twice" in again["message"]
    before = (len(tasks(ctx)), count(ctx, CommitmentRow))
    forced = run(ctx, "meeting", {"transcript": TRANSCRIPT, "title": "Weekly"}, force=True)   # analysed again
    assert forced["status"] == "done" and forced["id"] != first["id"]
    assert (len(tasks(ctx)), count(ctx, CommitmentRow)) == before
    assert forced["result"]["commitments_new"] == 0 and forced["result"]["tasks_created"] == []
    # the same text with different line endings / spacing is the same meeting
    assert meetings.meeting_id_of(TRANSCRIPT) == meetings.meeting_id_of(TRANSCRIPT.replace("\n", "\r\n  "))


def test_promises_are_followed_until_closed_and_trends_are_noticed(ctx):
    run(ctx, "meeting", {"transcript": TRANSCRIPT, "title": "Weekly 1", "held_on": "2026-12-14"})
    later = run(ctx, "meeting", {"transcript": FOLLOW_UP, "title": "Weekly 2", "held_on": "2026-12-21"})
    assert later["status"] == "done", later["error"]
    # Lena's budget promise was said to be done in the next meeting: closed, with where it was said
    closed = later["result"]["closed_earlier"]
    assert [c["text"] for c in closed] == ["send the revised budget to finance"]
    row = meetings.list_commitments(ctx, "done")[0]
    assert "Weekly 2" in row["closed_by"]
    # Omar completes his own task: the commitment closes with it
    mine = next(t for t in tasks(ctx) if t.title == "sort the launch checklist")
    with ctx.unit_of_work() as svc:
        svc.tasks.update(mine.id, {"status": TaskStatus.DONE}, mine.version)
    open_texts = [c["text"] for c in meetings.list_commitments(ctx, "open")]
    assert "sort the launch checklist" not in open_texts
    trends = later["result"]["trends"]
    assert {"topic": "budget", "meetings": 2, "dates": ["2026-12-14", "2026-12-21"]} in trends["recurring_topics"]
    assert trends["people"]["Lena Fischer"]["done"] == 1
    # a month on, a promise with no date is not forgotten: the daily review calls it slipping
    with ctx.unit_of_work() as svc:
        report = meetings.meeting_trends(svc.store.session, now=utc_now() + timedelta(days=30))
    assert any(s["text"] == "book the interview rooms" and "no date" in s["why"] for s in report["slipping"])


def test_the_daily_review_announces_slipping_commitments(ctx):
    run(ctx, "meeting", {"transcript": TRANSCRIPT, "title": "Weekly"})
    with Session(ctx.engine) as s, s.begin():
        for row in s.scalars(select(CommitmentRow)):
            row.created_at = utc_now() - timedelta(days=20)
    with ctx.unit_of_work() as svc:
        ctx.queue.enqueue(svc.store.session, "commitments.review", {})
    seen = []
    ctx.feed.publish = lambda topic, data: seen.append((topic, data))
    ctx.worker.run_until_idle(kinds={"commitments.review"})
    assert any(t == "commitments" and d["text"] == "book the interview rooms" for t, d in seen)


def test_a_transcript_nobody_can_parse_fails_with_a_clear_reason(ctx):
    r = run(ctx, "meeting", {"transcript": "we talked about many things and it was fine overall"})
    assert r["status"] == "failed" and r["error_kind"] == "permanent"
    assert "Name: what they said" in r["error"]
    with pytest.raises(DataError):
        ctx.runs.start("meeting", {"transcript": "short"})


# ---- parallel steps: what happens when only some fail -----------------------------------------------

def test_a_part_that_keeps_failing_is_dropped_and_reported(ctx, brain):
    config.save_config_value(ctx.settings, "run_min_branch_success", 0.5)
    long = "\n".join(f"Lena Fischer: I'll check item {n}." for n in range(40))       # two parts
    calls = {"n": 0}

    def second_part_broken(user):
        calls["n"] += 1
        if "U40" in user:
            return "this is not JSON"
        return Brain().meeting_extract(user, "")
    brain.on("meeting.extract", second_part_broken)
    r = run(ctx, "meeting", {"transcript": long})
    assert r["status"] == "done" and r["result"]["partial"]
    assert r["result"]["missing"][0].startswith("part 2:")


def test_when_too_many_parts_fail_the_run_fails(ctx, brain):
    brain.on("meeting.extract", "not JSON at all")
    r = run(ctx, "meeting", {"transcript": TRANSCRIPT})
    assert r["status"] == "failed" and "only 0 of 1 parts succeeded" in r["error"]


# ---- the presentation creator ---------------------------------------------------------------------

DATA = "Sales by region: North 120 units, South 95 units, East 140 units."


def test_a_presentation_is_one_self_contained_html_file_in_the_brand(ctx):
    r = run(ctx, "presentation", {"topic": "Q3 results", "template": "report", "brand": "northwind",
                                  "text": DATA, "slides": 6})
    assert r["status"] == "done", r["error"]
    html = open(r["result"]["artifact"], encoding="utf-8").read()
    assert html.startswith("<!DOCTYPE html>") and "<svg" in html and "Northwind Labs" in html
    # nothing is loaded from elsewhere (the SVG namespace is a name, not a download)
    assert not re.search(r"(src|href)\s*=\s*[\"']?https?:|url\(|@import|<link|<iframe", html, re.I)
    assert [s["layout"] for s in r["result"]["slides"]][0] == "title"
    assert r["result"]["unresolved_problems"] == []


def test_templates_build_on_one_another_and_brands_are_rules():
    workshop = resolve_template("workshop")
    assert workshop["chain"] == ["base", "talk", "workshop"]
    assert {"agenda", "exercise", "chart"} <= set(workshop["layouts"]) and workshop["rules"]["last"] == "closing"
    brand = load_brand("northwind", None)
    deck = {"slides": [{"layout": "title", "title": "A world-class synergy"},
                       {"layout": "bullets", "title": "x", "bullets": ["a"] * 6}]}
    problems = check_deck(deck, resolve_template("base"), brand)
    assert any("synergy" in p for p in problems) and any("6 bullets" in p for p in problems)
    page = render({"title": "<script>alert(1)</script>", "slides": [{"layout": "title", "title": "<b>x</b>"}]},
                  resolve_template("base"), brand)
    assert "<script>alert(1)" not in page and "&lt;b&gt;x&lt;/b&gt;" in page


def test_a_restart_in_the_middle_continues_without_redoing_finished_slides(ctx, brain, fake):
    down = {"on": True}

    def slide(user):
        if down["on"] and '"Point 2"' in user:
            raise ProviderError("overloaded", "529 the service is busy")
        return Brain().presentation_slide(user, "")
    brain.on("presentation.slide", slide)
    out = ctx.runs.start("presentation", {"topic": "Launch plan", "slides": 6})
    ctx.worker.run_until_idle(kinds={"run.execute"})
    waiting = ctx.runs.get(out["run"]["id"])
    assert waiting["status"] == "waiting" and waiting["error_kind"] == "temporary"
    written_before = brain.seen["presentation.slide"]
    # the service stops: a fresh RunService (as after a restart) reads the saved steps from disk
    ctx.runs.close()
    ctx.runs = RunService(ctx)
    down["on"] = False
    ctx.worker.run_until_idle(now=utc_now() + timedelta(hours=1), kinds={"run.execute"})
    done = ctx.runs.get(out["run"]["id"])
    assert done["status"] == "done", done["error"]
    # only the slide that failed was written again; the outline was not redone
    assert brain.seen["presentation.slide"] - written_before == 1
    assert brain.seen["presentation.outline"] == 1
    assert len(done["result"]["slides"]) == 6 and not done["result"]["partial"]


def test_a_slide_that_cannot_be_written_falls_back_to_its_outline(ctx, brain):
    def slide(user):
        return "nonsense" if '"Point 1"' in user else Brain().presentation_slide(user, "")
    brain.on("presentation.slide", slide)
    r = run(ctx, "presentation", {"topic": "Launch plan", "slides": 6})
    assert r["status"] == "done" and r["result"]["partial"]
    assert [s["degraded"] for s in r["result"]["slides"]].count(True) == 1


def test_the_self_check_stops_after_the_revision_limit(ctx, brain):
    brain.on("presentation.check", {"ok": False, "problems": ["the story is unclear"]})
    r = run(ctx, "presentation", {"topic": "Launch plan", "slides": 5})
    assert r["status"] == "done"
    assert brain.seen["presentation.revise"] == ctx.settings.run_max_revisions == r["result"]["revisions"]
    assert r["result"]["unresolved_problems"] == ["the story is unclear"]          # reported, not hidden


def test_rule_problems_left_after_the_limit_are_tidied_by_code(ctx, brain):
    config.save_config_value(ctx.settings, "run_max_revisions", 0)

    def wordy(user):
        slide = Brain().presentation_slide(user, "")
        if slide["layout"] == "bullets":
            slide["bullets"] = ["a disruptive world-class synergy of many many many words in one bullet here"] * 6
        return slide
    brain.on("presentation.slide", wordy)
    r = run(ctx, "presentation", {"topic": "Launch plan", "slides": 5, "brand": "northwind"})
    assert r["status"] == "done" and r["result"]["tidied"]
    assert r["result"]["unresolved_problems"] == []
    assert "synergy" not in open(r["result"]["artifact"], encoding="utf-8").read().lower()


# ---- examine, replay, branch, compare ---------------------------------------------------------------

def test_steps_can_be_examined_and_a_branch_compared_side_by_side(ctx):
    a = run(ctx, "presentation", {"topic": "Launch plan", "slides": 8, "template": "talk"})
    steps = ctx.runs.steps(a["id"])
    assert steps[0]["ran"] == ["(start)"] and any("write" in s["ran"] for s in steps)
    before_outline = next(s for s in steps if s["next"] == ["outline"])
    state = ctx.runs.step_state(a["id"], before_outline["step_id"])
    assert state["values"]["template"] == "talk"
    b = ctx.runs.branch(a["id"], before_outline["step_id"], {"template": "workshop"})
    ctx.worker.run_until_idle(kinds={"run.execute"})
    b = ctx.runs.get(b["id"])
    assert b["status"] == "done" and b["parent_run_id"] == a["id"] and b["options"]["dry_run"]
    report = ctx.runs.compare(a["id"], b["id"])
    parts = {p["part"]: p for p in report["parts"]}
    assert not parts["template"]["same"] and parts["template"]["b"] == "workshop"
    assert any(s["layout"] == "exercise" for s in parts["slides"]["only_in_b"])
    assert parts["brand"]["same"]


def test_a_replay_is_a_dry_run_that_creates_nothing(ctx):
    a = run(ctx, "meeting", {"transcript": TRANSCRIPT, "title": "Weekly"})
    before = len(tasks(ctx))
    replay = ctx.runs.replay(a["id"])
    ctx.worker.run_until_idle(kinds={"run.execute"})
    replay = ctx.runs.get(replay["id"])
    assert replay["status"] == "done" and replay["result"]["dry_run"]
    assert len(tasks(ctx)) == before
    assert ctx.runs.compare(a["id"], replay["id"])["parts"]


def test_a_run_can_be_cancelled_and_resumed(ctx):
    out = ctx.runs.start("presentation", {"topic": "Launch plan", "slides": 5})
    cancelled = ctx.runs.cancel(out["run"]["id"])
    assert cancelled["status"] == "cancelled"
    resumed = ctx.runs.resume(out["run"]["id"])
    assert resumed["status"] == "queued"
    ctx.worker.run_until_idle(kinds={"run.execute"})
    assert ctx.runs.get(out["run"]["id"])["status"] == "done"
    with pytest.raises(DataError):
        ctx.runs.resume(out["run"]["id"])          # done: replay instead


def test_progress_is_published_on_the_live_feed(ctx):
    seen = []
    original = ctx.feed.publish
    ctx.feed.publish = lambda topic, data: (seen.append((topic, data)), original(topic, data))
    run(ctx, "presentation", {"topic": "Launch plan", "slides": 5})
    runs = [d for t, d in seen if t == "runs"]
    assert runs[0]["message"] == "started" and runs[-1]["status"] == "done"
    assert any(d.get("step") == "write" for d in runs) and any("outlined" in d.get("message", "") for d in runs)


def test_run_cost_is_the_sum_of_its_model_calls(ctx):
    r = run(ctx, "presentation", {"topic": "Launch plan", "slides": 5})
    assert r["cost_usd"] > 0


def test_a_missing_api_key_fails_the_run_with_a_clear_reason(ctx, monkeypatch):
    monkeypatch.setattr(ctx.gateway, "invoke", lambda *a, **k: (_ for _ in ()).throw(
        config.MissingApiKeyError("No API key: set DA_ANTHROPIC_API_KEY in .env")))
    r = run(ctx, "presentation", {"topic": "Launch plan", "slides": 5})
    assert r["status"] == "failed" and "DA_ANTHROPIC_API_KEY" in r["error"]


# ---- the email assistant ------------------------------------------------------------------------------

def test_secrets_are_masked_before_the_model_sees_the_email(ctx, fake):
    r = run(ctx, "email", {"message": EMAIL, "instructions": "say yes"})
    assert r["status"] == "done", r["error"]
    sent = "\n".join(str(m.content) for _, messages in fake.calls for m in messages)
    assert "Tulip-4471" not in sent and "[PASSWORD-1]" in sent
    result = r["result"]
    assert result["sent"] is False and "Nothing was sent" in result["note"]
    assert [f["kind"] for f in result["flags"]] == ["sensitive"]
    assert [t["title"] for t in result["suggested_tasks"]] == ["Send the Q3 report", "Suggest a meeting time"]
    assert len(tasks(ctx)) == 0                                     # suggested, not created
    assert "Q3 report" in result["draft"]["body"]


def test_a_scam_is_flagged_and_the_reply_does_not_comply(ctx, fake):
    r = run(ctx, "email", {"message": SCAM})
    kinds = {f["kind"] for f in r["result"]["flags"]}
    assert {"sensitive", "instructions_in_email", "credential_request", "payment_pressure",
            "suspicious_link"} <= kinds
    sent = "\n".join(str(m.content) for _, messages in fake.calls for m in messages)
    assert "834221" not in sent and "DE89 3704" not in sent
    assert "phone" in r["result"]["draft"]["body"]


def test_an_unsafe_draft_is_revised(ctx, brain):
    brain.on("email.draft", {"subject": "Re: payment", "body": "Done - I have sent the payment of the invoice."})
    r = run(ctx, "email", {"message": EMAIL})
    assert r["result"]["revisions"] >= 1 and "sent the payment" not in r["result"]["draft"]["body"]


def test_the_email_goes_on_without_a_summary_if_that_part_fails(ctx, brain):
    brain.on("email.summarize", "garbage")
    r = run(ctx, "email", {"message": EMAIL})
    assert r["status"] == "done" and r["result"]["partial"] and r["result"]["summary"] is None
    assert r["result"]["missing"][0].startswith("part summary")


def test_email_parsing_and_screening_rules():
    e = parse_email(EMAIL)
    assert e["headers"]["subject"] == "Q3 report" and "I'll have it soon." in e["quoted"]
    assert "wrote:" not in e["text"]
    assert luhn("4111 1111 1111 1111") and not luhn("4111 1111 1111 1112")
    masked, flags, secrets = screen_text("card 4111 1111 1111 1111, not a card 1234 5678 9012 3456")
    assert "[CARD-1]" in masked and "1234 5678 9012 3456" in masked and len(secrets) == 1
    for text in ("password is: Tulip-4471", "Password: Tulip-4471", "pwd=Tulip-4471", "the password is Tulip-4471"):
        assert "Tulip-4471" not in screen_text(text)[0], text


def test_runs_never_use_the_network_apart_from_the_model(ctx, monkeypatch):
    import socket

    def refuse(*args, **kwargs):
        raise AssertionError("a run tried to open a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    for kind, data in (("meeting", {"transcript": TRANSCRIPT}), ("presentation", {"topic": "Launch", "slides": 5}),
                       ("email", {"message": EMAIL})):
        assert run(ctx, kind, data)["status"] == "done", kind


def test_two_variants_of_a_run_are_compared_side_by_side(ctx):
    a = run(ctx, "email", {"message": EMAIL})
    b = ctx.runs.replay(a["id"], options={"model": "fake-small", "variant": "small model"})
    ctx.worker.run_until_idle(kinds={"run.execute"})
    b = ctx.runs.get(b["id"])
    report = ctx.runs.compare(a["id"], b["id"])
    assert report["b"]["options"]["model"] == "fake-small"
    assert report["a"]["cost_usd"] > report["b"]["cost_usd"] > 0          # same work, cheaper model


def test_a_byte_order_mark_does_not_hide_the_first_speaker():
    utterances, people = meetings.parse_transcript("﻿Lena Fischer: I'll send it.\nOmar Haddad: ok")
    assert [u["speaker"] for u in utterances] == ["Lena Fischer", "Omar Haddad"]
