import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import pytest


@pytest.fixture(autouse=True)
def clear_seed_file_env(monkeypatch):
    """
    Clear LIFTBOOK_SEED_FILE for all tests by default.
    Tests that explicitly want to test seed file behavior should set it themselves
    via monkeypatch.setenv().  This prevents production seed data from leaking
    into tests when running inside the liftbook Docker container.
    """
    monkeypatch.delenv("LIFTBOOK_SEED_FILE", raising=False)
