"""Shared test setup."""
from __future__ import annotations

import pytest

from ares.plugins.tools import home_confirm


@pytest.fixture(autouse=True)
def _instant_device_readback(monkeypatch):
    """control_device waits for the device before reading it back; not in tests."""
    monkeypatch.setattr(home_confirm, "CONFIRM_DELAYS_S", (0.0, 0.0))
