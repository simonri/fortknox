"""Stub of src/lib/bank-feed/failure-text.ts (banking.api.11; docs/port/manifest/stubs/platform.csv).

api.common.error_messages asks it about every structured error, so it does not raise PortStub: it answers None
("no sentence for this provider code"), which keeps the envelope's own sentence for a bank's refusal until banking
ports OPEN_BANKING_FAILURE_TEXTS and the real lookup. Banking replaces this module's body and closes the stubs row.
"""

from typing import Any, Literal


def bank_refusal_message(code: Any, details: Any, locale: Literal["sv", "en"]) -> str | None:
  """PortStub("src/lib/bank-feed/failure-text.ts:bankRefusalMessage"), non-throwing: None for every code."""
  del code, details, locale
  return None
