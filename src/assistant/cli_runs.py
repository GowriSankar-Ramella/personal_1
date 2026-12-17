"""M7 commands: multi-step runs, commitments and memory.

    assistant run meeting notes.txt --title "Weekly" --held-on 2026-12-15
    assistant run presentation "Q3 results" --template report --brand northwind [--text-file data.md]
    assistant run email message.txt --say "yes to Tuesday"
    assistant runs list | show ID | steps ID | resume ID | cancel ID
    assistant runs replay ID [--step STEP] | branch ID --step STEP --change template=workshop | compare A B
    assistant commitments [--all] [--close ID]
    assistant memory list | overview | why ID | forget ID [--never-keep] | correct ID "text" | confirm ID | maintain

The CLI has no background worker: a run is started and then executed right here, in this window.
If it is interrupted (Ctrl+C, a crash), `assistant runs resume ID` continues from the last saved step.
"""
import json
from pathlib import Path


def add_parsers(sub) -> None:
    p_run = sub.add_parser("run", help="start a multi-step run: meeting, presentation or email")
    p_run.add_argument("kind", choices=["meeting", "presentation", "email"])
    p_run.add_argument("source", help="meeting/email: a text file ('-' = stdin); presentation: the topic")
    p_run.add_argument("--title")
    p_run.add_argument("--held-on", help="meeting date YYYY-MM-DD")
    p_run.add_argument("--template", help="presentation: base, talk, workshop or report")
    p_run.add_argument("--brand", help="presentation: default, northwind, or your own")
    p_run.add_argument("--slides", type=int)
    p_run.add_argument("--text-file", help="presentation: material to build it from")
    p_run.add_argument("--workspace", help="presentation: search the indexed documents of this workspace")
    p_run.add_argument("--path", default="", help="presentation: only documents under this path")
    p_run.add_argument("--say", help="email: what you want the reply to say")
    p_run.add_argument("--tone")
    p_run.add_argument("--model", help="use this model for the run")
    p_run.add_argument("--force", action="store_true", help="run again even if this input was already run")
    p_run.add_argument("--queue-only", action="store_true", help="only queue it (assistant serve runs it)")

    p_runs = sub.add_parser("runs", help="examine and control runs: list, show, steps, resume, replay ...")
    p_runs.add_argument("action", choices=["list", "show", "steps", "resume", "cancel", "replay", "branch", "compare"])
    p_runs.add_argument("ids", nargs="*")
    p_runs.add_argument("--step", help="replay/branch: the step id (from `runs steps`)")
    p_runs.add_argument("--change", action="append", default=[], metavar="KEY=JSON", help="branch: change the state")
    p_runs.add_argument("--real", action="store_true", help="replay/branch: not a dry run (may create tasks)")
    p_runs.add_argument("--kind")

    p_com = sub.add_parser("commitments", help="promises from meetings that are still open")
    p_com.add_argument("--all", action="store_true")
    p_com.add_argument("--owner")
    p_com.add_argument("--close", metavar="ID")
    p_com.add_argument("--drop", metavar="ID")
    p_com.add_argument("--trends", action="store_true", help="recurring topics, kept promises, slipping work")

    p_mem = sub.add_parser("memory", help="what the assistant remembers about you, and why")
    p_mem.add_argument("action", choices=["list", "overview", "why", "add", "forget", "correct", "confirm", "maintain"])
    p_mem.add_argument("args", nargs="*")
    p_mem.add_argument("--never-keep", action="store_true", help="forget: remove for good, never learn it again")
    p_mem.add_argument("--key", default="")
    p_mem.add_argument("--all", action="store_true", help="list: also superseded / expired ones")


def _read(source: str) -> str:
    import sys
    return sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8-sig")


def _execute(ctx, run_id: str) -> dict:
    ctx.worker.run_until_idle(kinds={"run.execute"})
    return ctx.runs.get(run_id)


def _show(run: dict) -> None:
    print(f"run {run['id']}  {run['kind']}  {run['status']}  {run['title']}  ${run['cost_usd']:.4f}")
    if run.get("error"):
        print(f"  {run['error']}")
    result = run.get("result") or {}
    if run["kind"] == "meeting" and result:
        print(f"  {result.get('summary', '')}")
        for a in result.get("actions", []):
            src = a["sources"][0] if a.get("sources") else {}
            print(f"  - {a['task']}  [{a['owner']}]  due {a.get('due') or a.get('due_text') or 'no date'}"
                  f"  ({src.get('speaker')}, {src.get('utterance')})"
                  + "".join(f"\n      {c}" for c in a.get("changes", [])))
        print(f"  tasks for you: {result.get('tasks_created')}  closed earlier: {len(result.get('closed_earlier', []))}"
              + ("  (dry run)" if result.get("dry_run") else ""))
    elif run["kind"] == "presentation" and result:
        print(f"  {len(result.get('slides', []))} slides -> {result.get('artifact')}")
        for p in result.get("unresolved_problems", []):
            print(f"  ! {p}")
    elif run["kind"] == "email" and result:
        for f in result.get("flags", []):
            print(f"  ! [{f['severity']}] {f['message']}")
        draft = result.get("draft") or {}
        print(f"\nSubject: {draft.get('subject')}\n\n{draft.get('body')}\n\n({result.get('note')})")
    if result.get("partial"):
        print(f"  PARTIAL: {result.get('missing')}")


