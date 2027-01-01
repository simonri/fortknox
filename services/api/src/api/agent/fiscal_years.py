"""The company's räkenskapsår as one prompt line (port of src/lib/agent/fiscal-years.ts), so the assistant knows which years
exist and how to address them: without it the model read a multi-year ledger as a single-year one. Shared by the question
box's snapshot (api.agent.ask.snapshot) and the chat's system prompt."""

from collections.abc import Sequence
from typing import Final, TypedDict, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.reconciliation import db


class FiscalYearInventoryRow(TypedDict):
  id: str
  name: str
  period_start: str
  period_end: str
  is_closed: bool


# Newest first. Enough for a decade of imports without bloating the prompt.
FISCAL_YEAR_INVENTORY_CAP: Final = 8

# The rule that goes with the inventory: how to ask a report tool about an earlier year, and to say which year an answer covers.
FISCAL_YEAR_RULE: Final = (
  "Frågor om ett tidigare räkenskapsår: skicka det årets period_id till rapportverktygen (resultatrapport, balansrapport, KPI, huvudbok, "
  + "saldobalans); utan period_id läser de det senaste året. Säg alltid vilket räkenskapsår svaret gäller."
)


async def load_fiscal_year_inventory(session: AsyncSession, company_id: UUID | str) -> list[FiscalYearInventoryRow]:
  """loadFiscalYearInventory: best-effort, a failing query yields an empty list."""
  rows = await db.guarded(
    session,
    lambda: db.rows(
      session,
      "SELECT id, name, period_start, period_end, is_closed FROM fiscal_periods WHERE company_id = :c ORDER BY period_start DESC LIMIT :cap",
      {"c": company_id, "cap": FISCAL_YEAR_INVENTORY_CAP},
    ),
    [],
  )
  return cast(list[FiscalYearInventoryRow], rows)


def render_fiscal_year_inventory(rows: Sequence[FiscalYearInventoryRow]) -> str | None:
  """renderFiscalYearInventory: None when the company has no periods, so the caller can drop the line."""
  if not rows:
    return None
  items: list[str] = []
  for index, row in enumerate(rows):
    marks = [*(["senaste"] if index == 0 else []), *(["avslutat"] if row["is_closed"] else [])]
    suffix = f" ({', '.join(marks)})" if marks else ""
    items.append(f"{row['period_start']}..{row['period_end']} period_id={row['id']}{suffix}")
  return f"Räkenskapsår (senaste först): {'; '.join(items)}."
