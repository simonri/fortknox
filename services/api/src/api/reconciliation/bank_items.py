"""Port of the `get_bank_reconciliation_items` RPC (20261023094100; db_objects: reconciliation, python_service): the
bank rows of one account's window, bucketed as get_bank_reconciliation_facts counts them, and on request its ledger
side. The open rows come whole, the matched ones as the slice asked for.

Tenancy: SECURITY INVOKER in Accounted, so a signed-in caller who is no member reads an empty company
(bank_facts.readable_company).
"""

from datetime import date
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.account_ib_floor import account_ib_floor
from api.reconciliation import candidates, db
from api.reconciliation.bank_facts import BANK_ROWS_IN_SCOPE, INDEXED_ENTRIES, LINKED_ENTRIES, readable_company

type Row = dict[str, Any]


class BankItemRead(TypedDict):
  # Every row of the window that is not matched: ignored or open, newest first.
  open_rows: list[Row]
  matched_count: int
  # The requested slice of the matched rows, newest first.
  matched_rows: list[Row]
  # The first day the bank side covers on this account (crm#1221), ignored rows included. Read with the ledger side.
  history_start: str | None
  ledger_lines: list[Row]
  fiscal_year_starts: list[str]


_COLUMNS = """
  t.id, t.date, t.description, t.merchant_name, t.amount, t.currency, t.journal_entry_id, t.potential_journal_entry_id,
  t.potential_match_method, t.potential_match_confidence, t.is_ignored, t.reconciliation_method
"""


def _rows_sql(*, indexed: bool) -> str:
  """A linked row belongs to the window of its verifikat: the latest, among its pointer and its voucher links, with a
  line on the account. The first link names the verifikat of a row without a pointer, bank_line anchors first."""
  return f"""
    WITH tx AS MATERIALIZED (
      SELECT t.id, t.date, t.journal_entry_id, t.is_ignored FROM public.transactions t WHERE {BANK_ROWS_IN_SCOPE}
    ),
    links AS MATERIALIZED (
      SELECT l.id, l.transaction_id, l.journal_entry_id, l.role, l.created_at
      FROM public.transaction_voucher_links l
      WHERE l.company_id = CAST(:company_id AS uuid)
    ),
    bank_entries AS MATERIALIZED ({INDEXED_ENTRIES if indexed else LINKED_ENTRIES}),
    link_anchor AS (
      SELECT k.transaction_id, max(be.entry_date) AS entry_date
      FROM links k
      JOIN bank_entries be ON be.id = k.journal_entry_id
      GROUP BY k.transaction_id
    ),
    unbooked AS MATERIALIZED (
      SELECT u.id FROM public.unbooked_bank_rows u WHERE u.company_id = CAST(:company_id AS uuid)
    ),
    first_link AS (
      SELECT DISTINCT ON (k.transaction_id) k.transaction_id, k.journal_entry_id
      FROM links k
      ORDER BY k.transaction_id, (k.role <> 'bank_line'), k.created_at, k.id
    ),
    listed AS (
      SELECT tx.id, tx.date, tx.journal_entry_id, tx.is_ignored,
             ub.id IS NULL AS linked,
             fl.journal_entry_id AS first_link_id,
             CASE WHEN ub.id IS NULL THEN coalesce(greatest(bp.entry_date, la.entry_date), tx.date) ELSE tx.date END AS anchor_date
      FROM tx
      LEFT JOIN unbooked ub ON ub.id = tx.id
      LEFT JOIN bank_entries bp ON bp.id = tx.journal_entry_id
      LEFT JOIN link_anchor la ON la.transaction_id = tx.id
      LEFT JOIN first_link fl ON fl.transaction_id = tx.id
    ),
    member AS MATERIALIZED (
      SELECT x.id, x.date, x.is_ignored, x.linked,
             CASE WHEN x.linked THEN coalesce(x.journal_entry_id, x.first_link_id) END AS linked_journal_entry_id
      FROM listed x
      WHERE x.anchor_date >= coalesce(CAST(:lo AS date), '-infinity'::date)
        AND x.anchor_date <= coalesce(CAST(:hi AS date), 'infinity'::date)
    ),
    counts AS (
      SELECT count(*) FILTER (WHERE NOT m.is_ignored AND m.linked) AS matched_count,
             count(*) FILTER (WHERE m.is_ignored OR NOT m.linked) AS open_count
      FROM member m
    ),
    picked AS (
      SELECT m.*, false AS matched_slice
      FROM member m
      WHERE m.is_ignored OR NOT m.linked
      UNION ALL
      SELECT s.*, true
      FROM (
        SELECT m.*
        FROM member m
        WHERE NOT m.is_ignored AND m.linked
        ORDER BY m.date DESC, m.id
        OFFSET greatest(CAST(:matched_offset AS bigint), 0)
        LIMIT greatest(
          CAST(:matched_limit AS bigint) - CASE WHEN CAST(:matched_after_open AS boolean) THEN (SELECT c.open_count FROM counts c) ELSE 0 END,
          0
        )
      ) s
    )
    SELECT c.matched_count, p.matched_slice, p.linked, p.linked_journal_entry_id, {_COLUMNS}
    FROM counts c
    LEFT JOIN picked p ON true
    LEFT JOIN public.transactions t ON t.id = p.id AND t.company_id = CAST(:company_id AS uuid)
    ORDER BY p.date DESC, p.id
  """


