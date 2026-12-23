"""A hand-made bank row whose verifikat books no bank line (PH 214; port of src/lib/transactions/stale-bank-anchor.ts).

Before the bank-anchor guard (assert_bank_anchor_journal) a row could be booked with a verifikat that has no line on the
row's bank account in the bank's direction: a webshop sale typed in as a transaction and booked on the payment
provider's clearing account (1580) instead of the bank. The verifikat is right; the row is the wrong part: it is no
movement on the bank at all, yet the reconciliation counts it on the bank side while nothing on the ledger answers it.

Such a row could not be unlinked (the link is its booking, PH 194), ignored or deleted (booked), and storno would void
a correct verifikat. Ignoring it is the honest way out. Only rows the user created qualify: a feed or bank-file row is
money that moved, so its verifikat is the part to correct, never the row to drop (api.transactions.origin).
"""

from collections.abc import Mapping, Sequence
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.settlement_account import resolve_settlement_account
from api.reconciliation import db
from api.transactions.origin import is_imported_transaction

log = structlog.get_logger("transactions.stale-bank-anchor")

# One settlement account per (cash account, currency).
type _SettlementKey = tuple[str | None, str]


def _settlement_key(row: Mapping[str, Any]) -> _SettlementKey:
  currency = row.get("currency")
  return (row.get("cash_account_id"), "SEK" if currency is None else currency)


def _books_bank_line(lines: Sequence[Mapping[str, Any]], row: Mapping[str, Any], account: str) -> bool:
  amount = db.num(row["amount"])
  for line in lines:
    if line["journal_entry_id"] != row["journal_entry_id"] or line["account_number"] != account:
      continue
    debit, credit = db.num(line["debit_amount"]) > 0, db.num(line["credit_amount"]) > 0
    if credit if amount < 0 else debit if amount > 0 else credit or debit:
      return True
  return False


async def find_stale_bank_anchors(session: AsyncSession, company_id: Any, rows: Sequence[Mapping[str, Any]]) -> set[str]:
  """findStaleBankAnchors: the ids among `rows` whose pointer names a posted verifikat with no line on the row's
  settlement account in the bank's direction, on a row the user created, with no other anchor: no invoice on the row,
  no voucher link, no payment allocation. Rows carry id, journal_entry_id, cash_account_id, currency, amount,
  bank_connection_id, import_source, invoice_id and supplier_invoice_id. Any read that fails leaves its rows out: a row
  that is not offered the way out keeps today's refusal."""
  candidates = [
    row for row in rows if row.get("journal_entry_id") and not row.get("invoice_id") and not row.get("supplier_invoice_id") and not is_imported_transaction(row)
  ]
  if not candidates:
    return set()

  # The settlement account the guard checks: the row's cash account, else the only enabled account in its currency,
  # else 1930.
  settlement: dict[_SettlementKey, str | None] = {}
  for row in candidates:
    key = _settlement_key(row)
    if key in settlement:
      continue
    try:
      async with session.begin_nested():
        settlement[key] = await resolve_settlement_account(session, company_id, key[0], log, key[1])
    except Exception:
      settlement[key] = None

  accounts = list(dict.fromkeys(a for a in settlement.values() if a))
  company = {"c": str(company_id)}
  posted = await db.guarded(
    session,
    lambda: db.rows(
      session,
      "SELECT id FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND status = 'posted'",
      {**company, "ids": list(dict.fromkeys(row["journal_entry_id"] for row in candidates))},
    ),
    [],
  )
  posted_ids = {e["id"] for e in posted}
  if not posted_ids or not accounts:
    return set()
  lines = await db.guarded(
    session,
    lambda: db.rows(
      session,
      """
      SELECT journal_entry_id, account_number, debit_amount, credit_amount FROM journal_entry_lines
       WHERE journal_entry_id = ANY(CAST(:ids AS uuid[])) AND account_number = ANY(:accounts)
      """,
      {"ids": sorted(posted_ids), "accounts": accounts},
    ),
    None,
  )
  if lines is None:
    return set()

  found = [
    row["id"]
    for row in candidates
    if (account := settlement[_settlement_key(row)]) and row["journal_entry_id"] in posted_ids and not _books_bank_line(lines, row, account)
  ]
  if not found:
    return set()

  # A row also anchored elsewhere is not this shape: its other anchor keeps it.
  anchored = await db.guarded(
    session,
    lambda: db.rows(
      session,
      """
      SELECT transaction_id FROM transaction_voucher_links WHERE company_id = CAST(:c AS uuid) AND transaction_id = ANY(CAST(:ids AS uuid[]))
      UNION SELECT transaction_id FROM invoice_payments WHERE transaction_id = ANY(CAST(:ids AS uuid[]))
      UNION SELECT transaction_id FROM supplier_invoice_payments WHERE transaction_id = ANY(CAST(:ids AS uuid[]))
      """,
      {**company, "ids": found},
    ),
    None,
  )
  if anchored is None:
    return set()
  return set(found) - {row["transaction_id"] for row in anchored}
