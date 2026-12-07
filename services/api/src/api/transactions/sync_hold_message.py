"""Stub of src/lib/bank-sync/sync-hold-message.ts (banking.api.13; docs/port/manifest/stubs/platform.csv).

api.common.error_messages asks it about every structured error, so it does not raise PortStub: it answers None
("no sentence of its own"), which keeps the registry's sentence for a held-back sync until banking ports the real
one. Banking replaces this module's body and closes the stubs row.
"""

from typing import Any, Literal


def sync_hold_message(code: Any, details: Any, locale: Literal["sv", "en"], now: float | None = None) -> str | None:
  """PortStub("src/lib/bank-sync/sync-hold-message.ts:syncHoldMessage"), non-throwing: None for every code."""
  del code, details, locale, now
  return None
