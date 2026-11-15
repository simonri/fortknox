"""Ledger account services. Stubs for the parts other modules need before ledger is ported (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub


def get_bas_reference(account_number: str) -> dict[str, Any] | None:
  """The BAS 2026 reference account (`{account_number, account_name, account_class, ...}`), or None."""
  raise PortStub("src/lib/bookkeeping/bas-reference.ts:getBASReference")