def cmd_run(ctx, args) -> int:
    kind = args.kind
    if kind == "meeting":
        data = {"transcript": _read(args.source), "title": args.title, "held_on": args.held_on}
    elif kind == "email":
        data = {"message": _read(args.source), "instructions": args.say, "tone": args.tone}
    else:
        data = {"topic": args.source, "template": args.template, "brand": args.brand, "slides": args.slides,
                "text": Path(args.text_file).read_text(encoding="utf-8-sig") if args.text_file else None,
                "workspace": args.workspace, "path": args.path}
    data = {k: v for k, v in data.items() if v not in (None, "")}
    out = ctx.runs.start(kind, data, force=args.force, options={"model": args.model} if args.model else {})
    run = out["run"]
    if out["duplicate"]:
        print(out["message"])
        _show(run)
        return 0
    print(f"run {run['id']} queued")
    if args.queue_only:
        return 0
    run = _execute(ctx, run["id"])
    _show(run)
    return 0 if run["status"] == "done" else 1


def _change(text: str):
    key, _, value = text.partition("=")
    try:
        return key, json.loads(value)
    except json.JSONDecodeError:
        return key, value


def cmd_runs(ctx, args) -> int:
    ids = args.ids
    need = {"show": 1, "steps": 1, "resume": 1, "cancel": 1, "replay": 1, "branch": 1, "compare": 2}.get(args.action, 0)
    if len(ids) < need:
        raise ValueError(f"runs {args.action} needs {need} run id(s)")
    if args.action == "list":
        for r in ctx.runs.list(args.kind):
            print(f"{r['id']}  {r['kind']:<12} {r['status']:<9} ${r['cost_usd']:.4f}  {r['title']}"
                  + (f"  (from {r['parent_run_id']})" if r["parent_run_id"] else ""))
    elif args.action == "show":
        _show(ctx.runs.get(ids[0]))
    elif args.action == "steps":
        for s in ctx.runs.steps(ids[0]):
            print(f"#{s['n']:<3} {s['step_id']}  ran {','.join(s['ran'])}  -> next {','.join(s['next']) or 'END'}"
                  f"  changed {', '.join(s['changed'])}")
    elif args.action == "cancel":
        print(ctx.runs.cancel(ids[0])["status"])
    elif args.action == "compare":
        report = ctx.runs.compare(ids[0], ids[1])
        print(f"{report['differences']} part(s) differ")
        for row in report["parts"]:
            if not row["same"]:
                print(f"\n== {row['part']}\n  A: {json.dumps(row['a'], default=str)[:300]}\n"
                      f"  B: {json.dumps(row['b'], default=str)[:300]}")
    else:
        options = {"dry_run": False} if args.real else {}
        if args.action == "resume":
            run = ctx.runs.resume(ids[0])
        elif args.action == "replay":
            run = ctx.runs.replay(ids[0], args.step, options)
        else:
            if not args.step or not args.change:
                raise ValueError("runs branch ID --step STEP --change KEY=VALUE")
            run = ctx.runs.branch(ids[0], args.step, dict(_change(c) for c in args.change), options)
        print(f"run {run['id']} queued")
        run = _execute(ctx, run["id"])
        _show(run)
        return 0 if run["status"] == "done" else 1
    return 0


def cmd_commitments(ctx, args) -> int:
    from assistant.runs import meeting
    if args.close or args.drop:
        c = meeting.close_commitment(ctx, args.close or args.drop, status="done" if args.close else "dropped")
        print(f"{c['id']}: {c['status']} ({c['text']})")
        return 0
    if args.trends:
        with ctx.unit_of_work() as svc:
            meeting.sync_commitments(svc)
            t = meeting.meeting_trends(svc.store.session)
        print(f"{t['meetings']} meeting(s)")
        for r in t["recurring_topics"]:
            print(f"  topic '{r['topic']}' in {r['meetings']} meetings")
        for name, p in t["people"].items():
            print(f"  {name}: {p['made']} promised, {p['done']} done, {p['open']} open, {p['overdue']} overdue")
        for s in t["slipping"]:
            print(f"  slipping: {s['text']} [{s['owner']}] {s['why']}")
        return 0
    for c in meeting.list_commitments(ctx, None if args.all else "open", args.owner):
        src = c["sources"][0] if c["sources"] else {}
        print(f"{c['id']}  {c['status']:<7} {c['owner']:<16} {c['text']}  due "
              f"{c['due'].date() if c['due'] else (c['due_text'] or 'no date')}  ({src.get('speaker')}: "
              f"\"{src.get('quote', '')[:60]}\")")
    return 0


def cmd_memory(ctx, args) -> int:
    mem, a = ctx.memory, args.args
    if args.action == "list":
        for m in mem.list(include_hidden=args.all):
            print(f"{m['id']}  {m['confidence']:.2f}  {m['status']:<10} {m['content']}"
                  + (f"  [{m['key']}]" if m["key"] else ""))
    elif args.action == "add":
        out = mem.remember(" ".join(a), key=args.key)
        print(f"{out['action']}: {out['memory']['content']} ({out['memory']['id']})")
    elif args.action == "overview":
        print(json.dumps(mem.overview(), indent=2, default=str))
    elif args.action == "maintain":
        print(json.dumps(mem.maintain(), indent=2, default=str))
    else:
        if not a:
            raise ValueError(f"memory {args.action} needs a memory id")
        if args.action == "why":
            print(mem.explain(a[0])["explanation"])
        elif args.action == "forget":
            print(mem.forget(a[0], never_keep=args.never_keep)["message"])
        elif args.action == "confirm":
            print(f"confirmed: {mem.confirm(a[0])['content']}")
        elif args.action == "correct":
            print(f"corrected: {mem.correct(a[0], ' '.join(a[1:]))['content']}")
    return 0


def dispatch(ctx, args) -> int:
    try:
        return {"run": cmd_run, "runs": cmd_runs, "commitments": cmd_commitments, "memory": cmd_memory}[
            args.command](ctx, args)
    finally:
        ctx.runs.close()
        ctx.knowledge.close()
