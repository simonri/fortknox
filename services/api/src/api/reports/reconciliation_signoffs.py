"""The reports' plug-in point for the reconciliation sign-offs (src/lib/reports/reconciliation-signoffs.ts).

Typed stub (RULINGS 1), copied by platform.api.09 because api.common.composition.reconciliation_signoffs implements it
before reports.api.14 ports the contract file; that chunk fills this module and closes the stubs row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ReconciliationSignoffs:
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  latest: Callable[..., Awaitable[Any]]
  """latest(session, company_id) -> the latest active sign-off per account key."""
  from_row: Callable[[dict[str, Any]], dict[str, Any]]
  """A reconciliation_signoffs row as a ReconciliationSignoff, öre-rounded."""
  bank_account_key: Callable[[str], str]
  """The account key a cash account's sign-offs are filed under."""
