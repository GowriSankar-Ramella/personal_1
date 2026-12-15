"""M5 demonstration: Diego's month with the assistants, in a throw-away folder.

    python scripts/demo_m5.py

Uses FAKE models (scripted answers, no key, no network, no cost) so the demo
is repeatable and shows the failure cases on purpose. With a real key in .env,
`assistant serve` and `assistant chat` run the same code against Claude.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
root = Path(tempfile.mkdtemp(prefix="da-demo-m5-"))
TOKEN = "demo-token-0123456789abcdef"
os.environ.update({"DA_DATA_DIR": str(root / "data"), "DA_API_TOKEN": TOKEN,
                   "DA_ANTHROPIC_API_KEY": "sk-ant-demo-not-a-real-key-123456"})
(root / "data").mkdir()
(root / "data" / "config.json").write_text(json.dumps({
    "default_model": "demo-sonnet", "llm_fallback_models": ["demo-haiku"], "llm_retry_wait_seconds": 0.01,
    "assistant_styles": {"*": "Diego prefers short answers."}}))
os.chdir(root)

from fastapi.testclient import TestClient             # noqa: E402
from langchain_core.messages import ToolMessage        # noqa: E402

from assistant.api.app import create_app              # noqa: E402
from assistant.config import init_settings             # noqa: E402
from assistant.llm.catalog import ModelInfo            # noqa: E402
from assistant.llm.errors import ProviderError         # noqa: E402
from assistant.llm.fake import FakeProvider, tool_call  # noqa: E402
from assistant.services import AppContext              # noqa: E402

fake = FakeProvider("demo")
app = create_app(init_settings(env_file=None), background=False, providers={"demo": fake})
ctx = app.state.ctx
for info in (ModelInfo("demo-opus", "demo", "Demo Opus", 4.0, 20.0, 3),
             ModelInfo("demo-sonnet", "demo", "Demo Sonnet", 2.0, 10.0, 2),
             ModelInfo("demo-haiku", "demo", "Demo Haiku", 0.10, 0.50, 1)):
    ctx.gateway.catalog.add(info)
api = TestClient(app, base_url="http://127.0.0.1")
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def chat(assistant, message, conversation=None):
    r = api.post(f"/api/v2/assistants/{assistant}/chat", headers=AUTH,
                 json={"message": message, "conversation_id": conversation})
    return r.json() if r.status_code == 200 else {"error": r.json()["error"], "status": r.status_code}


def tool_output(messages) -> str:
    return [m for m in messages if isinstance(m, ToolMessage)][-1].content


with ctx.unit_of_work() as svc:
    for title in ("Draft the report", "Send the report to Ana", "Review report numbers"):
        svc.tasks.create(title)

print("1) 'Mark the report done': three tasks match, so nothing is guessed")
fake.script("demo-sonnet", tool_call("complete_task", task="report"),
            lambda m: "Which one? " + ", ".join(o["title"] for o in json.loads(tool_output(m))["options"]))
reply = chat("tasks", "mark the report done")
print(f"   assistant: {reply['reply']}\n   changes made: {reply['actions']}")
conversation = reply["conversation_id"]
fake.script("demo-sonnet", tool_call("complete_task", task="Send the report to Ana"), "Done.")
reply = chat("tasks", "the one to Ana. Actually no, wait - yes, that one.", conversation)
print(f"   assistant: {reply['reply']}  changes made: {[a['action'] for a in reply['actions']]}")
print(f"   style setting reached the model: {'short answers' in fake.calls[-1][1][0].content}")

print("\n2) 'Remember: never schedule on Fridays' - told to one assistant, known by all")
fake.script("demo-sonnet", tool_call("remember", fact="Never schedule meetings on Fridays"), "Noted.")
chat("personal", "remember never schedule on Fridays")
fake.script("demo-sonnet", "Friday is blocked for you. Thursday 15:00 instead?")
print(f"   calendar assistant: {chat('calendar', 'book a call with Ana on Friday')['reply']}")
print(f"   memory in the calendar assistant's prompt: {'Never schedule' in fake.calls[-1][1][0].content}")

print("\n3) The provider misbehaves: slow, odd output, rate limit, out of credit")
fake.script("demo-sonnet", ProviderError("timeout", "took over 60 s"), "",                  # slow, then empty
            ProviderError("rate_limited", "429"))                                         # then rate limited
reply = chat("general", "what's a good name for a cat?")
print(f"   answered by {reply['model']} because: {reply['reason']}")
fake.script("demo-sonnet", *[ProviderError("credit_exhausted", "credit balance is too low")])
fake.script("demo-haiku", *[ProviderError("credit_exhausted", "credit balance is too low")])
reply = chat("general", "and a dog?")
print(f"   all failed -> HTTP {reply['status']} {reply['error']['code']}: {reply['error']['message'][:110]}...")

print("\n4) Offline: yesterday's conversation is still readable; after a restart Diego continues it")
fake.script("demo-sonnet", *[ProviderError("connection")] * 3)
fake.script("demo-haiku", *[ProviderError("connection")] * 3)
reply = chat("tasks", "anything else today?", conversation)
print(f"   asking now: {reply['error']['message'][:60]}... hint: {'offline' in reply['error']['message']}")
messages = api.get(f"/api/v2/conversations/{conversation}/messages", headers=AUTH).json()
print(f"   but the conversation reads fine offline: {len(messages)} messages, last: {messages[-1]['content']!r}")
restarted = AppContext(ctx.settings_manager, ctx.engine, providers={"demo": fake})        # "after a restart"
restarted.chat.send("tasks", "back online. what did I finish?", conversation_id=conversation)
print(f"   after restart the model saw {len(fake.calls[-1][1]) - 1} earlier messages of the conversation")

print("\n5) Changing the default model is checked")
r = api.put("/api/v2/llm/default", headers=AUTH, json={"model": "demo-opus"})
print(f"   to a bigger model -> {r.status_code} {r.json()['error']['code']}: {r.json()['error']['details']['warnings'][0]}")
r = api.put("/api/v2/llm/default", headers=AUTH, json={"model": "gpt-unknown"})
print(f"   to an unknown model -> {r.status_code} {r.json()['error']['message']}")

print("\n6) A teammate rewrote the prompts: every answer records its prompt version")
versions = {a["name"]: a["prompt_version"] for a in api.get("/api/v2/assistants", headers=AUTH).json()}
print(f"   current versions: {versions}; compare cost/failures per version in /llm/usage, quality with `assistant eval`")

print("\n7) End of month: what did it cost, and why do simple questions cost something?")
usage = api.get("/api/v2/llm/usage", headers=AUTH).json()
print(f"   total ${usage['total_cost_usd']:.6f} for {usage['totals']['calls']} calls ({usage['totals']['failed']} failed attempts)")
for g in usage["by_assistant"]:
    print(f"   {g['key']:<9} ${g['cost_usd']:.6f}, avg {g['avg_input_tokens']} tokens SENT per call")
call = api.get("/api/v2/llm/calls?limit=1", headers=AUTH).json()["items"][0]
print(f"   one simple question's context: {call['meta']['context']}")
print(f"\nData folder: {root / 'data'}")
