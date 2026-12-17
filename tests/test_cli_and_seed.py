import json

import pytest

from assistant.cli import main
from assistant.config import DEFAULT_SEED_DIR, SettingsError, load_settings
from assistant.domain import Note
from tests.conftest import MINI_SEED


def apply_profile(data_dir, settings: dict):
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.json").write_text(json.dumps(settings), encoding="utf-8")


# ---- CLI ------------------------------------------------------------------

def test_cli_typo_gives_message_not_traceback(capsys):
    code = main(["--set", "log_level=verbose", "check"])
    err = capsys.readouterr().err
    assert code == 2
    assert "log_level" in err and "Traceback" not in err


def test_cli_where_shows_folders_and_records_a_run(isolated, capsys):
    assert main(["where"]) == 0
    out = capsys.readouterr().out
    assert str(isolated) in out and "assistant.log" in out
    run_files = list((isolated / "runs").glob("*/*_cli.where_*.jsonl"))
    assert len(run_files) == 1


def test_cli_config_set_writes_config_file(isolated):
    assert main(["config-set", "retention_days", "30"]) == 0
    assert json.loads((isolated / "config.json").read_text(encoding="utf-8")) == {"retention_days": "30"}
    assert load_settings(env_file=None).retention_days == 30


# ---- seed-style settings profiles (made-up copy in tests/fixtures) ----------

PROFILES = json.loads((MINI_SEED / "profile" / "settings-profiles.json").read_text(encoding="utf-8"))["profiles"]


@pytest.mark.parametrize("profile", [p for p in PROFILES if p["name"] != "priya-typo"], ids=lambda p: p["name"])
def test_valid_profiles_load(isolated, profile):
    apply_profile(isolated, profile["settings"])
    s = load_settings(env_file=None)
    assert s.timezone == profile["settings"]["timezone"]


def test_typo_profile_explains_every_problem(isolated):
    typo = next(p for p in PROFILES if p["name"] == "priya-typo")
    apply_profile(isolated, typo["settings"])
    with pytest.raises(SettingsError) as err:
        load_settings(env_file=None)
    message = str(err.value)
    assert "Did you mean 'log_level'" in message
    assert "not a known time zone" in message


# ---- the real seed data: runs only where it exists ---------------------------

REAL_SEED = DEFAULT_SEED_DIR


@pytest.mark.skipif(not REAL_SEED.exists(), reason="real seed data not on this machine")
def test_real_seed_profile_and_snippets_are_readable():
    for name in ("profile.json", "settings-profiles.json"):
        json.loads((REAL_SEED / "profile" / name).read_text(encoding="utf-8"))
    for line in (REAL_SEED / "samples" / "text-snippets-mixed.txt").read_text(encoding="utf-8").splitlines():
        assert Note.model_validate_json(Note(title="s", body=line).model_dump_json()).body == line


def test_jobs_command_lists_and_retries(isolated, capsys):
    from assistant.cli import main
    assert main(["jobs"]) == 0
    assert "No jobs." in capsys.readouterr().out
    assert main(["jobs", "retry", "999"]) == 2                    # clear message, no traceback
    assert "no job 999" in capsys.readouterr().err


def test_config_set_accepts_lists_and_dictionaries_as_json(isolated, capsys):
    import json as _json

    from assistant.cli import main as cli_main
    assert cli_main(["config-set", "user_aliases", '["Omar", "OH"]']) == 0
    assert cli_main(["config-set", "assistant_styles", '{"*": "short answers"}']) == 0
    saved = _json.loads((isolated / "config.json").read_text(encoding="utf-8"))
    assert saved["user_aliases"] == ["Omar", "OH"] and saved["assistant_styles"] == {"*": "short answers"}
    assert cli_main(["config-set", "user_aliases", "[Omar]"]) == 2          # PowerShell 5.1 ate the quotes
    assert "edit config.json" in capsys.readouterr().err


def test_a_folder_outside_the_workspace_is_refused_without_a_traceback(isolated, tmp_path, capsys):
    import json as _json

    from assistant.cli import main as cli_main
    work = tmp_path / "work"
    work.mkdir()
    isolated.mkdir(parents=True, exist_ok=True)
    (isolated / "config.json").write_text(_json.dumps({"workspaces": {"work": str(work)}}), encoding="utf-8")
    assert cli_main(["knowledge", "add", "work", "../"]) == 2
    err = capsys.readouterr().err
    assert "path not available" in err and "Traceback" not in err
