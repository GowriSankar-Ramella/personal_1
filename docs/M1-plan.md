# M1 Plan: Foundation

## Goal
Lay solid ground for later milestones:
- settings from several sources, with hot reload for the safe ones
- a data folder the user chooses
- safe logging
- one observability system
- domain models that can change over time
- tests

## Decisions
- **Settings priority** (lowest to highest): defaults < `config.json` < `.env` < `DA_*` env vars < `--set`. The more temporary and deliberate a source is, the more it wins.
- **Hot-reloadable:** `log_level`, `retention_days`, `default_model`, `timezone`.
  **Restart required:** `data_dir`, `seed_dir`, `host`, `port`, the API key and the API token. Changing these mid-run would leave open files and connections pointing at old values.
- **Data folder:** `%LOCALAPPDATA%\DesktopAssistant`, or `DA_DATA_DIR`. Everything inside it is relative, so the folder can be moved.
- **Runs:** a run is one unit of work. Each run has a unique id and one JSONL file at `runs/<date>/`.
- **Secrets:** they live only in `.env`. They are held as `SecretStr` and redacted from logs, run files and error messages.
- **Schema versions:** each record has a `schema_version`, and older versions are upgraded when loaded.
- **Datetimes:** always timezone-aware.

## Risks
- A secret leaking into git, logs, run files or error messages.
- Confusion about which setting source won.
- Hot-reloading a setting that isn't safe to change while running.
- Windows paths with spaces or accents, or a data folder on a disconnected drive.
- Run files growing without limit. Retention arrives in M2.

## Assumptions
- One user, and one assistant process at a time.
- Cost is unknown until M5. The `cost_usd` field exists but is empty until then.
- The seed data lives outside the repo, at `seed_dir`.

## Unclear in the brief
See `gap-log.md`, items 1–6.

## Done when
- [x] A fresh clone plus the README steps gives a passing test suite.
- [x] A typo in a setting's name or value gives a message that names it, and a suggestion for name typos.
- [x] Editing `config.json` changes the log level without a restart, and restart-only settings are reported.
- [x] A test proves that no secret appears in logs, the console or run files.
- [x] A note saved in the release 1 format still opens.
