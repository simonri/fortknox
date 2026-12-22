"""Kvittning of a customer invoice against a supplier invoice of the same counterparty
(src/lib/invoices/counterparty-setoff). Stubs (PLAN 4.10) for the party routes GET /parties/{id}/open-items and POST
/parties/{id}/setoffs (parties.api.04): invoicing ports the library. The RPC its booking commits through is ported:
api.parties.setoff_rpc.book_counterparty_setoff.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub

_LIB = "src/lib/invoices/counterparty-setoff"


@dataclass(frozen=True, slots=True)
class BookSetoffInput:
  """book.ts BookSetoffInput."""

  invoice_id: str
  supplier_invoice_id: str
  amount: Decimal | None = None
  """In SEK; the smaller of the two remaining amounts when omitted."""
  setoff_date: str | None = None
  """The verifikat date; today (Stockholm) when omitted."""
  note: str | None = None
  """The agreement or notice the set-off rests on, in a few words."""
  expected_party_id: str | None = None


async def load_counterparty_balance(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  party_id: UUID | str | None = None,
  customer_id: UUID | str | None = None,
  supplier_id: UUID | str | None = None,
) -> dict[str, Any] | None:
  """open-items.ts loadCounterpartyBalance: one counterparty (named by exactly one of the ids) as its CounterpartyBalance
  JSON `{party, customers, suppliers, receivables, payables, totals, setoffs}`, or None when it is not the company's."""
  raise PortStub(f"{_LIB}/open-items.ts:loadCounterpartyBalance")


async def resolve_canonical_parties(session: AsyncSession, company_id: UUID | str, party_ids: Sequence[str]) -> Mapping[str, str]:
  """state.ts resolveCanonicalParties: each party id with the surviving party its merges lead to; an id that is not a
  party of the company is absent."""
  raise PortStub(f"{_LIB}/state.ts:resolveCanonicalParties")


async def book_counterparty_setoff(ctx: OperationContext, setoff: BookSetoffInput, *, dry_run: bool) -> OperationOutcome:
  """book.ts bookCounterpartySetoff: a dry run answers the preview and writes nothing; else `data` is the SetoffBooked
  JSON, with any `warnings`."""
  raise PortStub(f"{_LIB}/book.ts:bookCounterpartySetoff")
