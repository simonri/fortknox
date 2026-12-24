"""Ignore (or restore) many bank rows at once: the unbooked rows of one cash account dated before a cutoff (port of
src/lib/transactions/bulk-ignore.ts, crm#1647).

A company whose books before a date live elsewhere (an opening balance, an SIE import, another system) connects its bank,
and the first import brings back the bank's extended history. Those rows predate the books, so no verifikat here will ever
carry them.

Ignoring is the flag the one-row door sets (api.transactions.ignore): no verifikat, nothing deleted, a locked period does not
block it, and restore undoes it. Only plain open rows qualify: open_bank_rows with no pointer at all and no invoice link. A
row whose pointer names a reversed verifikat stays for the one-row door, which clears the pointer and logs the unlink.

Staging resolves the set and pins the ids, so what the approver saw is what changes. The commit re-reads those ids under the
same selection, so a row booked, linked or moved in between is skipped. The pending operation is the record of who asked,
who approved and which rows; no suggestion_log decision is written per row, since predating the books is no verdict on what
the row was offered.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.reconciliation import db

# Rows one operation ignores at most: a reviewable set and a bounded commit.
BULK_IGNORE_MAX_ROWS = 500

_ID_CHUNK = 100


@dataclass(frozen=True, slots=True)
class BulkIgnoreSelection:
  cash_account_id: str
  # YYYY-MM-DD, exclusive: rows dated strictly earlier.
  before_date: str
  # True = ignore open rows; False = restore ignored rows.
  ignored: bool


class BulkIgnoreCandidates(TypedDict):
  ids: list[str]
  """The rows the operation would change, oldest first, at most BULK_IGNORE_MAX_ROWS."""
  total: int
  """Every row the selection matches, including those past the cap."""
  first_date: str | None
  last_date: str | None
  split_before: str | None
  """When total exceeds the cap: a before_date whose rows fit in one operation (the date of the first row past the cap),
  None when rows of one day alone exceed it."""


class BulkIgnoreOutcome(TypedDict):
  changed: int
  """Rows whose flag this call flipped."""
  skipped: int
  """Pinned rows that no longer match the selection (booked, linked, moved, already in state)."""


async def _rows(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  found, error = await db.attempt(session, lambda: db.rows(session, sql, params))
  if error is not None:
    raise db_error(error, None) from error
  return found or []


def _selected(company_id: Any, selection: BulkIgnoreSelection) -> tuple[str, dict[str, Any]]:
  """The selection as FROM and WHERE: an ignore reads open rows with no pointer and no invoice link, a restore reads
  ignored rows (the CHECK transactions_is_ignored_no_journal_entry keeps those unbooked)."""
  where = "company_id = CAST(:c AS uuid) AND cash_account_id = CAST(:cash AS uuid) AND date < CAST(CAST(:before AS text) AS date)"
  params = {"c": str(company_id), "cash": str(selection.cash_account_id), "before": selection.before_date}
  if selection.ignored:
    return f"FROM open_bank_rows WHERE {where} AND journal_entry_id IS NULL AND invoice_id IS NULL AND supplier_invoice_id IS NULL", params
  return f"FROM transactions WHERE {where} AND is_ignored = true", params


async def find_bulk_ignore_candidates(session: AsyncSession, company_id: Any, selection: BulkIgnoreSelection) -> BulkIgnoreCandidates:
  """findBulkIgnoreCandidates: the rows a bulk ignore (or restore) would change. Read only; raises on a failed read."""
  source, params = _selected(company_id, selection)
  rows = await _rows(
    session, f"SELECT id, date, count(*) OVER () AS total {source} ORDER BY date ASC, id ASC LIMIT :limit", {**params, "limit": BULK_IGNORE_MAX_ROWS + 1}
  )
  kept = rows[:BULK_IGNORE_MAX_ROWS]
  first_past = rows[BULK_IGNORE_MAX_ROWS] if len(rows) > BULK_IGNORE_MAX_ROWS else None
  return {
    "ids": [row["id"] for row in kept],
    "total": rows[0]["total"] if rows else 0,
    "first_date": kept[0]["date"] if kept else None,
    "last_date": kept[-1]["date"] if kept else None,
    "split_before": first_past["date"] if first_past and first_past["date"] > kept[0]["date"] else None,
  }


async def apply_bulk_ignore(session: AsyncSession, company_id: Any, selection: BulkIgnoreSelection, transaction_ids: Sequence[str]) -> BulkIgnoreOutcome:
  """applyBulkIgnore: set the flag on the pinned rows that still match the selection. The write repeats the guards
  (is_ignored, journal_entry_id) so a row booked between the read and the write is not ignored. Raises on a database
  failure; rows changed by an earlier chunk stay changed if the caller keeps the transaction, and a retry skips them."""
  source, params = _selected(company_id, selection)
  ids = list(dict.fromkeys(str(transaction_id) for transaction_id in transaction_ids))
  changed = 0
  for start in range(0, len(ids), _ID_CHUNK):
    live = await _rows(session, f"SELECT id {source} AND id = ANY(CAST(:ids AS uuid[]))", {**params, "ids": ids[start : start + _ID_CHUNK]})
    if not live:
      continue
    written = await _rows(
      session,
      "UPDATE transactions SET is_ignored = :ignored"
      + " WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND is_ignored = (NOT :ignored)"
      + (" AND journal_entry_id IS NULL" if selection.ignored else "")
      + " RETURNING id",
      {"c": str(company_id), "ids": [row["id"] for row in live], "ignored": selection.ignored},
    )
    changed += len(written)
  return {"changed": changed, "skipped": len(ids) - changed}
