"""Allocate one bank transaction across N customer OR N supplier invoices (port of src/lib/transactions/match-batch.ts,
ported early by banking.api.02): one combined verifikat (samlingsverifikation) and N payment rows, built atomically by
the match_batch_allocate RPC (reconciliation's).

One implementation behind the dashboard route and the v1 operation. Rules, in order (the dashboard's order, pinned by
its tests):
  1. only fakturor carry a receivable: a proforma or quote is refused (the RPC gates on status alone);
  2. already-explained guard: posted vouchers that already book this bank row refuse the batch unless force=true
     names exactly that set;
  3. kontantmetoden: an invoice with no booking yet cannot be cleared off 1510/2440;
  4. the RPC: tenant scope, direction, sums, periods, locks.

A dry run runs 1-3, then reads the transaction and the invoices and projects the verifikat the RPC would post. It
writes nothing: no RPC, no events, no behandlingshistorik.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.common.error_messages import get_error_message
from api.currency.currency_utils import is_kronor_currency
from api.invoices import service as invoices
from api.invoices.service import OperationOutcome
from api.money import from_double, round_ore_double, to_double
from api.reconciliation import service as reconciliation
from api.transactions.batch_allocation_events import emit_batch_allocation_events

_TOLERANCE = 0.005


def allocation_total_gate(allocation_amounts: Sequence[Any], transaction_amount: Any) -> dict[str, Any]:
  """match-batch.ts's allocation total check, in the TS's doubles: `roundOre(allocations.reduce((sum, a) => sum +
  a.amount, 0))` against `Math.abs(transaction.amount)` with 0.005 tolerance either way. Summing as exact Decimals
  would round [0.035, 0.3] to 0.34 where the TS got 0.33. `code` is the refusal (or None), and the two amounts are
  the details' values as the TS's numbers printed them."""
  total = 0.0
  for amount in allocation_amounts:
    total += to_double(amount)
  total_allocated = round_ore_double(total)
  tx_abs = abs(to_double(transaction_amount))
  code: str | None = None
  if total_allocated - tx_abs > _TOLERANCE:
    code = "BATCH_AMOUNT_EXCEEDS_TX"
  elif tx_abs - total_allocated > _TOLERANCE:
    code = "BATCH_AMOUNT_BELOW_TX"
  return {"code": code, "total_allocated": from_double(total_allocated), "transaction_amount": from_double(tx_abs)}


def _failed(error: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


def _refused(code: str, details: Any = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details)


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  async with session.begin_nested():
    return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


def _plain_allocations(allocations: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The allocations as the JSON the RPC receives (ids as text)."""
  out = []
  for a in allocations:
    item = dict(a)
    for key in ("invoice_id", "supplier_invoice_id"):
      if item.get(key) is not None:
        item[key] = str(item[key])
    out.append(item)
  return out


async def match_transaction_batch(
  session: AsyncSession, company_id: Any, user_id: Any, log: Any, transaction_id: str, body: Mapping[str, Any], *, dry_run: bool = False, via: str | None = None
) -> OperationOutcome:
  """matchTransactionBatch: `ok` with `data` (MatchBatchResult) or, on a dry run, `preview`; else a failure."""
  tx_log = log.bind(transactionId=transaction_id)
  allocations = _plain_allocations(list(body["allocations"]))

  # 1. Only fakturor carry a receivable.
  customer_invoice_ids = list(dict.fromkeys(a["invoice_id"] for a in allocations if a.get("kind") == "customer_invoice" and a.get("invoice_id")))
  if customer_invoice_ids:
    try:
      doc_rows = await _rows(
        session,
        "SELECT id, document_type FROM invoices WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c",
        {"ids": customer_invoice_ids, "c": company_id},
      )
    except DBAPIError as e:
      tx_log.error("match-batch: document lookup failed", error=str(e.orig))
      return _failed(e)
    offender = next((r for r in doc_rows if r.get("document_type") and r["document_type"] != "invoice"), None)
    if offender:
      return _refused("MATCH_INVOICE_NOT_INVOICE_TYPE", {"invoiceId": offender["id"], "documentType": offender["document_type"]})

  # 2. Already-explained guard (issue #2294). Fail-open on a detection error without force; with force the override
  # cannot be re-verified and is refused.
  override = {"force": body.get("force"), "expected_journal_entry_ids": [str(i) for i in body.get("expected_journal_entry_ids") or []]}

  def on_detect_error(err: Any) -> None:
    tx_log.warning("match-batch: explaining-voucher detection failed", error=str(err))

  explained = await invoices.guard_already_explained(session, str(company_id), transaction_id, override, {"onDetectError": on_detect_error})
  if explained["status"] == "blocked":
    return _refused("BATCH_TX_POSSIBLE_DUPLICATE", invoices.already_explained_details(explained))
  if explained["status"] == "unverifiable":
    return _refused("BATCH_TX_EXPLAINED_CHECK_FAILED", {"reason": "detector_failed", "force_rejected": True})

  # 3. Kontantmetoden. Fail closed on a lookup error: booking the wrong shape is worse than a retry.
  cash_check = await invoices.find_cash_method_unbooked_allocations(session, str(company_id), allocations)
  if not cash_check["ok"]:
    tx_log.error("match-batch: kontantmetoden check failed", error=str(cash_check.get("error")))
    # The lookup's own error (a PostgREST error object in the TS), through errorResponse as thrown.
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=cash_check.get("error"))
  if cash_check["unbooked"]:
    return _refused("BATCH_CASH_METHOD_UNBOOKED_INVOICE", {"invoices": cash_check["unbooked"]})

  if dry_run:
    return await _preview_match_batch(session, company_id, log, transaction_id, allocations, explained["status"] == "overridden")

  if explained["status"] == "overridden":
    tx_log.warning(
      "match-batch: already-explained guard bypassed",
      reason="force=true",
      journalEntryIds=[v["journal_entry_id"] for v in explained["set"]["vouchers"]],
      userId=str(user_id),
    )

  # 4. The RPC is the atomicity boundary.
  try:
    result = await reconciliation.match_batch_allocate(session, transaction_id, allocations, str(company_id))
  except Exception as err:
    tx_log.error("match_batch_allocate RPC error", error=str(err))
    return _refused("BATCH_RPC_FAILED", {"message": get_error_message(err)})
  if not result or not result.get("ok"):
    return _refused((result or {}).get("code") or "BATCH_RPC_FAILED", (result or {}).get("details"))

  # One set of events per allocation, shared with the MCP executor so the doors cannot drift. Best-effort.
  await emit_batch_allocation_events(
    session, {"companyId": str(company_id), "userId": str(user_id), "transactionId": transaction_id, "allocations": result["allocations"]}, tx_log
  )

  # Every allocation settled in full retires its suggestion pointer from the company's OTHER transactions (#1259).
  await invoices.clear_settled_batch_allocation_suggestions(session, str(company_id), result["allocations"], transaction_id)

  # The override was acted on: durable behandlingshistorik record.
  if explained["status"] == "overridden":

    def on_error(err: Any) -> None:
      tx_log.warning("match-batch: failed to record override behandlingshistorik", error=str(err))

    await invoices.record_explained_override(
      session, str(company_id), transaction_id, explained["set"], {"actor": {"type": "user", "id": str(user_id)}, "via": via or "dashboard_force"}, on_error
    )

  return OperationOutcome(
    ok=True,
    data={
      "journal_entry_id": result["journal_entry_id"],
      "voucher_series": result["voucher_series"],
      "voucher_number": result["voucher_number"],
      "allocations": result["allocations"],
      "total_allocated": result["total_allocated"],
      "leftover": result["leftover"],
    },
  )


