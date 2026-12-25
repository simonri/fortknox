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
  3. kontantmetoden: an invoice with no booking yet has no 1510/2440 to clear. Customer invoices of SEK paid in full book
     their sale in the samlingsverifikat instead, each with the single cash match's lines
     (invoices.batch_cash_method_guard, the RPC's cash_lines); one supplier invoice paid by the whole row is the single
     bank match (invoices.batch_cash_single_supplier); anything else (several supplier invoices, a mix with booked
     invoices, a foreign currency, an installment) is refused, before anything is written;
  3b. faktureringsmetoden with defer_invoice_booking: a supplier invoice registered without its verifikat is booked first
     by the Bokför step, right before the RPC (supplier_invoices.registration_first); its dry run runs here, so a refusal
     refuses the batch before anything is written;
  3s. the same for a customer invoice sent without its verifikat (invoices.sale_first);
  4. the RPC: tenant scope, direction, sums, fee and debt rows, periods, locks.

A batch is all customer or all supplier invoices (the RPC refuses a mix), so at most one of 3b and 3s books anything;
both run, registrations first.

Fee rows (`fees`, bookkeeping.payout_fee_lines): a payment service's fee on the row, a debit on a class 6 cost account
with no VAT. The invoices less the fees (customer) or plus the fees (supplier) equal the row; every invoice still settles
for what it owed.

Rows from before: a supplier payment that also pays invoices registered before the company kept its books here, which
are only in the 2440 balance (`supplier_debts`, bookkeeping.supplier_debt_lines), and an incoming payment that also pays
invoices issued before then, which are only in the 1510 balance (`customer_receivables`,
bookkeeping.customer_receivable_lines). Both reach the RPC as debt_lines: the batch's side says which they are. The
row carries them on top of the invoices and the fees.

A dry run runs 1-3s, then reads the transaction, the invoices and what the ledger carries for a foreign one and projects
the verifikat the RPC would post, with the registrations and sales booked before it. It writes nothing: no RPC, no
events, no behandlingshistorik.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import account_backfill, account_validation
from api.bookkeeping import posting_port
from api.bookkeeping import service as bookkeeping
from api.bookkeeping.customer_receivable_lines import customer_receivable_lines, customer_receivable_total
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.fx_settlement import fx_deviation_too_large
from api.bookkeeping.ledger_carried_sek import carried_sek_of, cleared_sek
from api.bookkeeping.payout_fee_lines import payout_bank_amount, payout_fee_lines, payout_fee_total
from api.bookkeeping.rows import pg_row
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.bookkeeping.sql_posting_business_events import batch_allocation_business_event
from api.bookkeeping.supplier_debt_lines import supplier_debt_lines, supplier_debt_total
from api.common.error_messages import get_error_message
from api.common.structured_errors import get_error_entry
from api.currency.currency_utils import is_kronor_currency
from api.invoices import batch_cash_single_supplier, sale_first
from api.invoices import service as invoices
from api.invoices.already_explained_guard import describe_explaining_set
from api.invoices.collection_forwarding import schedule_collection_forward_drain
from api.invoices.service import OperationOutcome
from api.money import from_double, round_ore_double, to_double
from api.supplier_invoices import registration_first
from api.transactions.batch_allocation_events import emit_batch_allocation_events
from api.transactions.inbox_underlag import propagate_underlag_for_booked_transaction
from api.transactions.invoice_document_refusal import invoice_document_refusal
from api.transactions.is_booked import bank_row_refusal_code, decide_bank_row_rebooking_by_id

_TOLERANCE = 0.005


def allocation_total_gate(
  allocation_amounts: Sequence[Any], transaction_amount: Any, *, kind: str = "customer_invoice", total_fees: Any = 0, total_debts: Any = 0
) -> dict[str, Any]:
  """match-batch.ts's allocation total check, in the TS's doubles: `roundOre(allocations.reduce((sum, a) => sum +
  a.amount, 0))`, with the fees and the rows from before (payoutBankAmount), against `Math.abs(transaction.amount)` with
  0.005 tolerance either way. Summing as exact Decimals would round [0.035, 0.3] to 0.34 where the TS got 0.33. `code` is
  the refusal (or None), and the two amounts are the details' values as the TS's numbers printed them."""
  total = 0.0
  for amount in allocation_amounts:
    total += to_double(amount)
  total_allocated = round_ore_double(total)
  settled = to_double(payout_bank_amount("customer_invoice" if kind == "customer_invoice" else "supplier_invoice", total_allocated, total_fees, total_debts))
  tx_abs = abs(to_double(transaction_amount))
  code: str | None = None
  if settled - tx_abs > _TOLERANCE:
    code = "BATCH_AMOUNT_EXCEEDS_TX"
  elif tx_abs - settled > _TOLERANCE:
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
  # Kontantmetoden: the lines each unbooked invoice books in place of 1510.
  cash_lines: dict[str, list[dict[str, Any]]] | None = None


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


def _rows_from_before(body: Mapping[str, Any]) -> list[Any]:
  """rowsFromBefore: the rows from before that the bank row also pays, as the RPC takes them (debt_lines): the supplier
  debt on a supplier batch, the customer receivable on a customer batch. The other side's field is refused before anything
  is booked (the schema, _preview_match_batch)."""
  if body["allocations"][0].get("kind") == "customer_invoice":
    return list(customer_receivable_lines(body.get("customer_receivables")))
  return list(supplier_debt_lines(body.get("supplier_debts")))


def _cash_line_accounts(cash_lines: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[str]:
  """cashLineAccounts: the accounts the kontantmetoden lines book on, each once."""
  return list(dict.fromkeys(line["account_number"] for lines in cash_lines.values() for line in lines))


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
  # The sale of each unbooked customer invoice is booked in the samlingsverifikat itself (crm#1539); what that entry
  # cannot carry keeps the refusal, with the reason.
  cash_lines: dict[str, list[dict[str, Any]]] | None = None
  if cash_check["unbooked"]:
    plan = await invoices.plan_batch_cash_lines(session, company_id, transaction_id, allocations, cash_check["unbooked"])
    if not plan["ok"] and "error" in plan:
      tx_log.error("match-batch: kontantmetoden plan failed", error=str(plan["error"]))
      return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=plan["error"])
    if not plan["ok"]:
      numbers = ", ".join(str(u["invoice_number"] if u["invoice_number"] is not None else u["id"]) for u in cash_check["unbooked"])
      entry = get_error_entry("BATCH_CASH_METHOD_UNBOOKED_INVOICE")
      return _refused(
        "BATCH_CASH_METHOD_UNBOOKED_INVOICE",
        {
          "invoices": cash_check["unbooked"],
          "unsupported": plan["unsupported"],
          **({"invoice_id": plan["invoiceId"]} if plan.get("invoiceId") else {}),
        },
        message_sv=f"{entry.message_sv if entry else ''} Obokförda fakturor: {numbers}.".strip(),
      )
    cash_lines = plan["cashLines"]
    # The engine seeds a standard BAS account the chart lacks (3740 the first time a payment lands a sub-krona off); the
    # RPC refuses an account that is not active. A deactivated or non-BAS account refuses here, before anything is written.
    try:
      async with session.begin_nested():
        unresolvable = await account_validation.find_unresolvable_accounts(session, company_id, _cash_line_accounts(cash_lines))
    except DBAPIError as err:
      return _failed(err)
    if unresolvable:
      return _refused("BATCH_CASH_LINES_INVALID", {"reason": "account", "accounts": unresolvable})

  # 3b, 3s. A deferring company's unbooked invoices are booked first, dated as the Bokför step dates them; the batch's own
  # date must take the samlingsverifikation, checked before anything is booked.
  async def settlement_date() -> str | None:
    return (await _transaction_columns(session, company_id, transaction_id, "date")).get("date")

  supplier_invoice_ids = [a["supplier_invoice_id"] for a in allocations if a.get("kind") == "supplier_invoice" and a.get("supplier_invoice_id")]
  registrations = await registration_first.plan_registrations_before_batch_settlement(ctx, supplier_invoice_ids, settlement_date=settlement_date)
  if not registrations["ok"]:
    return _first_refusal(registrations)
  sale_ctx = sale_first.SaleFirstContext(session, company_id, user_id, log)
  sales = await sale_first.plan_sales_before_batch_settlement(sale_ctx, customer_invoice_ids, settlement_date)
  if not sales.ok:
    return OperationOutcome(ok=False, code=sales.code, details=sales.details, error=sales.error)

  if dry_run:
    overridden_by = describe_explaining_set(explained["set"]) if explained["status"] == "overridden" else None
    guard = _Guard(overridden_by, detect_failed, registrations["plans"], sales.plans, cash_lines)
    return await _preview_match_batch(session, company_id, log, transaction_id, {**body, "allocations": allocations}, guard)

  if cash_lines is not None:
    await account_backfill.backfill_standard_bas_accounts(session, company_id, user_id, _cash_line_accounts(cash_lines))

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
  booked_sales = await sale_first.book_sales_before_batch_settlement(sale_ctx, sales.plans)
  posted_first |= {f"sale:{invoice_id}": entry_id for invoice_id, entry_id in booked_sales.posted_journal_entry_ids.items()}
  if booked_sales.refusal is not None:
    refused = booked_sales.refusal
    return with_posted(OperationOutcome(ok=False, code=refused.code, details=refused.details, error=refused.error))

  # The posting port (its SQL step): one payment event per allocation, which the RPC links to its samlingsverifikat before
  # the number is drawn. Off: nothing is read or built and the RPC is called as before.
  async def events() -> list[dict[str, Any]]:
    return await _batch_allocation_events(session, company_id, transaction_id, allocations)

  try:
    business_events = await posting_port.record_events_for_sql(session, company_id, events=events)
  except Exception as err:
    # strict: an event that could not be recorded stops the booking before any number.
    tx_log.error("match-batch: business events not recorded (strict)", error=str(err))
    return with_posted(_refused("BATCH_RPC_FAILED", {"message": get_error_message(err)}))

  # 4. The RPC is the atomicity boundary, behind the engine door (through the posting port).
  fee_lines = payout_fee_lines(body.get("fees"))
  debt_lines = _rows_from_before({**body, "allocations": allocations})
  given: dict[str, Any] = {"transaction_id": transaction_id, "allocations": allocations}
  if fee_lines:
    given["fee_lines"] = fee_lines
  if cash_lines is not None:
    given["cash_lines"] = cash_lines
  if debt_lines:
    given["debt_lines"] = debt_lines
  if business_events is not None:
    given["business_events"] = business_events
  try:
    result = await posting_port.commit_sql_posting(session, company_id, user_id, fn="match_batch_allocate", args=[given])
  except Exception as err:
    tx_log.error("match_batch_allocate RPC error", error=str(err))
    return with_posted(_refused("BATCH_RPC_FAILED", {"message": get_error_message(err)}))
  if not result or not result.get("ok"):
    return with_posted(_refused((result or {}).get("code") or "BATCH_RPC_FAILED", (result or {}).get("details")))

  # Payment rows the RPC wrote on an invoice under collection wait in the forwarding outbox (a database trigger); report
  # them once this request answers.
  schedule_collection_forward_drain(session, company_id)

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
  if fee_lines:
    data["total_fees"] = result["total_fees"] if result.get("total_fees") is not None else from_double(payout_fee_total(fee_lines))
  if debt_lines:
    data["total_debts"] = result["total_debts"] if result.get("total_debts") is not None else supplier_debt_total(debt_lines)
  if booked["journalEntryIds"]:
    data["registration_journal_entry_ids"] = booked["journalEntryIds"]
  if booked_sales.journal_entry_ids:
    data["sale_journal_entry_ids"] = booked_sales.journal_entry_ids
  return OperationOutcome(ok=True, data=data, warnings=[*booked["warnings"], *booked_sales.warnings] or None)


def _first_refusal(refused: Mapping[str, Any]) -> OperationOutcome:
  return OperationOutcome(ok=False, code=refused["code"], details=refused["details"], error=refused.get("error"))


async def _batch_allocation_events(session: AsyncSession, company_id: Any, transaction_id: str, allocations: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """batchAllocationEvents: the events of a batch allocation, one per allocation in the request's order: the bank line's
  date and currency and each invoice's party, currency and remainder, read as the RPC reads them. None (the RPC is then
  called as before, and refuses as before) when the bank line or an invoice is not there or the allocations mix customer
  and supplier invoices. A read error raises: the port logs it under shadow and stops the booking under strict."""
  kinds = {a["kind"] for a in allocations}
  if len(kinds) != 1:
    return []
  is_customer = "customer_invoice" in kinds
  found = await _rows(
    session, "SELECT date, currency FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction_id, "c": company_id}
  )
  if not found:
    return []
  id_key, party, table = ("invoice_id", "customer_id", "invoices") if is_customer else ("supplier_invoice_id", "supplier_id", "supplier_invoices")
  ids = list(dict.fromkeys(a[id_key] for a in allocations))
  rows = await _rows(
    session,
    f"SELECT id, {party} AS party_id, currency, remaining_amount, total FROM {table} WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c",
    {"ids": ids, "c": company_id},
  )
  by_id = {row["id"]: row for row in rows}
  if any(i not in by_id for i in ids):
    return []

  link_basis = bookkeeping.link_basis_columns("user_confirmed")
  return [
    batch_allocation_business_event(
      {
        "kind": a["kind"],
        "invoice_id": a[id_key],
        "party_id": by_id[a[id_key]]["party_id"],
        "amount": a["amount"],
        "invoice": {key: by_id[a[id_key]][key] for key in ("currency", "remaining_amount", "total")},
      },
      found[0],
      link_basis,
    )
    for a in allocations
  ]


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


async def _inactive_extra_account(session: AsyncSession, company_id: Any, body: Mapping[str, Any], is_customer: bool) -> OperationOutcome | None:
  """A fee or a row from before books on an active account of the company's chart, as the RPC checks at commit."""
  fee_accounts = list(dict.fromkeys(line["account"] for line in payout_fee_lines(body.get("fees"))))
  debt_accounts = list(dict.fromkeys(line["account"] for line in _rows_from_before(body)))
  if not fee_accounts and not debt_accounts:
    return None
  chart = await _rows(
    session,
    "SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND is_active AND account_number = ANY(CAST(:accounts AS text[]))",
    {"c": company_id, "accounts": [*fee_accounts, *debt_accounts]},
  )
  active = {row["account_number"] for row in chart}
  for accounts, code in (
    (fee_accounts, "BATCH_FEE_ACCOUNT_INVALID"),
    (debt_accounts, "BATCH_RECEIVABLE_ACCOUNT_INVALID" if is_customer else "BATCH_DEBT_ACCOUNT_INVALID"),
  ):
    missing = next((account for account in accounts if account not in active), None)
    if missing is not None:
      return _refused(code, {"account": missing})
  return None


async def _preview_match_batch(
  session: AsyncSession, company_id: Any, log: Any, transaction_id: str, body: Mapping[str, Any], guard: _Guard
) -> OperationOutcome:
  """The dry run past the three guards: the RPC's own refusals that can be answered from reads, then the verifikat it
  would post. Period locks and invoice status are re-checked by the RPC at commit."""
  allocations: list[dict[str, Any]] = body["allocations"]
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

  # A supplier debt from before belongs to an outgoing payment and a customer receivable from before to an incoming one:
  # the RPC reads its rows from before by the batch's side.
  if is_customer and body.get("supplier_debts"):
    return _refused("BATCH_DEBT_SUPPLIER_ONLY")
  if not is_customer and body.get("customer_receivables"):
    return _refused("BATCH_RECEIVABLE_CUSTOMER_ONLY")
  total_fees = from_double(payout_fee_total(body.get("fees")))
  total_debts = customer_receivable_total(body.get("customer_receivables")) if is_customer else supplier_debt_total(body.get("supplier_debts"))
  gate = allocation_total_gate(
    [a["amount"] for a in allocations], transaction["amount"], kind=allocations[0]["kind"], total_fees=total_fees, total_debts=total_debts
  )
  total_allocated = gate["total_allocated"]
  extra_totals = {key: total for key, total in (("total_fees", total_fees), ("total_debts", total_debts)) if total > 0}
  if gate["code"] is not None:
    return _refused(gate["code"], {"total_allocated": total_allocated, **extra_totals, "transaction_amount": gate["transaction_amount"]})

  try:
    inactive = await _inactive_extra_account(session, company_id, body, is_customer)
  except DBAPIError as err:
    return _failed(err)
  if inactive is not None:
    return inactive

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
      "fees": body.get("fees"),
      "cashLines": guard.cash_lines,
      "supplierDebts": body.get("supplier_debts"),
      "customerReceivables": body.get("customer_receivables"),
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
    **extra_totals,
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
