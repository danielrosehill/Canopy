import pytest


@pytest.fixture(autouse=True)
def no_checkout_marking(monkeypatch):
    """`canopy init|up|update` mark the checkout they run from as read-only (docs/guard.md). Tests call them
    with this repo as REPO, so the marking is off here; tests/test_guard.py turns it on for its own clones."""
    monkeypatch.setenv("CANOPY_GUARD_NO_MARK", "1")
