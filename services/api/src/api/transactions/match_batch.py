"""Allocate one bank transaction across N customer OR N supplier invoices (port of src/lib/transactions/match-batch.ts,
ported early by banking.api.02): one combined verifikat (samlingsverifikation) and N payment rows, built atomically by
the match_batch_allocate RPC (reconciliation's).

One implementation behind the dashboard route and the v1 operation. Rules, in order (the dashboard's order, pinned by
its tests):
  1. only fakturor carry a receivable: a proforma or quote is refused (the RPC gates on status alone), and so is a
     credit note or an original with an active credit note, as on the single match (invoice_document_refusal);
  1b. the row: already booked or ignored is refused by the gate every booking door asks (decide_bank_row_rebooking);
  1c. a foreign row is refused: the verifikat's columns are kronor and neither this door nor the RPC reads its SEK;
  2. already-explained guard: posted vouchers that already book this bank row refuse the batch unless force=true
     names exactly that set;
  3. kontantmetoden: an invoice with no booking yet cannot be cleared off 1510/2440; one supplier invoice paid by the
     whole row is booked by the single bank match instead (invoices.batch_cash_single_supplier);
  3b. faktureringsmetoden with defer_invoice_booking: a supplier invoice registered without its verifikat is booked first
     by the Bokför step, right before the RPC (supplier_invoices.registration_first); its dry run runs here, so a refusal
     refuses the batch before anything is written;
  3s. the same for a customer invoice sent without its verifikat (invoices.sale_first);
  4. the RPC: tenant scope, direction, sums, periods, locks.

A batch is all customer or all supplier invoices (the RPC refuses a mix), so at most one of 3b and 3s books anything;
both run, registrations first.

A dry run runs 1-3s, then reads the transaction, the invoices and what the ledger carries for a foreign one and projects
the verifikat the RPC would post, with the registrations and sales booked before it. It writes nothing: no RPC, no
events, no behandlingshistorik.

Still at the previous pin (banking.delta.19): the kontantmetoden cash lines of 3, the fee, supplier debt and customer
receivable rows, and the posting port's business events.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.fx_settlement import fx_deviation_too_large
from api.bookkeeping.ledger_carried_sek import carried_sek_of, cleared_sek
from api.bookkeeping.rows import pg_row
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.common.error_messages import get_error_message
from api.common.structured_errors import get_error_entry
from api.currency.currency_utils import is_kronor_currency
from api.invoices import batch_cash_single_supplier, sale_first
from api.invoices import service as invoices
from api.invoices.already_explained_guard import describe_explaining_set
from api.invoices.service import OperationOutcome
from api.money import from_double, round_ore_double, to_double
from api.reconciliation import service as reconciliation
from api.supplier_invoices import registration_first
from api.transactions.batch_allocation_events import emit_batch_allocation_events
from api.transactions.inbox_underlag import propagate_underlag_for_booked_transaction
from api.transactions.invoice_document_refusal import invoice_document_refusal
from api.transactions.is_booked import bank_row_refusal_code, decide_bank_row_rebooking_by_id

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


def _refused(code: str, details: Any = None, message_sv: str | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details, message_sv=message_sv)


@dataclass(frozen=True, slots=True)
class _Guard:
  """What the rules before the dry run's own reads found. `overridden_by` names the vouchers a forced already-explained
  guard was bypassed for; `detect_failed` says it could not run, so the approver never takes it for a clean check."""

  overridden_by: str | None
  detect_failed: bool
  registrations: list[dict[str, Any]]
  sales: list[sale_first.SaleFirstPlan]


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


def single_supplier_allocation(body: Mapping[str, Any]) -> Mapping[str, Any] | None:
  """singleSupplierAllocation: the one supplier allocation a kontantmetoden batch hands to the single bank match (PH 243),
  one supplier invoice with no fee or debt rows; None for any other shape."""
  if len(body["allocations"]) != 1 or body.get("fees") or body.get("supplier_debts"):
    return None
  allocation = body["allocations"][0]
  if allocation.get("kind") != "supplier_invoice" or not allocation.get("supplier_invoice_id"):
    return None
  return allocation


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
        """
        SELECT i.id, i.document_type, i.credited_invoice_id, i.total,
               COALESCE((
                 SELECT json_agg(json_build_object('id', cn.id, 'status', cn.status, 'creation_complete', cn.creation_complete))
                 FROM invoices cn WHERE cn.credited_invoice_id = i.id
               ), '[]'::json) AS credit_notes
        FROM invoices i WHERE i.id = ANY(CAST(:ids AS uuid[])) AND i.company_id = :c
        """,
        {"ids": customer_invoice_ids, "c": company_id},
      )
    except DBAPIError as e:
      tx_log.error("match-batch: document lookup failed", error=str(e.orig))
      return _failed(e)
    for row in doc_rows:
      refusal = invoice_document_refusal(row)
      if refusal:
        return _refused(refusal["code"], {"invoiceId": row["id"], **(refusal.get("details") or {})})

  # 1b. A row already booked or ignored, on a dry run and a commit alike and before a sale or registration is booked for
  # it. A row that is not there is the RPC's refusal, and the dry run's.
  rebooking = await decide_bank_row_rebooking_by_id(session, company_id, transaction_id, replace=False)
  if rebooking["outcome"] == "refuse":
    return _refused(
      bank_row_refusal_code(rebooking, "BATCH_TX_ALREADY_BOOKED"),
      {"journal_entry_id": rebooking["journalEntryId"], "voucher": rebooking["voucher"], "via": rebooking["via"], "undo": rebooking["undo"]},
    )

  # 1c. A foreign row, before a sale or registration is booked for it.
  if rebooking["outcome"] == "open" and not is_kronor_currency(rebooking.get("currency")):
    return _refused("BATCH_FOREIGN_CURRENCY", {"currency": rebooking.get("currency")})

  # 2. Already-explained guard (issue #2294). Fail-open on a detection error without force; with force the override
  # cannot be re-verified and is refused.
  override = {"force": body.get("force"), "expected_journal_entry_ids": [str(i) for i in body.get("expected_journal_entry_ids") or []]}

  detect_failed = False

  def on_detect_error(err: Any) -> None:
    nonlocal detect_failed
    detect_failed = True
    tx_log.warning("match-batch: explaining-voucher detection failed", error=str(err))

  explained = await invoices.guard_already_explained(session, str(company_id), transaction_id, override, {"onDetectError": on_detect_error})
  if explained["status"] == "blocked":
    # The row's cash account names the reconciliation account the vouchers link through (bank:<cash_account_id>).
    row = await _transaction_columns(session, company_id, transaction_id, "cash_account_id")
    entry = get_error_entry("BATCH_TX_POSSIBLE_DUPLICATE")
    return _refused(
      "BATCH_TX_POSSIBLE_DUPLICATE",
      {**invoices.already_explained_details(explained), "transaction_id": transaction_id, "cash_account_id": row.get("cash_account_id")},
      # Names the vouchers, so the approver and the dialog see which.
      message_sv=f"{entry.message_sv if entry else ""} ({describe_explaining_set(explained['set'])})".strip(),
    )
  if explained["status"] == "unverifiable":
    return _refused("BATCH_TX_EXPLAINED_CHECK_FAILED", {"reason": "detector_failed", "force_rejected": True})

  # 3. Kontantmetoden. Fail closed on a lookup error: booking the wrong shape is worse than a retry.
  cash_check = await invoices.find_cash_method_unbooked_allocations(session, str(company_id), allocations)
  if not cash_check["ok"]:
    tx_log.error("match-batch: kontantmetoden check failed", error=str(cash_check.get("error")))
    # The lookup's own error (a PostgREST error object in the TS), through errorResponse as thrown.
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=cash_check.get("error"))
  # One unbooked supplier invoice paid by the whole row is the single bank match (PH 243): its cost and moms are booked at
  # payment by the dashboard's own function. Not when a force override named vouchers that already explain the row: that
  # binding is this door's, not the single match's.
  ctx = OperationContext(session=session, company_id=company_id, user_id=user_id, log=log)
  single_supplier = single_supplier_allocation({**body, "allocations": allocations}) if cash_check["unbooked"] else None
  if single_supplier is not None and explained["status"] == "clear":
    return await batch_cash_single_supplier.settle_single_supplier_payment(ctx, transaction_id, single_supplier, dry_run=dry_run)
  if cash_check["unbooked"]:
    return _refused("BATCH_CASH_METHOD_UNBOOKED_INVOICE", {"invoices": cash_check["unbooked"]})

  # 3b, 3s. A deferring company's unbooked invoices are booked first, dated as the Bokför step dates them; the batch's own
  # date must take the samlingsverifikation, checked before anything is booked.
  async def settlement_date() -> str | None:
    return (await _transaction_columns(session, company_id, transaction_id, "date")).get("date")

  supplier_invoice_ids = [a["supplier_invoice_id"] for a in allocations if a.get("kind") == "supplier_invoice" and a.get("supplier_invoice_id")]
  registrations = await registration_first.plan_registrations_before_batch_settlement(ctx, supplier_invoice_ids, settlement_date)
  if not registrations["ok"]:
    return _first_refusal(registrations)
  sales = await sale_first.plan_sales_before_batch_settlement(session, company_id, user_id, log, customer_invoice_ids, settlement_date)
  if not sales.ok:
    return OperationOutcome(ok=False, code=sales.code, details=sales.details, error=sales.error)

  if dry_run:
    overridden_by = describe_explaining_set(explained["set"]) if explained["status"] == "overridden" else None
    guard = _Guard(overridden_by, detect_failed, registrations["plans"], sales.plans)
    return await _preview_match_batch(session, company_id, log, transaction_id, allocations, guard)

  if explained["status"] == "overridden":
    tx_log.warning(
      "match-batch: already-explained guard bypassed",
      reason="force=true",
      journalEntryIds=[v["journal_entry_id"] for v in explained["set"]["vouchers"]],
      userId=str(user_id),
    )

  # 3b, committed: the registrations first, then 3s, the sales, so the RPC clears a skuld or a receivable the ledger
  # carries. Each one posted is a correct booking of its invoice and stays if anything after it fails.
  booked = await registration_first.book_registrations_before_batch_settlement(ctx, registrations["plans"])
  posted_first = {f"registration:{invoice_id}": entry_id for invoice_id, entry_id in booked["postedJournalEntryIds"].items()}

  def with_posted(failure: OperationOutcome) -> OperationOutcome:
    return replace(failure, partial_posted_ids=dict(posted_first)) if posted_first else failure

  if not booked["ok"]:
    return with_posted(_first_refusal(booked))
  booked_sales = await sale_first.book_sales_before_batch_settlement(session, company_id, user_id, log, sales.plans)
  posted_first |= {f"sale:{invoice_id}": entry_id for invoice_id, entry_id in booked_sales.posted_journal_entry_ids.items()}
  if booked_sales.refusal is not None:
    refused = booked_sales.refusal
    return with_posted(OperationOutcome(ok=False, code=refused.code, details=refused.details, error=refused.error))

  # 4. The RPC is the atomicity boundary.
  try:
    result = await reconciliation.match_batch_allocate(session, transaction_id, allocations, str(company_id), user_id)
  except Exception as err:
    tx_log.error("match_batch_allocate RPC error", error=str(err))
    return with_posted(_refused("BATCH_RPC_FAILED", {"message": get_error_message(err)}))
  if not result or not result.get("ok"):
    return with_posted(_refused((result or {}).get("code") or "BATCH_RPC_FAILED", (result or {}).get("details")))

  # One set of events per allocation, shared with the MCP executor so the doors cannot drift. Best-effort.
  await emit_batch_allocation_events(
    session, {"companyId": str(company_id), "userId": str(user_id), "transactionId": transaction_id, "allocations": result["allocations"]}, tx_log
  )

  # Every allocation settled in full retires its suggestion pointer from the company's OTHER transactions (#1259).
  await invoices.clear_settled_batch_allocation_suggestions(session, str(company_id), result["allocations"], transaction_id)

  # The bank row's own underlag, as on every booking of a row: its document has one verifikat to land on. Never raises.
  await propagate_underlag_for_booked_transaction(session, company_id, transaction_id, result["journal_entry_id"])

  # The override was acted on: durable behandlingshistorik record.
  if explained["status"] == "overridden":

    def on_error(err: Any) -> None:
      tx_log.warning("match-batch: failed to record override behandlingshistorik", error=str(err))

    await invoices.record_explained_override(
      session, str(company_id), transaction_id, explained["set"], {"actor": {"type": "user", "id": str(user_id)}, "via": via or "dashboard_force"}, on_error
    )

  data: dict[str, Any] = {
    "journal_entry_id": result["journal_entry_id"],
    "voucher_series": result["voucher_series"],
    "voucher_number": result["voucher_number"],
    "allocations": result["allocations"],
    "total_allocated": result["total_allocated"],
    "leftover": result["leftover"],
  }
  if booked["journalEntryIds"]:
    data["registration_journal_entry_ids"] = booked["journalEntryIds"]
  if booked_sales.journal_entry_ids:
    data["sale_journal_entry_ids"] = booked_sales.journal_entry_ids
  return OperationOutcome(ok=True, data=data, warnings=[*booked["warnings"], *booked_sales.warnings] or None)


def _first_refusal(refused: Mapping[str, Any]) -> OperationOutcome:
  return OperationOutcome(ok=False, code=refused["code"], details=refused["details"], error=refused.get("error"))


async def _transaction_columns(session: AsyncSession, company_id: Any, transaction_id: str, column: str) -> dict[str, Any]:
  """One column of the bank row, {} when it cannot be read (the TS read `data` and ignored the error)."""
  try:
    rows = await _rows(session, f"SELECT {column} FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction_id, "c": company_id})
  except DBAPIError:
    return {}
  return rows[0] if rows else {}


async def _read_carried_sek(
  session: AsyncSession, company_id: Any, allocations: list[dict[str, Any]], invoices_by_id: dict[str, dict[str, Any]], guard: _Guard, is_customer: bool
) -> OperationOutcome | None:
  """What a foreign invoice clears: what the ledger carries, read here as the RPC reads it under its locks, onto each
  invoice's `carried_sek`. A kronor customer invoice carries a figure only when its issue verifikat booked the
  öresavrundning. A sale or registration booked first has no voucher yet, so its dry run says. An amount past the limit is
  the RPC's refusal, answered here so a staged booking never waits for an approval that cannot post."""
  booked_first: dict[str, Decimal] = {str(plan["supplierInvoiceId"]): plan["payableSek"] for plan in guard.registrations}
  booked_first |= {plan.invoice_id: plan.receivable_sek for plan in guard.sales}
  for allocation in allocations:
    invoice_id = allocation["invoice_id"] if allocation["kind"] == "customer_invoice" else allocation["supplier_invoice_id"]
    invoice = invoices_by_id[invoice_id]
    kronor = is_kronor_currency(invoice["currency"])
    if kronor and not is_customer:
      continue
    carried: Decimal | None = booked_first.get(invoice_id)
    if carried is None:
      document = invoice if kronor else {"id": invoice_id, "currency": invoice["currency"]}
      try:
        async with session.begin_nested():
          carried = await carried_sek_of(session, company_id, "customer" if is_customer else "supplier", document)
      except DBAPIError as err:
        return _failed(err)
    invoice["carried_sek"] = carried
    if kronor:
      continue
    remaining = invoice["remaining_amount"] if invoice["remaining_amount"] is not None else invoice["total"]
    rate = to_double(invoice["exchange_rate"] or 0)
    if remaining is None or not rate > 0:
      continue
    booked_sek = cleared_sek(amount=remaining, remaining=remaining, carried=carried, rate=rate)
    if fx_deviation_too_large(allocation["amount"], booked_sek):
      return _refused("BATCH_FX_DEVIATION_TOO_LARGE", {"invoice_id": invoice_id, "allocation_amount": allocation["amount"], "expected_sek": booked_sek})
  return None


