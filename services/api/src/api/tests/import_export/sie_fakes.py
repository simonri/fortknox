"""Stand-ins for the import theater and the continuity check later import_export chunks port, enough
for the parse route's tests. Each is installed only while the real one is still a stub (docs/port/manifest/stubs/import_export.csv),
so the tests move onto the real ones by themselves."""

from typing import Any

import pytest
from api.sie import service
from api.tests.ledger.owner_fakes import fake_if_stubbed


def build_theater_model(parsed: dict[str, Any]) -> dict[str, Any]:
  return {"totalVouchers": len(parsed["vouchers"]), "years": []}


async def diagnose_opening_balance_continuity(*_args: Any, **_options: Any) -> None:
  return None


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fakes = {
    "build_theater_model": build_theater_model,
    "diagnose_opening_balance_continuity": diagnose_opening_balance_continuity,
  }
  for name, fake in fakes.items():
    fake_if_stubbed(monkeypatch, service, name, fake)
