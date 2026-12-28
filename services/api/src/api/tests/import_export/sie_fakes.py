"""A stand-in for the continuity check a later import_export chunk ports, enough for the parse route's tests. It is
installed only while the real one is still a stub (docs/port/manifest/stubs/import_export.csv), so the tests move onto the
real one by themselves."""

from typing import Any

import pytest
from api.sie import service
from api.tests.ledger.owner_fakes import fake_if_stubbed


async def diagnose_opening_balance_continuity(*_args: Any, **_options: Any) -> None:
  return None


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, service, "diagnose_opening_balance_continuity", diagnose_opening_balance_continuity)
