"""The presentation creator: a topic or a document -> one self-contained HTML file.

    gather ──► outline ──► write ×N (parallel, one per slide) ──► assemble ──► check ─┐
                                                                    ▲          │ ok / limit
                                                                    └─ revise ◄┘ problems
                                                                   ... ──► render ──► END

  gather    if a document or folder is named, passages are found with the M6 retrieval (inside
            the boundary for the "presentation" run, see assistant_workspaces) and labelled S1, S2...
  outline   the model plans the slides as JSON (layouts from the template, chart numbers only
            from the sources or the user's text).
  write     each slide is written in parallel. A slide whose writer fails for good falls back to
            its outline (marked on the slide); if more than half fail, the run fails.
  check     template rules + brand rules (code, not the model) and a short model critique;
  revise    the model fixes the problems; at most run_max_revisions rounds, then tidy_deck makes
            the fixes that need no judgement and the rest is reported.
  render    <data>/flows/artifacts/<run id>.html  (one file, opens in any browser; arrows to move,
            "n" for speaker notes)

The service restarting half-way is fine: finished slides are saved as they finish, and the run
continues with the ones that were not done (see engine.py).
"""
import json
import operator
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from assistant.repository import DataError
from assistant.runs.engine import MODEL_STEP_RETRY, BadStepOutput, RunDefinition, branch_rule, define, env
from assistant.runs.slides import check_deck, load_brand, render, resolve_template, tidy_deck


class DeckState(TypedDict, total=False):
    topic: str
    text: str                                       # material pasted by the user
    workspace: str
    path: str                                       # a document or folder inside the workspace
    template: str
    brand: str
    slide_count: int
    sources: list[dict]
    outline: dict
    written: Annotated[list[dict], operator.add]
    deck: dict
    missing: list[str]
    problems: list[str]
    revisions: int
    tidied: list[str]
    artifact: str


def _brand(run, state):
    return load_brand(state["brand"], run.settings.flows_dir / "brands")


def gather(state: DeckState, config) -> dict:
    run = env(config)
    sources = []
    if state.get("workspace"):
        from assistant.knowledge.retrieval import Retriever
        result = Retriever(run.ctx.knowledge, run.ctx.queue).search(
            state["topic"], assistant="presentation", top_k=8, path_prefix=state.get("path") or None)
        for n, h in enumerate(result.hits if result.answerable else [], 1):
            if h.workspace == state["workspace"]:
                sources.append({"label": f"S{n}", "path": h.path, "location": h.location, "text": h.text[:1200]})
        run.progress(f"found {len(sources)} passage(s) in your documents")
    return {"sources": sources, "revisions": 0}


OUTLINE = """\
Plan a presentation of about {count} slides on the topic, for the {template} template.
Allowed layouts: {layouts}. Template rules: {rules}.
Brand: at most {max_bullets} bullets per slide, at most {max_words} words per bullet, tone: {tone};
never use these words: {banned}.
Use facts only from the MATERIAL (cite its labels like "S2" in "sources") or general knowledge
that is safe to state. Chart numbers must come from the MATERIAL; without numbers, use no chart.
Each slide: {{"layout", "title", "bullets": [], "chart": {{"type": "bar|line|pie", "title", "labels": [],
"values": [], "unit": ""}} (chart slides only), "image": {{"subject"}} (image slides only),
"quote": {{"text", "by"}} (quote slides only), "notes": "speaker notes", "sources": []}}
{{"title": "...", "slides": [...]}}"""


def _material(state) -> str:
    parts = [f"[{s['label']}] {s['path']}, {s['location']}\n{s['text']}" for s in state.get("sources", [])]
    if state.get("text"):
        parts.append("[USER] material from the user:\n" + state["text"][:20000])
    return "\n\n".join(parts) or "(none: general knowledge only, no charts with invented numbers)"


