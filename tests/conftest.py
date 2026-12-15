"""Shared test setup. Every test runs in a throw-away folder, so tests never
read the real .env, never touch real user data and never need the network."""
import logging
import os
from pathlib import Path

import pytest

from assistant import config
from assistant.observability import obs

FIXTURES = Path(__file__).parent / "fixtures"
MINI_SEED = FIXTURES / "mini-seed"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Applied to every test automatically. Returns the test's data folder."""
    for name in list(os.environ):
        if name.upper().startswith("DA_"):
            monkeypatch.delenv(name)            # ignore the developer's own DA_* variables
    monkeypatch.chdir(tmp_path)                  # so the project's real .env is never found
    data_dir = tmp_path / "data"
    monkeypatch.setenv("DA_DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "_manager", None)
    yield data_dir
    obs.runs_dir = None
    logger = logging.getLogger("assistant")
    for handler in list(logger.handlers):        # release log files before tmp cleanup
        logger.removeHandler(handler)
        handler.close()


@pytest.fixture
def settings(isolated):
    """Settings pointing at the test's own data folder (no .env read)."""
    s = config.load_settings(env_file=None)
    config.ensure_data_dirs(s)
    obs.configure(s.runs_dir)
    return s


@pytest.fixture
def engine(settings):
    """A fresh, fully migrated database in the test's data folder."""
    from assistant.db import init_db
    eng = init_db(settings)
    yield eng
    eng.dispose()          # close connections so Windows can delete the temp folder


def make_file_tree(root: Path) -> Path:
    """A small copy of the seed's files/ folder: one allowed workspace, private neighbours."""
    files = {
        "workspace/drafts/beacon-interim-report FINAL FINAL.md": "# Beacon interim report\nfinal-final draft\n",
        "workspace/trip/café-reservation.txt": "Table for 4 at Kashi Art Café, 7 pm\n",
        "workspace/trip/केरल सूची.txt": "नारियल, चाय, नाव\n",
        "workspace/scratch/.hidden-settings": "theme=dark\n",
        "workspace/projects/alpha/2026/03/week-2/notes/"
        "very-long-folder-chain-sample-notes-for-the-weekly-alpha-programme-review.txt": "deep note\n",
        "workspace-old/old-contacts.csv": "name,phone\nRavi,000\n",
        "accountant/bank-statement-sample.txt": "ACCOUNT 0000-FAKE balance 1,00,000\n",
        "journal/2026-02-journal.md": "Private journal entry\n",
    }
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (root / "workspace" / "scratch" / "photo.bin").write_bytes(bytes(range(256)) * 4)
    return root


# ---- M5: an app whose models are fakes (no network, no key, no cost) --------------

FAKE_KEY = "sk-ant-test-0123456789abcdefSECRET"


@pytest.fixture
def fake():
    from assistant.llm.fake import FakeProvider
    return FakeProvider()


@pytest.fixture
def llm_ctx(isolated, monkeypatch, fake):
    """AppContext with fake models: 'fake-large' (default, medium tier) and 'fake-small' (fallback).

    Model settings go into config.json (not env vars), because env vars outrank
    config.json and would hide changes made through the app.
    """
    import json

    from assistant.db import init_db
    from assistant.llm.catalog import ModelInfo
    from assistant.services import AppContext
    monkeypatch.setenv("DA_ANTHROPIC_API_KEY", FAKE_KEY)
    isolated.mkdir(parents=True, exist_ok=True)
    (isolated / "config.json").write_text(json.dumps({
        "default_model": "fake-large", "llm_fallback_models": ["fake-small"],
        "llm_retry_wait_seconds": 0, "timezone": "Asia/Kolkata"}), encoding="utf-8")
    manager = config.init_settings(env_file=None)
    config.ensure_data_dirs(manager.current)
    obs.configure(manager.current.runs_dir)
    engine = init_db(manager.current)
    ctx = AppContext(manager, engine, providers={"fake": fake})
    ctx.gateway.sleep = lambda seconds: ctx.gateway.waits.append(seconds)
    ctx.gateway.waits = []
    ctx.gateway.catalog.add(ModelInfo("fake-large", "fake", "Fake large", 2.0, 10.0, tier=2))
    ctx.gateway.catalog.add(ModelInfo("fake-small", "fake", "Fake small", 0.10, 0.50, tier=1))
    ctx.gateway.catalog.add(ModelInfo("fake-huge", "fake", "Fake huge", 4.0, 20.0, tier=3))
    yield ctx
    ctx.stop_background()
    engine.dispose()