async def _preview_match_batch(
  session: AsyncSession, company_id: Any, log: Any, transaction_id: str, allocations: list[dict[str, Any]], overridden: bool
) -> OperationOutcome:
  """The dry run past the three guards: the RPC's own refusals that can be answered from reads, then the verifikat it
  would post. Period locks and invoice status are re-checked by the RPC at commit."""
  try:
    found = await _rows(
      session,
      "SELECT id, amount, currency, date, journal_entry_id, cash_account_id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c",
      {"id": transaction_id, "c": company_id},
    )
  except DBAPIError as e:
    return _failed(e)
  if not found:
    return _refused("BATCH_TX_NOT_FOUND")
  transaction = found[0]
  if transaction["journal_entry_id"]:
    return _refused("BATCH_TX_ALREADY_BOOKED")
  amount = Decimal(str(transaction["amount"]))
  if amount == 0:
    return _refused("BATCH_TX_ZERO_AMOUNT")

  # The RPC's refusal at commit (match_batch_allocate): every row a batch settles is kronor.
  if not is_kronor_currency(transaction["currency"]):
    return _refused("BATCH_FOREIGN_CURRENCY", {"currency": transaction["currency"]})

  is_customer = allocations[0]["kind"] == "customer_invoice"
  if (is_customer and amount <= 0) or (not is_customer and amount >= 0):
    return _refused("BATCH_DIRECTION_MISMATCH")

  ids = list(dict.fromkeys(a["invoice_id"] if a["kind"] == "customer_invoice" else a["supplier_invoice_id"] for a in allocations))
  table = "invoices" if is_customer else "supplier_invoices"
  try:
    rows = await _rows(
      session,
      f"SELECT id, currency, exchange_rate, remaining_amount, total FROM {table} WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c",
      {"ids": ids, "c": company_id},
    )
  except DBAPIError as e:
    return _failed(e)
  invoices_by_id = {r["id"]: r for r in rows}
  missing = [i for i in ids if i not in invoices_by_id]
  if missing:
    return _refused("BATCH_INVOICE_NOT_FOUND" if is_customer else "BATCH_SUPPLIER_INVOICE_NOT_FOUND", {"missing": missing})

  gate = allocation_total_gate([a["amount"] for a in allocations], transaction["amount"])
  if gate["code"] is not None:
    return _refused(gate["code"], {"total_allocated": gate["total_allocated"], "transaction_amount": gate["transaction_amount"]})
  total_allocated = gate["total_allocated"]

  # The bank leg the RPC posts: capture_bank_booking_context's account for this row (issue #3097).
  currency = transaction["currency"] if transaction["currency"] is not None else "SEK"
  try:
    bank_account = await resolve_settlement_account(session, company_id, transaction["cash_account_id"], log, currency)
  except Exception as err:
    return _failed(err)
  expected = invoices.build_batch_allocation_preview(
    {
      "transaction": {"amount": transaction["amount"], "date": transaction["date"]},
      "bankAccount": bank_account,
      "allocations": allocations,
      "invoices": invoices_by_id,
    }
  )
  preview: dict[str, Any] = {
    "transaction_id": transaction["id"],
    "transaction_amount": transaction["amount"],
    "transaction_currency": currency,
    "allocations_count": len(allocations),
    "allocations_kind": "customer_invoice" if is_customer else "supplier_invoice",
    "total_allocated": total_allocated,
    "expected_entry_date": expected["entry_date"],
    "expected_description": expected["description"],
    "expected_lines": expected["lines"],
    "expected_lines_balanced": expected["balanced"],
    "expected_fx": expected["fx"],
  }
  if overridden:
    preview["already_explained_override"] = True
  return OperationOutcome(ok=True, dry_run=True, preview=preview)