def outline(state: DeckState, config) -> dict:
    run = env(config)
    template, brand = resolve_template(state["template"]), _brand(run, state)
    system = OUTLINE.format(count=state["slide_count"], template=template["name"], layouts=", ".join(template["layouts"]),
                            rules=json.dumps(template["rules"]), max_bullets=brand["max_bullets"],
                            max_words=brand["max_words_per_bullet"], tone=brand["tone"],
                            banned=", ".join(brand["banned_words"]) or "(none)")
    data = run.ask_json("presentation.outline", system, f"TOPIC: {state['topic']}\n\nMATERIAL:\n{_material(state)}")
    slides = data.get("slides")
    if not isinstance(slides, list) or not slides:
        raise BadStepOutput("the outline has no slides")
    slides = [s for s in slides if isinstance(s, dict)][: run.settings.presentation_max_slides]
    run.progress(f"outlined {len(slides)} slides")
    return {"outline": {"title": str(data.get("title") or state["topic"]), "slides": slides}}


def to_slides(state: DeckState) -> list[Send]:
    return [Send("write", {"n": n, "slide": s, "topic": state["topic"], "template": state["template"],
                           "brand": state["brand"], "material": _material(state)})
            for n, s in enumerate(state["outline"]["slides"])]


WRITE = """\
Write the final content of ONE slide from its outline. Keep the layout. Brand: at most {max_bullets}
bullets of at most {max_words} words, tone: {tone}, never: {banned}. Keep "sources" labels.
Add short speaker notes. Same JSON shape as the outline slide."""


def write(item: dict, config) -> dict:
    run = env(config)
    brand = load_brand(item["brand"], run.settings.flows_dir / "brands")
    system = WRITE.format(max_bullets=brand["max_bullets"], max_words=brand["max_words_per_bullet"],
                          tone=brand["tone"], banned=", ".join(brand["banned_words"]) or "(none)")
    for _ in range(2):
        try:
            data = run.ask_json("presentation.slide", system, f"TOPIC: {item['topic']}\nOUTLINE SLIDE:\n"
                                f"{json.dumps(item['slide'], ensure_ascii=False)}\n\nMATERIAL:\n{item['material'][:6000]}")
            if not data.get("title") and not data.get("bullets"):
                raise BadStepOutput("the slide is empty")
            run.progress(f"wrote slide {item['n'] + 1}", slide=item["n"] + 1)
            return {"written": [{"part": item["n"] + 1, "n": item["n"], "failed": False,
                                 "slide": {**item["slide"], **data}}]}
        except BadStepOutput as err:
            error = str(err)
    return {"written": [{"part": item["n"] + 1, "n": item["n"], "failed": True, "error": error}]}


def assemble(state: DeckState, config) -> dict:
    run = env(config)
    _, missing = branch_rule(state["written"], "slide", run.settings.run_min_branch_success)
    by_n = {w["n"]: w for w in state["written"]}
    slides = []
    for n, planned in enumerate(state["outline"]["slides"]):
        w = by_n.get(n)
        slides.append(w["slide"] if w and not w["failed"] else {**planned, "degraded": True})
    return {"deck": {"title": state["outline"]["title"], "slides": slides}, "missing": missing}


CRITIQUE = """\
Review this presentation for the brand and template rules listed, factual claims not backed by the
material, and slides that don't fit the topic. Rule problems found by code are listed too.
{"ok": true|false, "problems": ["slide 3: ..."]}"""

REVISE = """\
Fix the presentation so the problems disappear. Keep the same JSON shape: {"title", "slides": [...]}"""


def check(state: DeckState, config) -> dict:
    run = env(config)
    template, brand = resolve_template(state["template"]), _brand(run, state)
    problems = check_deck(state["deck"], template, brand)
    data = run.ask_json("presentation.check", CRITIQUE,
                        f"RULES: template {json.dumps(template['rules'])}; brand max {brand['max_bullets']} bullets, "
                        f"{brand['max_words_per_bullet']} words, banned {brand['banned_words']}\n"
                        f"CODE FOUND: {json.dumps(problems)}\n\nDECK:\n{json.dumps(state['deck'], ensure_ascii=False)}"
                        f"\n\nMATERIAL:\n{_material(state)[:8000]}")
    problems += [str(p) for p in data.get("problems") or [] if str(p).strip() and str(p) not in problems]
    run.progress("checked the deck" + (f": {len(problems)} problem(s)" if problems else ": fine"))
    return {"problems": problems}


