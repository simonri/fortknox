"""Bank transactions with no bookkeeping (port of src/lib/transactions/unbooked.ts).

The ONE definition behind every "is the ledger complete for this range" figure: the period-lock guard
(count_unbooked_in_period), gnubok_vat_close_check, the Accounted://attention resource and the data_status block on
the MCP report tools.

A bank row counts when it is not ignored, not triaged as private, and not anchored to any verifikat. Two legs:

  untriaged:         is_business IS NULL AND is_ignored = false. Never triaged (also the Att göra "att bokföra"
                     badge predicate, served by idx_transactions_company_unbooked).
  business_unbooked: is_business = true AND is_ignored = false and no verifikat anywhere. "Already has a verifikat"
                     is NOT journal_entry_id IS NOT NULL alone: bulk-booked (transaction_voucher_links) and
                     multi-allocated (invoice_payments / supplier_invoice_payments) rows keep journal_entry_id NULL
                     while anchored to a real verifikat (is_booked.py, SQL mirror public.is_transaction_booked).

is_business = false (private) and is_ignored = true never count: there is nothing to bokföra.

Every read runs in a savepoint and a failure raises, so a caller can fail closed: never 0 for a check that did not
run.
"""

from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields, error_message


class UnbookedBankTransactions(TypedDict):
  total: int
  untriaged: int
  business_unbooked: int


# PostgREST rejected very long URLs, so Accounted chunked its `.in()` lists; the chunking is kept so the statements
# stay as many and as large as Accounted's.
ANCHOR_LOOKUP_CHUNK = 200
ANCHOR_TABLES = ("transaction_voucher_links", "invoice_payments", "supplier_invoice_payments")

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))


def _message(err: DBAPIError) -> str:
  """The PostgREST error's `message`: the server's text, without SQLAlchemy's `[SQL: ...]` suffix."""
  fields = database_error_fields(err)
  return str(fields["message"]) if fields is not None else error_message(err)


def _range_sql(params: dict[str, Any], from_date: str | None, to_date: str | None) -> str:
  sql = ""
  if from_date:
    sql += " AND date >= CAST(CAST(:from_date AS text) AS date)"
    params["from_date"] = from_date
  if to_date:
    sql += " AND date <= CAST(CAST(:to_date AS text) AS date)"
    params["to_date"] = to_date
  return sql


async def count_unbooked_bank_transactions(
  session: AsyncSession, company_id: UUID | str, *, from_date: str | None = None, to_date: str | None = None
) -> UnbookedBankTransactions:
  """countUnbookedBankTransactions: the company's unbooked bank transactions, optionally inside the inclusive
  YYYY-MM-DD range on transactions.date, as {total, untriaged, business_unbooked}. Raises on any query failure."""
  params: dict[str, Any] = {"c": str(company_id)}
  range_sql = _range_sql(params, from_date, to_date)

  # Sequential on purpose, as in the TS: the untriaged leg is a single indexed head count.
  try:
    async with session.begin_nested():
      untriaged = (
        await session.execute(
          text(f"SELECT count(*) FROM transactions WHERE company_id = CAST(:c AS uuid) AND is_business IS NULL AND is_ignored = false{range_sql}"),
          params,
        )
      ).scalar_one()
  except DBAPIError as err:
    raise RuntimeError(f"untriaged transaction count failed: {_message(err)}") from err

  # One statement, not Accounted's 1000-row pages: SQLAlchemy has no PostgREST cap. Ordered on id as the pages were.
  try:
    async with session.begin_nested():
      candidate_ids = [
        str(row.id)
        for row in await session.execute(
          text(f"""
            SELECT id FROM transactions
             WHERE company_id = CAST(:c AS uuid) AND is_business = true AND is_ignored = false AND journal_entry_id IS NULL{range_sql}
             ORDER BY id
          """),
          params,
        )
      ]
  except DBAPIError as err:
    raise RuntimeError(f"business transaction lookup failed: {_message(err)}") from err

  untriaged = int(untriaged or 0)
  if not candidate_ids:
    return {"total": untriaged, "untriaged": untriaged, "business_unbooked": 0}

  anchored = await fetch_anchored_transaction_ids(session, company_id, candidate_ids)
  business_unbooked = len([i for i in candidate_ids if i not in anchored])
  return {"total": untriaged + business_unbooked, "untriaged": untriaged, "business_unbooked": business_unbooked}


async def fetch_anchored_transaction_ids(session: AsyncSession, company_id: UUID | str, transaction_ids: list[str]) -> set[str]:
  """fetchAnchoredTransactionIds: the subset of `transaction_ids` anchored to a verifikat through a payment allocation
  or a voucher link (the anchors journal_entry_id does not show), scoped to the company as defense in depth. Raises
  on a failed lookup.

  Accounted ran the three tables in parallel, each table's chunks in turn (at most one request in flight per table).
  One AsyncSession runs one statement at a time, so here every table's chunks run in turn, table after table."""
  anchored: set[str] = set()
  if not transaction_ids:
    return anchored
  ids = [str(i) for i in transaction_ids]
  chunks = [ids[i : i + ANCHOR_LOOKUP_CHUNK] for i in range(0, len(ids), ANCHOR_LOOKUP_CHUNK)]
  for table in ANCHOR_TABLES:
    for chunk in chunks:
      try:
        async with session.begin_nested():
          rows = (
            await session.execute(
              text(f"SELECT transaction_id FROM {table} WHERE company_id = CAST(:c AS uuid) AND transaction_id = ANY(:ids)").bindparams(_IDS),
              {"c": str(company_id), "ids": chunk},
            )
          ).all()
      except DBAPIError as err:
        raise RuntimeError(f"{table} anchor lookup failed: {_message(err)}") from err
      for row in rows:
        if row.transaction_id:
          anchored.add(str(row.transaction_id))
  return anchored
