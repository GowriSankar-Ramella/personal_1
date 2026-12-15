# Assumption and gap log

| # | Milestone | Gap in the brief | Decision | Why |
|---|-----------|------------------|----------|-----|
| 1 | M1 | What counts as "sensitive" | API key, API token, and anything matching key, token, password or secret patterns. Also any value whose field name contains key, token, password, secret or authorization. | These are what a person like Tomas could misuse. User content is also kept short in run records (200 characters at most). |
| 2 | M1 | How "a tool of her own" changes settings | It edits `config.json`, directly or with `assistant config-set`. M3 adds an API for this. | A file is the simplest interface any tool can use, and there is no API yet in M1. |
| 3 | M1 | Must the API key exist for every command? | No. It is checked when an AI feature needs it (`require_api_key`), and `assistant check` warns if it is missing. | Tests and non-AI features must work without a key. The server start-up in M3/M5 will require it. |
| 4 | M1 | What a "run" is | One unit of work: a CLI command, and later an API request, a job or an agent run. | This keeps "everything done in one run" small enough to read. |
| 5 | M1 | Which settings may change while running | The four listed in the README. Everything else needs a restart. | Changing paths, ports or credentials mid-run would leave open resources using the old values. |
| 6 | M1 | Time zone for run folders and timestamps | UTC. | There are no gaps or repeats at clock changes, and records are comparable across machines and trips. |
| 7 | M1 | Where the seed data lives | Not in git. Found through `seed_dir`, which defaults to the path on the main development machine. Tests use the made-up `tests/fixtures/mini-seed/`. | The seed data contains values that look like keys, and the brief says to treat them as real. |
| 8 | M1 | Settings typos in plain environment variables | Typos in `.env` and `config.json` are caught. A mistyped variable set in the shell (for example, `DA_LOG_LEVLE`) is ignored. | Plenty of other `DA_*` variables could exist in a shell, and the README lists the exact names. |
| 9 | All | The M9 scenario is cut off, and M10 is missing | M10 is out of scope. M9 will be worked from its deliverables list. | Agreed with the course owner. |
