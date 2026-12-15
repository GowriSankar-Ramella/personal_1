# M1 Design note

| Requirement | Where | How |
|---|---|---|
| Reproducible setup and a secrets policy | `README.md`, `requirements.txt`, `pyproject.toml`, `.gitignore`, `.env.example` | Exact versions are pinned. `.env`, data and seed data are git-ignored. |
| Settings from several sources, with a clear order | `config.py: Settings.settings_customise_sources` | The tuple order is the priority. `data_dir` is read first by `_DataDirOnly`, so we know where `config.json` is. |
| Clear error for a wrong setting | `config.py: _explain`, `_check_config_file` | Names the setting, shows the value (hidden for secrets), suggests the closest valid name, and lists where to look. |
| Change settings without a restart | `config.py: SettingsManager`, `RELOADABLE` | Compares the file's modification time and size on every read. Only safe settings are applied; others go to `pending_restart`. Invalid edits are ignored. Listeners (for example, the log level) are notified. |
| User-chosen data location | `DA_DATA_DIR`, `ensure_data_dirs` | All paths are derived from `data_dir`. A clear error is shown if the folder can't be used. |
| Logging without sensitive data | `logging_setup.py`, `redaction.py` | One filter on every handler redacts known secret values and key-like patterns, including in tracebacks. Logging's own error printing is turned off. |
| Observability system | `observability.py: obs` | One global `Observer`. `obs.run()` creates a run id and one JSONL file. `obs.step()` times work. `obs.record()` writes `ts`, `status`, `duration_ms`, `cost_usd` and redacted details. It never raises. A `ContextVar` keeps concurrent runs separate (needed in M3/M4). |
| Shared terms, and models that change over time | `domain.py` | Pydantic models for Note, Task, Event and Message. Every record has a `schema_version`, and `load_record` applies the `UPGRADES` steps. Times must be timezone-aware. |
| Tests | `tests/` | 41 tests, offline. `conftest.py` isolates the environment variables, working directory and data folder for each test. |
| Stretch: per-run overrides | `--set KEY=VALUE` | |
| Stretch: logs for people and tools | Readable console, JSON file | |
| Stretch: logs easy to find | `assistant where` | |

**Why pydantic-settings rather than hand-written parsing:** type conversion, range checks and `SecretStr` come built in. Our own code only decides the order and the wording of errors.

**Why one file per run:** the brief asks that everything done in one run can be found together. With one file per run, that's a single file to open, and no database is needed for observability.