async def get_bank_reconciliation_items(
  session: AsyncSession,
  company_id: Any,
  account_number: str,
  currency: str,
  cash_account_id: str | None,
  include_unassigned: bool,
  date_from: str | None,
  date_to: str | None,
  *,
  with_rows: bool,
  with_ledger: bool,
  matched_offset: int = 0,
  matched_limit: int = 0,
  matched_after_open: bool = False,
) -> BankItemRead:
  """The RPC's answer over the window get_bank_reconciliation_facts counts: an opening balance inside it restates
  everything before it, on both sides. `matched_after_open` shortens the matched slice by the open rows, which the
  listing shows first. A failed read raises."""
  read: BankItemRead = {"open_rows": [], "matched_count": 0, "matched_rows": [], "history_start": None, "ledger_lines": [], "fiscal_year_starts": []}
  company, days_ready = await readable_company(session, company_id)
  lo = date.fromisoformat(date_from) if date_from else None
  hi = date.fromisoformat(date_to) if date_to else None
  ib = await account_ib_floor(session, UUID(company), account_number, hi)
  if ib and (lo is None or ib.floor_date >= lo):
    lo = ib.floor_date
  params: dict[str, Any] = {
    "company_id": company,
    "currency": currency,
    "cash_account_id": cash_account_id or None,
    "include_unassigned": include_unassigned,
  }

  if with_rows:
    found = await db.rows(
      session,
      _rows_sql(indexed=days_ready),
      {
        **params,
        "account_number": account_number,
        "lo": lo,
        "hi": hi,
        "matched_offset": matched_offset,
        "matched_limit": matched_limit,
        "matched_after_open": matched_after_open,
      },
    )
    read["matched_count"] = found[0]["matched_count"]
    for row in found:
      if row["id"] is None:
        continue
      del row["matched_count"]
      (read["matched_rows"] if row.pop("matched_slice") else read["open_rows"]).append(row)

  if with_ledger:
    first = await db.one(session, f"SELECT min(t.date) AS history_start FROM public.transactions t WHERE {BANK_ROWS_IN_SCOPE}", params)
    assert first is not None
    read["history_start"] = first["history_start"]
    read["ledger_lines"] = await candidates.read_unlinked_lines(session, company, account_number, lo, hi)
    if read["ledger_lines"]:
      starts = await db.rows(session, "SELECT period_start FROM public.fiscal_periods WHERE company_id = CAST(:c AS uuid)", {"c": company})
      read["fiscal_year_starts"] = [r["period_start"] for r in starts]
  return read
