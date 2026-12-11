"""The ledger's plug-in point for what the reconciliation of each account held at the balansdag
(src/lib/reports/closing-reconciliation.ts).

Typed stub (RULINGS 1), copied by platform.api.09 because api.common.composition.closing_reconciliation implements it
before reports.api.12 ports the contract file; that chunk fills this module and closes the stubs row.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ClosingReconciliation:
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  list_accounts: Callable[..., Awaitable[Any]]
  balance_sheet_snapshot: Callable[..., Awaitable[Any]]
  specification_amounts: Callable[..., Awaitable[Any]]
  specification_providers_source: Callable[[], Mapping[str, Any]]
  """Read when asked for (the TS's getter), as the ledger read the providers before the plug-in point existed."""
  attachment_rows_in_range: Callable[..., Awaitable[Any]]

  @property
  def specification_providers(self) -> Mapping[str, Any]:
    return self.specification_providers_source()
