"""Closing reconciliation (port of src/lib/reports/closing-reconciliation.ts): the ledger's question to the bank side,
"what did the reconciliation of each account hold at the balansdag?".

The bokslutsbilagor (the pärm for one räkenskapsår) print, per account the reconciliation rail lists, the balances it was
reconciled on, the system specification of the outside side and the underlag attached to its sign-offs, so the pärm shows
exactly what the Avstämning page showed. All of that is api.reconciliation's. This file is the ledger's side of the
contract and imports nothing of it at runtime; the implementation is wired in
api.common.composition.closing_reconciliation.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
  from api.reconciliation.attachments_store import AttachmentRow
  from api.reconciliation.manual_reconciliation import BalanceSheetSnapshot


class ListAccounts(Protocol):
  async def __call__(
    self,
    session: AsyncSession,
    company_id: UUID | str,
    /,
    *,
    today: str | None = None,
    with_status: bool = True,
    window_from: str | None = None,
    window_to: str | None = None,
    balance_sheet: "BalanceSheetSnapshot | None" = None,
  ) -> list[dict[str, Any]]: ...


class ReadBalanceSheetSnapshot(Protocol):
  async def __call__(self, session: AsyncSession, company_id: UUID | str, as_of_date: str, /) -> "BalanceSheetSnapshot | None": ...


class SpecificationAmounts(Protocol):
  async def __call__(
    self, session: AsyncSession, company_id: UUID | str, snapshot: "BalanceSheetSnapshot", only_accounts: set[str] | None = None, /
  ) -> dict[str, dict[str, Any]]: ...


class AttachmentRowsInRange(Protocol):
  async def __call__(
    self, session: AsyncSession, company_id: UUID | str, from_: str, to: str, /, *, include_removed: bool = False
  ) -> "list[AttachmentRow]": ...


@dataclass(frozen=True, slots=True)
class ClosingReconciliation:
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  list_accounts: ListAccounts
  """Every account the reconciliation rail lists (bank, skattekonto, manual), with its state."""
  balance_sheet_snapshot: ReadBalanceSheetSnapshot
  """Class 1-2 balances through the date, from the fiscal period that contains it; None when none does."""
  specification_amounts: SpecificationAmounts
  """The system specification of each provider account (the reskontra tie-outs, the vacation liability)."""
  specification_providers_source: Callable[[], Mapping[str, Mapping[str, str]]]
  """Read when asked for (the TS's getter), as the ledger read the providers before the plug-in point existed."""
  attachment_rows_in_range: AttachmentRowsInRange
  """Every attached file with a balansdag inside [from, to]."""

  @property
  def specification_providers(self) -> Mapping[str, Mapping[str, str]]:
    """The accounts that have a system specification, by account number."""
    return self.specification_providers_source()
