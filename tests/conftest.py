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
