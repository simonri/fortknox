"""The ingående balans of a fiscal period per account (port of src/lib/reports/opening-balances.ts).

The opening_balance entry the year-end close set when there is one, else a server-side aggregate of the prior history
(compute_prior_opening_balances): balance-sheet accounts only, since P&L accounts reset at each year transition (BFNAR
2013:2). Under a dimension filter the IB is scoped to the object (#3313) with the same containment the period lines use; a
dimension that resets annually opens at 0, and so do the VAT accounts (26xx), whose IB is never split per object.

A year whose IB verifikat is posted but not linked from the period still opens on the derived balances, and that verifikat
is the year's IB, not a movement: its id comes back as obEntryId, and its lines open the accounts the derived balances do
not cover. On an account with earlier history it restates the balance carried in and adds nothing.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_entry_lines
from api.common.js_json import js_number, js_to_number
from api.dimensions.carry import carries_object_balances, fetch_accumulating_dimensions
from api.sie.opening_balance_unlinked import UnlinkedOpeningBalance, find_unlinked_opening_balance

type AccountSums = dict[str, dict[str, Decimal]]
"""{debit, credit} per account number."""

_ZERO = Decimal(0)
_LOOK_UP: Any = object()


def add_activity(target: AccountSums, account_number: str, debit: Any, credit: Any) -> None:
  """addActivity: the additive fold, with the `Number(x) || 0` coercion."""
  sums = target.setdefault(account_number, {"debit": _ZERO, "credit": _ZERO})
  sums["debit"] += _ZERO if debit is None else Decimal(str(debit))
  sums["credit"] += _ZERO if credit is None else Decimal(str(credit))


def _bag_contains(bag: Mapping[str, Any] | None, dimensions: Mapping[str, str]) -> bool:
  """jsonb containment (`dimensions @> filter`) for a line already read."""
  return all((bag or {}).get(dim_no) == code for dim_no, code in dimensions.items())


async def get_opening_balances(
  session: AsyncSession,
  company_id: UUID | str,
  period: Mapping[str, Any] | None,
  *,
  dimensions: dict[str, str] | None = None,
  unlinked: UnlinkedOpeningBalance | None = _LOOK_UP,
) -> dict[str, Any]:
  """getOpeningBalances: {balances: {account_number: {debit, credit}}, obEntryId}; the id is the entry the caller leaves out
  of the period so nothing counts twice. `period` carries period_start and opening_balance_entry_id. `unlinked` hands in
  a lookup the caller already made (None: looked up, none)."""
  balances: AccountSums = {}
  if period is None:
    return {"balances": balances, "obEntryId": None}
  period_start = str(period["period_start"])
  linked_entry_id = str(period["opening_balance_entry_id"]) if period["opening_balance_entry_id"] else None
  if linked_entry_id:
    unlinked = None
  elif unlinked is _LOOK_UP:
    unlinked = await find_unlinked_opening_balance(session, company_id, period_start)
  result = {"balances": balances, "obEntryId": linked_entry_id or (unlinked.entry_id if unlinked else None)}

  if dimensions:
    # One key that resets annually makes the whole filter open at 0 (a project within a kostnadsställe starts the year at 0
    # in that kostnadsställe).
    accumulating = await fetch_accumulating_dimensions(session, UUID(str(company_id)))
    if any(js_number(js_to_number(dim_no)) not in accumulating for dim_no in dimensions):
      return result

  def counts(account_number: str) -> bool:
    return not dimensions or carries_object_balances(account_number)

  if linked_entry_id:
    lines = await fetch_entry_lines(
      session,
      line_columns="id, account_number, debit_amount, credit_amount",
      filter_entries=lambda q: q.eq("id", linked_entry_id).eq("company_id", str(company_id)),
      filter_lines=(lambda q: q.contains("dimensions", dimensions)) if dimensions else None,
      attach_entries_as=None,
    )
    for line in lines:
      if counts(line["account_number"]):
        add_activity(balances, line["account_number"], line["debit_amount"], line["credit_amount"])
    return result

  from api.migration_providers import service as migration

  prior = await migration.compute_prior_opening_balances(session, company_id, period_start, dimensions or None)
  for row in prior:
    if counts(row["account_number"]):
      balances.pop(row["account_number"], None)
      add_activity(balances, row["account_number"], row["debit"], row["credit"])
  if unlinked is not None:
    # Which accounts have earlier history is decided before any filter: under one, that is a second read.
    history = await migration.compute_prior_opening_balances(session, company_id, period_start, None) if dimensions else prior
    with_history = {row["account_number"] for row in history}
    for line in unlinked.lines:
      if line["account_number"] in with_history or not counts(line["account_number"]):
        continue
      if dimensions and not _bag_contains(line["dimensions"], dimensions):
        continue
      add_activity(balances, line["account_number"], line["debit_amount"], line["credit_amount"])
  return result