def after_check(state: DeckState, config) -> str:
    if state.get("problems") and state.get("revisions", 0) < env(config).settings.run_max_revisions:
        return "revise"
    return "render"


def revise(state: DeckState, config) -> dict:
    run = env(config)
    data = run.ask_json("presentation.revise", REVISE, "PROBLEMS:\n- " + "\n- ".join(state["problems"]) +
                        f"\n\nDECK:\n{json.dumps(state['deck'], ensure_ascii=False)}")
    if not isinstance(data.get("slides"), list) or not data["slides"]:
        raise BadStepOutput("the revised deck has no slides")
    deck = {"title": str(data.get("title") or state["deck"]["title"]),
            "slides": [s for s in data["slides"] if isinstance(s, dict)]}
    return {"deck": deck, "revisions": state["revisions"] + 1}


def render_step(state: DeckState, config) -> dict:
    run = env(config)
    template, brand = resolve_template(state["template"]), _brand(run, state)
    deck, tidied = state["deck"], []
    if check_deck(deck, template, brand):
        deck, tidied = tidy_deck(deck, template, brand)
    page = render(deck, template, brand)
    folder = run.settings.flows_dir / "artifacts"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{run.run_id}.html"
    path.write_text(page, encoding="utf-8")
    run.progress(f"saved {path.name}")
    return {"deck": deck, "tidied": tidied, "artifact": str(path),
            "problems": check_deck(deck, template, brand) + [p for p in state.get("problems", [])
                                                             if not p.startswith("slide")]}


def build() -> StateGraph:
    g = StateGraph(DeckState)
    g.add_node("gather", gather)
    g.add_node("outline", outline, retry_policy=MODEL_STEP_RETRY)
    g.add_node("write", write)
    g.add_node("assemble", assemble)
    g.add_node("check", check, retry_policy=MODEL_STEP_RETRY)
    g.add_node("revise", revise, retry_policy=MODEL_STEP_RETRY)
    g.add_node("render", render_step)
    g.add_edge(START, "gather")
    g.add_edge("gather", "outline")
    g.add_conditional_edges("outline", to_slides, ["write"])
    g.add_edge("write", "assemble")
    g.add_edge("assemble", "check")
    g.add_conditional_edges("check", after_check, ["revise", "render"])
    g.add_edge("revise", "check")
    g.add_edge("render", END)
    return g


def prepare(data: dict, settings) -> tuple[dict, str]:
    topic = str(data.get("topic") or "").strip()
    if not topic:
        raise DataError("give the presentation a topic ('topic')")
    template = str(data.get("template") or "talk")
    resolve_template(template)                                   # 400 if unknown
    brand = str(data.get("brand") or settings.presentation_brand)
    load_brand(brand, settings.flows_dir / "brands")
    workspace, path = str(data.get("workspace") or ""), str(data.get("path") or "")
    if workspace:
        from assistant.boundary import Boundary
        Boundary(settings.workspaces, settings.include_hidden_files).resolve(workspace, path)   # inside the boundary
    count = int(data.get("slides") or 8)
    if not 3 <= count <= settings.presentation_max_slides:
        raise DataError(f"slides must be between 3 and {settings.presentation_max_slides}")
    state = {"topic": topic[:500], "text": str(data.get("text") or "")[:50000], "workspace": workspace, "path": path,
             "template": template, "brand": brand, "slide_count": count, "written": []}
    return state, f"Presentation: {topic[:80]}"


def result(state: dict) -> dict:
    deck = state.get("deck") or {}
    return {"title": deck.get("title"), "template": state.get("template"), "brand": state.get("brand"),
            "slides": [{"layout": s.get("layout"), "title": s.get("title"), "degraded": bool(s.get("degraded"))}
                       for s in deck.get("slides", [])],
            "artifact": state.get("artifact"), "sources": [{k: s[k] for k in ("label", "path", "location")}
                                                           for s in state.get("sources", [])],
            "partial": bool(state.get("missing")), "missing": state.get("missing", []),
            "tidied": state.get("tidied", []), "unresolved_problems": state.get("problems", []),
            "revisions": state.get("revisions", 0)}


define(RunDefinition("presentation", build, prepare, result,
                     "topic or document -> a self-contained HTML presentation in a template and brand"))
