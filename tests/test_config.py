import json
import shutil

import pytest

from assistant.config import (DEFAULT_SEED_DIR, MissingApiKeyError, SettingsError, SettingsManager,
                              ensure_data_dirs, load_settings, require_api_key, save_config_value)


def write_config(data_dir, data):
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.json").write_text(json.dumps(data), encoding="utf-8")


# ---- sources and priority -------------------------------------------------

def test_defaults(isolated):
    s = load_settings(env_file=None)
    assert s.data_dir == isolated
    assert s.log_level == "INFO"
    assert s.timezone == "Asia/Kolkata"
    assert s.default_model == "claude-sonnet-5-5"
    assert s.seed_dir == DEFAULT_SEED_DIR
    assert s.host == "127.0.0.1"


def test_priority_file_then_dotenv_then_env_then_override(isolated, tmp_path, monkeypatch):
    write_config(isolated, {"retention_days": 10})
    assert load_settings(env_file=None).retention_days == 10                     # config.json

    env_file = tmp_path / "test.env"
    env_file.write_text("DA_RETENTION_DAYS=20\n", encoding="utf-8")
    assert load_settings(env_file=env_file).retention_days == 20                 # .env beats file

    monkeypatch.setenv("DA_RETENTION_DAYS", "30")
    assert load_settings(env_file=env_file).retention_days == 30                 # env var beats .env

    s = load_settings(env_file=env_file, overrides={"retention_days": "40"})
    assert s.retention_days == 40                                                # --set beats all


# ---- clear errors ---------------------------------------------------------

def test_typo_in_setting_name_suggests_the_right_one(tmp_path):
    env_file = tmp_path / "typo.env"
    env_file.write_text("DA_LOG_LEVLE=DEBUG\n", encoding="utf-8")
    with pytest.raises(SettingsError) as err:
        load_settings(env_file=env_file)
    assert "da_log_levle" in str(err.value)
    assert "Did you mean 'log_level'" in str(err.value)


def test_bad_value_names_the_setting_and_value(monkeypatch):
    monkeypatch.setenv("DA_PORT", "80")
    with pytest.raises(SettingsError) as err:
        load_settings(env_file=None)
    assert "port = '80'" in str(err.value)
    assert "greater than or equal to 1024" in str(err.value)


def test_bad_timezone_is_explained(isolated):
    write_config(isolated, {"timezone": "Asia/Kolkatta"})
    with pytest.raises(SettingsError, match="not a known time zone"):
        load_settings(env_file=None)


def test_error_never_shows_a_secret_value(tmp_path):
    env_file = tmp_path / "typo.env"
    env_file.write_text("DA_ANTHROPIC_APIKEY=sk-ant-secret-value-123\n", encoding="utf-8")
    with pytest.raises(SettingsError) as err:
        load_settings(env_file=env_file)
    assert "sk-ant-secret-value-123" not in str(err.value)
    assert "anthropic_api_key" in str(err.value)   # but it still suggests the fix


def test_broken_json_config(isolated):
    isolated.mkdir(parents=True)
    (isolated / "config.json").write_text("{ retention_days: 5 ", encoding="utf-8")
    with pytest.raises(SettingsError, match="not valid JSON"):
        load_settings(env_file=None)


def test_data_dir_cannot_come_from_config_json(isolated, tmp_path):
    write_config(isolated, {"data_dir": str(tmp_path / "elsewhere")})
    with pytest.raises(SettingsError, match="data_dir cannot be set"):
        load_settings(env_file=None)


# ---- data location --------------------------------------------------------

def test_data_dir_that_cannot_be_used_gives_clear_error(tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    monkeypatch.setenv("DA_DATA_DIR", str(blocker / "data"))
    with pytest.raises(SettingsError, match="DA_DATA_DIR"):
        ensure_data_dirs(load_settings(env_file=None))


def test_moving_data_folder_keeps_everything(isolated, tmp_path, monkeypatch):
    """Priya moves her data to an external drive and points DA_DATA_DIR at it."""
    write_config(isolated, {"retention_days": 90, "timezone": "Europe/London"})
    new_place = tmp_path / "external-drive" / "AssistantData"
    shutil.copytree(isolated, new_place)
    monkeypatch.setenv("DA_DATA_DIR", str(new_place))
    s = load_settings(env_file=None)
    assert s.data_dir == new_place
    assert (s.retention_days, s.timezone) == (90, "Europe/London")


# ---- API key --------------------------------------------------------------

def test_missing_api_key_gives_clear_error():
    with pytest.raises(MissingApiKeyError, match="DA_ANTHROPIC_API_KEY"):
        require_api_key(load_settings(env_file=None))


def test_api_key_is_read_and_hidden_when_printed(monkeypatch):
    monkeypatch.setenv("DA_ANTHROPIC_API_KEY", "sk-ant-test-key-999")
    s = load_settings(env_file=None)
    assert require_api_key(s) == "sk-ant-test-key-999"
    assert "sk-ant-test-key-999" not in repr(s)   # SecretStr prints as '**********'


# ---- hot reload -----------------------------------------------------------

def test_reloadable_setting_applies_without_restart(isolated):
    manager = SettingsManager(env_file=None)
    seen = []
    manager.on_change(lambda new, changed: seen.append(changed))
    assert manager.current.log_level == "INFO"
    save_config_value(manager.current, "log_level", "DEBUG")     # "her own tool" edits the file
    assert manager.current.log_level == "DEBUG"
    assert seen == [{"log_level"}]


def test_restart_only_setting_is_not_applied_live(isolated):
    manager = SettingsManager(env_file=None)
    write_config(isolated, {"port": 9999, "retention_days": 7})
    s = manager.current
    assert s.port == 8765                 # unchanged until restart
    assert s.retention_days == 7          # reloadable one still applied
    assert manager.pending_restart == {"port"}


def test_invalid_edit_while_running_keeps_old_settings(isolated):
    manager = SettingsManager(env_file=None)
    write_config(isolated, {"retention_days": -5})
    assert manager.current.retention_days == 365


def test_environment_variable_still_wins_after_reload(isolated, monkeypatch):
    monkeypatch.setenv("DA_LOG_LEVEL", "ERROR")
    manager = SettingsManager(env_file=None)
    write_config(isolated, {"log_level": "DEBUG"})
    assert manager.current.log_level == "ERROR"


def test_saving_an_invalid_value_rolls_back(isolated):
    s = load_settings(env_file=None)
    save_config_value(s, "retention_days", 30)
    with pytest.raises(SettingsError):
        save_config_value(s, "retention_days", "forever")
    assert json.loads(s.config_file.read_text(encoding="utf-8")) == {"retention_days": 30}
