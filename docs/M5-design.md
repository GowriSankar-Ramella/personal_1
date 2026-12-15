# M5 Design note: The model gateway and the assistants

## The pieces

```
 API / CLI / jobs
       │
 ChatService (agents/chat.py) ── saves messages, builds context, runs the graph
       │
 LangGraph loop:  model ──tool calls?──► ToolNode (agents/tools.py) ──► services (M3)
       │                ◄──── tool results ────┘
 GatewayChatModel  ──►  Gateway (llm/gateway.py)
                           ├─ candidates + reasons (request → assistant → default → fallbacks)
                           ├─ unavailable? skip (catalog, enabled, provider key)
                           ├─ call → classify failure (llm/errors.py) → retry / fall back / stop
                           ├─ record attempt → llm_calls + run file + feed "llm"
                           └─ providers (llm/providers.py): anthropic | fake (tests, demo)
```

The gateway is the only code that turns a model id into a client. Everything above it, including LangGraph, sees a normal LangChain chat model.

## Decisions and why

**Retries live in the gateway, not the SDK.** The Anthropic SDK can retry by itself, but then we couldn't record each attempt, use the user's settings, or move to another model. So the SDK gets `max_retries=0`. One loop does everything:

```
for each candidate model (with its reason):
    skip it if it can't be used (and remember why)
    try up to 1 + llm_max_retries times:
        ok                         -> record, return
        kind in llm_retry_on       -> wait (doubling, at least retry-after), try again
        kind in llm_fallback_on    -> next model ("used because X failed (kind)")
        otherwise                  -> LLMRequestError now
nothing left -> LLMExhaustedError(all attempts)
```

**A few failure kinds, not SDK classes.** Settings name failures in plain words (`rate_limited`, `credit_exhausted`), so they survive an SDK upgrade or a second provider. `classify()` is the only place that knows the SDK's exception classes. Credit problems are recognised from the 402 status code or the error message, because the API has reported them in more than one way.

**"Odd output" is a failure.** An empty answer, or a tool call whose arguments aren't valid JSON, is `bad_output`. It is retried and falls back like a rate limit, instead of reaching the user as nonsense.

**Streaming falls back only before the first piece.** Once text is on the screen, switching silently to another model would splice two answers together. So the stream ends with `LLMStreamBroken`, and the partial answer is kept and labelled.

**Stopping really stops.** LangGraph runs the model node in its own thread, so closing our end of the stream isn't enough. A stop switch (`threading.Event`) is checked after every piece, and the provider's HTTP stream is closed. The attempt is recorded as `stopped`, with *estimated* tokens marked `estimated=true`, because the provider still bills for what it produced.

**Every attempt is recorded in its own transaction.** A failed request rolls back its own work, but the record of what was tried and what it cost must survive. The input and output are redacted and capped at 20,000 characters.

**Model changes are checked in one place** (`Gateway.check_change`). The default, the per-assistant models and the fallbacks all use it, and the generic `PATCH /settings` refuses those keys. "Notably stronger or more expensive" means a higher tier (small < medium < large) or at least 1.5× the input or output price. The change is written to `config.json`. If a `DA_DEFAULT_MODEL` in `.env` or the environment would hide it, the change is reported as not applied, instead of seeming to work.

**Ambiguity is handled by the tools, not just the prompt.** The prompt tells the model to ask when something is unclear. The tools *enforce* it: `complete_task("the report")` with three matches returns `{"ambiguous": true, "options": [...]}` and changes nothing. So even a model that tries to guess can't act on the wrong record.

**Memories are shared; tools are not.** Every assistant gets the `remember` tool and sees every memory in its system prompt. So "never schedule on Fridays", told to any assistant, reaches the calendar assistant. Each assistant gets only the tools for its job: the general chatbot can't touch tasks.

**Context: summary + recent messages.** Sending the whole conversation every time makes later questions cost more and more (this is Diego's end-of-month question). Each call sends:
- the system prompt;
- the conversation's summary;
- the newest `llm_context_messages` messages (20 by default).

When older messages stop fitting, a `conversation.summarize` job folds them into the summary through the gateway (assistant `summarizer`), so its cost is recorded too.

Each call records what its context contained (number of history messages, memories, tools, system prompt size), and `/llm/usage` shows the average tokens sent per answered call. The answer to "why do simple questions cost a lot?" is therefore in the data:
- the system prompt, memories, tool descriptions and history go with every question;
- the model's thinking is billed as output.

**Offline and restarts.** The user's message is saved before any model call. Conversations are read from SQLite. A restart loses nothing, because the context is rebuilt from the database on every turn. Offline, asking fails with an "offline" hint, but reading works.

**Prompt versions and the eval.** A prompt's version is the first 8 hex characters of its hash. It is recorded on every call and answer, so `/llm/usage` can split cost and failures by version. Quality needs real answers, so `assistant eval`:
- runs `agents/eval_cases.json` against the configured models;
- uses a scratch database that copies the user's settings and model catalog;
- records the cost under `eval:<assistant>`;
- appends the results, with prompt versions, to `<data_dir>/evals.jsonl`.

Comparing two lines of that file answers "better or worse?".

## Data

| Table | What | Kept |
|---|---|---|
| `llm_models` | id, provider, label, $/M input, $/M output, tier, context window, enabled | always |
| `llm_calls` | one row per attempt (see above) | `retention_days` |
| `conversations` +`assistant`, `summary`, `summary_upto` | | as before (M2 rules) |
| `messages` +`meta` | model, models, reason, cost, actions, prompt_version, context, stopped | as before |

Migration `0005_llm_gateway` adds all of these. New columns have defaults, so existing conversations open unchanged; downgrading drops them.

## Diego's scenario

| Situation | What happens |
|---|---|
| Prefers short answers | `assistant_styles: {"*": "short answers"}` goes into every system prompt |
| "The report" matches three things | the tool returns the three options and changes nothing; the assistant asks |
| Vague requests, changes his mind | the prompt asks one question when unclear; the latest instruction wins; every change is listed in `actions` and can be undone through history |
| "Remember never schedule on Fridays" | saved as a memory (source: the conversation) and shown to every assistant |
| Provider slow / odd output / rate limit / out of credit | timeout, bad_output and rate_limited retry, then fall back; credit_exhausted falls back at once; the answer says which model answered and why |
| Offline, wants yesterday's conversation | `GET /conversations/{id}/messages` reads SQLite; asking gives 503 with an offline hint |
| Continues after a restart | `conversation_id`; the context is rebuilt from the database |
| Teammate rewrote the prompts | prompt versions in every record; `/llm/usage` by version; `assistant eval` pass rate and cost per version |
| End-of-month cost | `/llm/usage` (or `assistant usage`): total, by model, assistant, day; avg tokens sent; each call's context |
