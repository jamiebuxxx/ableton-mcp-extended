"""Shared test fixtures for Ableton MCP Extended tests."""

import sys

import pytest


@pytest.fixture(autouse=True)
def _reset_song_job():
    """analyze_song keeps its job in module-level state (server._song_job). Cancel and clear it
    around every test so no worker thread or finished job leaks into the next test."""
    def reset():
        for name in ("MCP_Server.server", "server"):
            mod = sys.modules.get(name)
            store = getattr(mod, "_song_job", None) if mod else None
            if isinstance(store, dict):
                job = store.get("job")
                if job is not None and hasattr(job, "cancel") and getattr(job, "is_running", lambda: False)():
                    job.cancel()
                    job.join(5.0)
                store["job"] = None
    reset()
    yield
    reset()


@pytest.fixture
def time_signature_4_4():
    """Standard 4/4 time signature."""
    return {"numerator": 4, "denominator": 4}


@pytest.fixture
def time_signature_3_4():
    """Waltz 3/4 time signature."""
    return {"numerator": 3, "denominator": 4}


@pytest.fixture
def time_signature_6_8():
    """Compound 6/8 time signature."""
    return {"numerator": 6, "denominator": 8}
