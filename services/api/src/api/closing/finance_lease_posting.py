"""Books the year-end adjustment for the company's finansiella leasingavtal (K3 20.9, 20.11) through the posting port: one
year_end verifikat for every lease, so the engine draws the number and the period lock and the balance trigger apply
(src/lib/bokslut/leasing/posting.ts)."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, posting_port
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.year_end_business_events import posting_evidence
from api.closing.finance_lease_schedule import FinanceLease, LeaseAccounts, lease_schedule, lease_year, year_end_lines


@dataclass(frozen=True, slots=True)
class LeaseToBook:
  lease: FinanceLease
  accounts: LeaseAccounts
  opening_accrued_interest: Decimal


def finance_lease_business_event(*, fiscal_period_id: str, period_end: str, amount: Decimal) -> BusinessEventDraft:
  evidence = posting_evidence(link_basis_columns("user_created"))
  return {
    "kind": "year_end.closing",
    "category": None,
    "occurredOn": period_end,
    "subject": {"type": "fiscal_period", "id": fiscal_period_id},
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "evidence": evidence["evidence"],
    "pendingOperationId": evidence["pendingOperationId"],
    "mappingVersion": mapping_version("financeLease"),
    "jurisdiction": "SE",
  }


async def book_finance_leases_year_end(
  session: AsyncSession, company_id: UUID, user_id: UUID, *, fiscal_period_id: str, period_start: str, period_end: str, leases: Sequence[LeaseToBook]
) -> engine.Entry | None:
  """The year's verifikat, None when the leases move nothing in the year."""
  lines: list[dict[str, Any]] = []
  for held in leases:
    year = lease_year(held.lease, lease_schedule(held.lease), period_start, period_end)
    lines += year_end_lines(held.lease, year, held.accounts, held.opening_accrued_interest)
  if not lines:
    return None
  amount = sum((line["debit_amount"] for line in lines), Decimal(0))
  return await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: finance_lease_business_event(fiscal_period_id=fiscal_period_id, period_end=period_end, amount=amount),
    input_={
      "fiscal_period_id": fiscal_period_id,
      "entry_date": period_end,
      "description": f"Finansiella leasingavtal {period_end}",
      "source_type": "year_end",
      "lines": lines,
    },
  )
