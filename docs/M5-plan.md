# M5 Plan: The model gateway and the first assistants

## Goal
Every model call goes through one place. That place:
- picks the model and records why;
- survives a slow, broken, rate-limited or out-of-credit provider;
- records what each call cost.

On top of it sit four assistants: a general chatbot, a personal assistant, a calendar assistant and a task assistant. They change data only through the M3 services.

## Decisions
- **One gateway** (`src/assistant/llm/gateway.py`). Nothing else creates a provider client.
  - LangChain and LangGraph see it as an ordinary chat model (`GatewayChatModel`), so the agent loop uses it without knowing about retries.
  - The SDK's own retries are off (`max_retries=0`). The gateway retries with the user's settings and records each attempt.
- **Keys** are read only from `.env` or the environment, as `SecretStr`.
  - Providers report only *whether* they are configured.
  - Everything recorded passes through `redact()`, so a key echoed in a provider's error message is masked too.
- **The model catalog is data**: the `llm_models` table, seeded with Claude Opus, Sonnet and Haiku 5.5 and their list prices. Models can be added and prices changed through the API.
- **Which model, and why.** The candidates are tried in this order:
  1. the model asked for in the request;
  2. the model set for this assistant (`assistant_models`);
  3. `default_model` (Sonnet 5.5);
  4. the fallbacks in `llm_fallback_models` (Haiku 5.5).

  A model that can't be used (not in the catalog, disabled, provider has no key) is skipped, with the reason.
- **Retry and fallback are settings**, not code:
  - `llm_max_retries`;
  - `llm_retry_wait_seconds` (the wait doubles each time; a provider's `retry-after` is respected);
  - `llm_timeout_seconds`;
  - `llm_retry_on` and `llm_fallback_on`: which kinds of failure are retried and which move on to the next model;
  - `llm_fallback_models`: the order of alternatives.
- **Failures are put into a few kinds:**
  - timeout, rate_limited, overloaded, server_error, connection;
  - credit_exhausted, auth, model_not_found;
  - invalid_request, bad_output (an empty answer or an invalid tool call), unknown.
- **Three distinct errors** for callers:
  - `LLMExhaustedError` (503 `llm_unavailable`, with every attempt listed and an "offline?" hint);
  - `LLMRequestError` (502, a failure retrying won't fix);
  - `MissingApiKeyError` (503 `llm_not_configured`).
- **Changing a model is checked.** This applies to the default, the per-assistant models and the fallbacks.
  - Unknown, disabled or unreachable models are refused (422 `model_unavailable`).
  - A model of a higher tier, or one at least 1.5× the price, needs `confirm=true` (409 `confirmation_needed`, with the warnings).
  - The generic settings endpoint can't change models, so the check can't be skipped.
- **Every attempt is recorded** in `llm_calls`, in its own transaction, so failed attempts are kept even when the request fails. Each row holds:
  - the input and output (redacted, capped), tokens, cost and duration;
  - status, error kind, reason, assistant, conversation, prompt version and run id;
  - what the context contained.

  Each call also gets an `llm.call` entry in the run file and a message on the feed (topic `llm`). `GET /llm/usage` gives the total cost, broken down by model, assistant, day and prompt version.
- **Assistants** run on one LangGraph loop (model → tools → model), with a step limit (`llm_max_steps`).
  - Tools call the services with actor `agent:<name>`.
  - Tools that change data accept an id or a title. A title matching several records returns the options and changes nothing.
  - Memories are shared by all assistants and go into every system prompt.
  - The answer style is a setting per assistant (`assistant_styles`; `"*"` means all).
- **Conversations are saved**:
  - The user's message is saved before the model is called.
  - The context is: system prompt + summary + the last `llm_context_messages` messages.
  - Older messages are folded into a summary by a background job (`conversation.summarize`).
  - Reading a conversation never needs a model.
- **Streaming** uses the M4 Server-Sent Events helper.
  - Each piece is now produced in a worker thread.
  - Falling back is allowed only before the first piece is shown.
  - Stopping ends the provider's stream and saves what was shown, marked as stopped. The tokens of a stopped answer are estimated and marked as estimates.
- **Prompts are versioned**: a hash of each prompt is recorded on every call and every answer. `assistant eval` runs fixed cases in a scratch database and logs the pass rate and cost per prompt version.

## Risks
- **Real-model behaviour can't be covered by offline tests.** The tests prove the plumbing with scripted fakes. `assistant eval` with a real key checks behaviour.
- **Prices change.** They are data, and `PATCH /llm/models/{id}` changes them. Tiered and cached pricing are not modelled (gap log).
- **A tool may have changed data before a later model call fails.** Each change is saved when its tool finishes, and the actions are listed. The history (M2) can undo it.

## Done when
- [x] Every model call goes through the gateway; keys only from env or `.env`, never stored, logged or returned.
- [x] Add and update models; list providers and their models with prices.
- [x] A default model the user can change, checked (stop if unavailable; warn if stronger or dearer).
- [x] Automatic fallback on failure or timeout; retries, waits, triggers and order are settings.
- [x] A distinct error when everything is used up, saying what was tried.
- [x] Every attempt recorded with tokens and cost, including failures and fallbacks; one total-cost view.
- [x] General, personal, calendar and task assistants; changes through the services.
- [x] Offline tests: retry and fallback, exhausted error, default-change checks, cost and total, keys never in responses or logs.
- [x] Stretch: style per assistant; which model handled a request and why.
