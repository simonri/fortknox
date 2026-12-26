"""A verifikat-only SIE file (port of src/lib/import/sie-voucher-only.ts, crm#1049): a card provider, payroll or POS
system's own verifikat, with no balances (the SIE 4I shape), meant to be added to books kept elsewhere. Over a year that
already holds an import it is only ever appended: replacing the year with it would drop every verifikat it lacks."""

from collections.abc import Mapping
from typing import Any

_BALANCES = ("openingBalances", "closingBalances", "resultBalances", "objectOpeningBalances", "objectClosingBalances")


def is_voucher_only_sie(parsed: Mapping[str, Any]) -> bool:
  """The file carries verifikat and no balance of any kind."""
  return bool(parsed["vouchers"]) and not any(parsed.get(balances) for balances in _BALANCES)