async def _preview_match_batch(
  session: AsyncSession, company_id: Any, log: Any, transaction_id: str, allocations: list[dict[str, Any]], guard: _Guard
) -> OperationOutcome:
  """The dry run past the three guards: the RPC's own refusals that can be answered from reads, then the verifikat it
  would post. Period locks and invoice status are re-checked by the RPC at commit."""
  try:
    found = await _rows(
      session,
      "SELECT id, description, merchant_name, amount, currency, date, cash_account_id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c",
      {"id": transaction_id, "c": company_id},
    )
  except DBAPIError as e:
    return _failed(e)
  if not found:
    return _refused("BATCH_TX_NOT_FOUND")
  transaction = found[0]
  amount = Decimal(str(transaction["amount"]))
  if amount == 0:
    return _refused("BATCH_TX_ZERO_AMOUNT")

  is_customer = allocations[0]["kind"] == "customer_invoice"
  if (is_customer and amount <= 0) or (not is_customer and amount >= 0):
    return _refused("BATCH_DIRECTION_MISMATCH")

  ids = list(dict.fromkeys(a["invoice_id"] if a["kind"] == "customer_invoice" else a["supplier_invoice_id"] for a in allocations))
  table = "invoices" if is_customer else "supplier_invoices"
  # A customer invoice's issue verifikat and paid figure: what carried_sek_of needs to read the öre that verifikat booked.
  issue = ", journal_entry_id, paid_amount" if is_customer else ""
  try:
    rows = await _rows(
      session,
      f"SELECT id, currency, exchange_rate, remaining_amount, total{issue} FROM {table} WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c",
      {"ids": ids, "c": company_id},
    )
  except DBAPIError as e:
    return _failed(e)
  invoices_by_id = {r["id"]: r for r in rows}
  missing = [i for i in ids if i not in invoices_by_id]
  if missing:
    return _refused("BATCH_INVOICE_NOT_FOUND" if is_customer else "BATCH_SUPPLIER_INVOICE_NOT_FOUND", {"missing": missing})

  refusal = await _read_carried_sek(session, company_id, allocations, invoices_by_id, guard, is_customer)
  if refusal is not None:
    return refusal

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
      "transaction": {"amount": transaction["amount"], "currency": currency, "date": transaction["date"]},
      "bankAccount": bank_account,
      "allocations": allocations,
      "invoices": invoices_by_id,
    }
  )
  preview: dict[str, Any] = {
    "transaction_id": transaction["id"],
    "transaction_description": transaction["merchant_name"] or transaction["description"] or None,
    "transaction_amount": transaction["amount"],
    "transaction_currency": currency,
    "transaction_date": transaction["date"],
    "allocations_count": len(allocations),
    "allocations_kind": "customer_invoice" if is_customer else "supplier_invoice",
    "total_allocated": total_allocated,
    "expected_entry_date": expected["entry_date"],
    "expected_description": expected["description"],
    "expected_lines": expected["lines"],
    "expected_lines_balanced": expected["balanced"],
    "expected_fx": expected["fx"],
  }
  if guard.overridden_by:
    preview |= {"already_explained_override": True, "already_explained_by": guard.overridden_by}
  if guard.detect_failed:
    preview["duplicate_check_failed"] = True
  if guard.registrations:
    preview["books_registration_first"] = True
    preview["registration_entries"] = [{"supplier_invoice_id": plan["supplierInvoiceId"], "journal_entry": plan["entry"]} for plan in guard.registrations]
  if guard.sales:
    preview["books_sale_first"] = True
    preview["sale_entries"] = [{"invoice_id": plan.invoice_id, "journal_entry": plan.entry} for plan in guard.sales]
  return OperationOutcome(ok=True, dry_run=True, preview=preview)
