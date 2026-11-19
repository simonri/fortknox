"""TS-behavior fakes for the owner stubs purchasing's routes reach (fake_if_stubbed: each applies only while the owner's
function is still a PortStub, so the cases run the real port once the owner lands)."""

import pytest


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  """Nothing beyond the ledger and banking fakes yet; the families that reach invoicing, agent and salary stubs add
  theirs here."""
