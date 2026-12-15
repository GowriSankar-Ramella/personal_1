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
