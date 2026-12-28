"""The journal reads of the kassaflödesanalys (port of src/lib/reports/cash-flow-evidence.ts): its balances come from the trial
balance, and which movements happened together in one voucher only from here."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines

type VoucherMovements = Mapping[str, Decimal]
"""Net debit per account for one voucher, a storno grouped with the entry it reverses."""


@dataclass(frozen=True, slots=True)
class CashFlowEntryScope:
  """The entries a kassaflödesanalys leaves out beyond company and period: the opening balance entry (already in IB) and the
  set the trial balance under it leaves out."""

  opening_entry_id: str | None
  excluded_entry_ids: Sequence[str]


def line_net(line: Mapping[str, Any]) -> Decimal:
  """A journal line's debit less its credit."""
  return Decimal(str(line["debit_amount"] or 0)) - Decimal(str(line["credit_amount"] or 0))


def scope_cash_flow_entries(query: EntryLinesQuery, company_id: UUID | str, fiscal_period_id: str, scope: CashFlowEntryScope) -> EntryLinesQuery:
  scoped = query.eq("company_id", company_id).eq("fiscal_period_id", fiscal_period_id).in_("status", ["posted", "reversed"])
  if scope.excluded_entry_ids:
    scoped = scoped.where("NOT (id = ANY(CAST(:excluded_entry_ids AS uuid[])))", excluded_entry_ids=list(scope.excluded_entry_ids))
  return scoped.neq("id", scope.opening_entry_id) if scope.opening_entry_id else scoped


async def fetch_voucher_movements(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, scope: CashFlowEntryScope) -> list[VoucherMovements]:
  """fetchVoucherMovements: grouping a storno with its original makes a reversed borrowing neither a borrowing nor an
  amortisation."""
  lines = await fetch_entry_lines(
    session,
    entry_columns="id, reverses_id",
    line_columns="account_number, debit_amount, credit_amount",
    attach_entries_as="entry",
    filter_entries=lambda query: scope_cash_flow_entries(query, company_id, fiscal_period_id, scope),
  )
  groups: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
  for line in lines:
    voucher = groups[line["entry"]["reverses_id"] or line["entry"]["id"]]
    voucher[line["account_number"]] += line_net(line)
  return list(groups.values())
