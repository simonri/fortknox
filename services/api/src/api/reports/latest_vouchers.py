"""The "senaste bokförda verifikat" header line (#1267; port of src/lib/reports/latest-vouchers.ts and
latest-vouchers-format.ts).

It reads journal_entries, never voucher_sequences: the sequence holds an allocation high-water mark that drifts from the
books in both directions, and only a number the user can look up is worth printing.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_register_rpc import latest_posted_vouchers
from api.common.db_error import db_error
from api.parties.collation import sv_key

# The label of PDF and spreadsheet exports, whose document chrome is Swedish. The wording is load-bearing: the last POSTED
# number, not the last one the sequence handed out.
LATEST_VOUCHERS_LABEL = "Senaste bokförda verifikat"


def format_latest_vouchers(entries: Sequence[dict[str, Any]] | None) -> str | None:
  """formatLatestVouchers: "A 214, B 37", or None when there is nothing to show, so a surface drops the line entirely."""
  return ", ".join(f"{e['series']} {e['last_number']}" for e in entries) if entries else None


async def get_latest_posted_vouchers(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, *, to_date: str, from_date: str | None = None
) -> list[dict[str, Any]]:
  """getLatestPostedVouchers: [{series, last_number}], the highest posted number per series in the window. Without
  `from_date` it is bounded below by the period alone, what an accumulating report (balansrapport) wants."""
  try:
    async with session.begin_nested():
      rows = await latest_posted_vouchers(session, company_id, fiscal_period_id, from_date, to_date)
  except DBAPIError as error:
    raise db_error(error, "latest_posted_vouchers failed") from error
  entries = [{"series": row["voucher_series"], "last_number": int(row["last_number"])} for row in rows]
  if len(entries) < 2:
    return entries
  rank = await sv_key((e["series"] for e in entries), session)
  return sorted(entries, key=lambda e: rank(e["series"]))


async def latest_vouchers_or_none_shown(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, *, to_date: str, from_date: str | None = None
) -> list[dict[str, Any]]:
  """The same for a report's header: best-effort, a header nicety never breaks the report."""
  try:
    return await get_latest_posted_vouchers(session, company_id, fiscal_period_id, to_date=to_date, from_date=from_date)
  except Exception:
    return []
