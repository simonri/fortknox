"""Match an income bank row to the ROT/RUT begäran Skatteverket paid with it (port of
src/lib/invoices/rot-rut-match-transaction.ts).

One writer for two callers: the dashboard route POST /transactions/{id}/match-rot-rut-payout and the MCP commit executor
for settle_rot_rut_payout (gnubok_settle_rot_rut_payout). Both need the same pre-flight (income, SEK, not already
booked, the row's own cash account) before the settle service; keeping it here means a guard added for one surface is a
guard on the other.

Amount, date and bank account come from the bank row and the row is linked to the voucher in the same call, so the
payout can never be booked twice (once by settle, once by categorising the bank row). Several begäran in one transfer
(#2239) book ONE voucher with one 1513 credit per begäran.

Outcome: {ok: True, journalEntryId, amount, fullyPaid, requests, request?} | {ok: False, kind: 'code', code, details?}
| {ok: False, kind: 'error', error, stage: 'fetch' | 'book' | 'update', journalEntryId?} (at stage 'update' the voucher
is posted and journalEntryId names it).
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import settlement_account
from api.bookkeeping.rows import pg_row
from api.invoices import rot_rut_settle
from api.transactions.is_booked import assert_transaction_bookable

# transaction_voucher_links rides along: a row bulk-booked into a samlingsverifikat carries journal_entry_id = NULL and
# must still refuse.
_TRANSACTION = """
  SELECT t.id, t.date, t.amount, t.currency, t.journal_entry_id, t.reconciliation_method, t.is_ignored, t.cash_account_id,
         COALESCE((SELECT json_agg(json_build_object('journal_entry_id', l.journal_entry_id, 'role', l.role))
                     FROM transaction_voucher_links l WHERE l.transaction_id = t.id), '[]'::json) AS transaction_voucher_links
    FROM transactions t
   WHERE t.id = CAST(CAST(:id AS text) AS uuid) AND t.company_id = CAST(:c AS uuid)
"""


async def match_transaction_to_rot_rut_payout(session: AsyncSession, user_id: Any, company_id: Any, params: Mapping[str, Any], log: Any) -> dict[str, Any]:
  """params: transactionId, requestIds (1..n begäran; duplicates collapse)."""
  payout_request_ids = list(dict.fromkeys(params["requestIds"]))
  if not payout_request_ids:
    return {"ok": False, "kind": "code", "code": "ROT_RUT_REQUEST_NOT_FOUND"}

  try:
    async with session.begin_nested():
      row = (await session.execute(text(_TRANSACTION), {"id": str(params["transactionId"]), "c": str(company_id)})).mappings().first()
  except DBAPIError:
    row = None
  if row is None:
    return {"ok": False, "kind": "code", "code": "TX_CATEGORIZE_TX_NOT_FOUND"}
  transaction = pg_row(row)

  if not (transaction["amount"] > 0):
    return {"ok": False, "kind": "code", "code": "ROT_RUT_MATCH_NOT_INCOME", "details": {"amount": transaction["amount"]}}

  if (transaction["currency"] or "SEK").upper() != "SEK":
    return {"ok": False, "kind": "code", "code": "ROT_RUT_MATCH_CURRENCY", "details": {"currency": transaction["currency"]}}

  # A posted pointer or bank_line link refuses, a pointer left behind by a storno does not (issue #988), and an ignored
  # row is refused before the voucher posts: its link could not land. Banking's decide_bank_row_rebooking (port/banking)
  # replaces these two reads when it lands (FOLLOWUPS).
  if transaction["is_ignored"]:
    return {"ok": False, "kind": "code", "code": "BANK_ROW_IGNORED", "details": {"existingJournalEntryId": None}}
  verdict = await assert_transaction_bookable(session, company_id, transaction)
  if not verdict["ok"]:
    return {
      "ok": False,
      "kind": "code",
      "code": "BANK_ROW_READ_FAILED" if verdict["via"] == "read_error" else "ROT_RUT_MATCH_TX_ALREADY_LINKED",
      "details": {"existingJournalEntryId": verdict["journalEntryId"]},
    }

  # Debit the cash account THIS transaction belongs to, never a company-wide default (mirrors match-supplier-invoice).
  bank_account = await settlement_account.resolve_settlement_account(session, company_id, transaction["cash_account_id"], log)

  # Shared by both shapes: amount, date and account come from the bank row; the link CAS locks on the pointer read
  # above (None for a free row, or the stale pointer of a reversed entry the guard let through).
  settle_params = {
    "paymentDate": transaction["date"],
    "amount": transaction["amount"],
    "bankAccount": bank_account,
    "transactionId": params["transactionId"],
    "previousJournalEntryId": transaction["journal_entry_id"],
  }

  if len(payout_request_ids) == 1:
    outcome = await rot_rut_settle.settle_rot_rut_payout_request(session, user_id, company_id, {"requestId": payout_request_ids[0], **settle_params})
    if not outcome["ok"]:
      return outcome
    return {
      "ok": True,
      "journalEntryId": outcome["journalEntryId"],
      "amount": outcome["amount"],
      "fullyPaid": outcome["fullyPaid"],
      "requests": [outcome["request"]],
      "request": outcome["request"],
    }

  outcome = await rot_rut_settle.settle_rot_rut_payout_request_set(session, user_id, company_id, {"requestIds": payout_request_ids, **settle_params})
  if not outcome["ok"]:
    return outcome
  return {"ok": True, "journalEntryId": outcome["journalEntryId"], "amount": outcome["amount"], "fullyPaid": True, "requests": outcome["requests"]}
