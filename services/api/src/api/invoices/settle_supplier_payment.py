"""src/lib/invoices/settle-supplier-payment.ts: "Markera som betald" for a supplier invoice, the twin of
settle_invoice_payment. One definition behind the dashboard POST, its preview and the v1 POST.

  plan_supplier_settlement   every refusal and every read, no write: a payable document, a date not ahead of today, no
    signed bank payment, an open period, the ledger plan (plan_supplier_payment, the only payment math), the
    kontantmetoden refusals, the registration a deferring company books first, the SEK of a foreign payment, edited rows,
    the duplicate guard. The dry run of every door; a door that shows or refuses more reads the plan.
  book_supplier_settlement   the write path, with one failure policy: the registration, the payment voucher, the payment
    row, the status under a compare-and-set, then the side effects. A voucher that ends up with no row or no status behind
    it is cancelled and its gap documented (cancel_orphaned_payment_entry), so the ledger and the reskontra never part. The
    row goes in before the status so no invoice reaches paid without it: payment-sync, the bokslut and the Betalningar view
    all read it.

A bank row is not paid through here: book_supplier_bank_match is that door, and it is the one door a signed bank payment
does not stop, because the row IS that payment.
"""

from collections.abc import Callable, Mapping
from typing import Any, NotRequired, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.accounts import service as accounts
from api.accounts.ops import attempt
from api.bookkeeping import cancel_orphaned_entry, engine, posting_port, settlement_account, supplier_invoice_underlag
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.booking_mode import cash_partial_block_reason
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.link_stamp import LinkBasisInput, link_basis_columns_for
from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.service import AccountsNotInChartError, is_bookkeeping_error
from api.bookkeeping.supplier_invoice_business_events import SupplierPaymentPostingContext, supplier_invoice_payment_business_event
from api.bookkeeping.supplier_invoice_description import build_supplier_description, supplier_invoice_reference
from api.bookkeeping.supplier_payment_amounts import resolve_supplier_payment_sek, supplier_payment_sek_input_issue
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.port_stub import PortStub
from api.companies.accounting_method import SettingsRead, require_accounting_method
from api.invoices import service as invoices
from api.invoices.apply_supplier_payment import plan_supplier_payment
from api.invoices.matchable_statuses import MATCHABLE_SUPPLIER_INVOICE_STATUSES, is_matchable_supplier_invoice_status
from api.invoices.payment_date import future_payment_date_refusal
from api.invoices.supplier_invoice_payment_row import record_supplier_invoice_payment_row, remove_supplier_invoice_payment_row
from api.money import from_double, round_ore, to_double
from api.public_v1 import service as public_v1
from api.supplier_invoices import registration_first
from api.transactions.payments import order_signed_payment


class SupplierSettlementInput(TypedDict):
  amount: NotRequired[Any]
  """In the invoice's currency. Omitted: all that is still owed."""
  payment_date: NotRequired[str | None]
  """Omitted: today in Sweden."""
  amount_sek: NotRequired[Any]
  """The SEK that left the payment account, for a foreign invoice."""
  exchange_rate_difference: NotRequired[Any]
  """Cleared SEK minus paid SEK, the alternative to amount_sek."""
  payment_account: NotRequired[str | None]
  """The BAS account credited. Omitted: the company's primary bank account."""
  lines: NotRequired[list[dict[str, Any]] | None]
  """The person's own rows instead of the generated verifikat."""
  notes: NotRequired[str | None]
  force: NotRequired[bool | None]
  """Book past the duplicate warning. Never past any other refusal."""


class SupplierSettlementPlan(TypedDict):
  invoice: Mapping[str, Any]
  input: SupplierSettlementInput
  payment_date: str
  payment_amount: Any
  """The debt this payment settles, in the invoice's currency."""
  payment_account: str
  """The account a generated verifikat credits: the named one, else the primary bank account."""
  new_paid_amount: Any
  new_remaining: Any
  new_status: str
  paid_at: str | None
  accounting_method: str
  invoice_already_booked: bool
  use_cash_entry: bool
  """Kontantmetoden on a never-booked invoice: the payment books the cost and the moms."""
  clearing_sek: Any
  """SEK off 2440 on the clearing path; the payment amount otherwise."""
  exchange_rate_difference: Any
  registration: Mapping[str, Any]
  """planRegistrationBeforeSettlement's ok result, with the TS's keys: {ok, required, entry?, payableSek?, ...}."""
  lines_period_id: str | None
  overrides_duplicate_guard: bool
  last_payment_account: str | None


class SupplierSettlementResult(TypedDict):
  new_status: str
  new_paid_amount: Any
  new_remaining: Any
  paid_at: str | None
  journal_entry_id: str
  registration_journal_entry_id: str | None
  """The registration verifikat this payment booked first, else None."""


def supplier_settlement_input(body: Mapping[str, Any]) -> SupplierSettlementInput:
  """supplierSettlementInput: a mark-paid request body (MarkSupplierInvoicePaidSchema) as settlement input."""
  return {
    "amount": body.get("amount"),
    "payment_date": body.get("payment_date"),
    "amount_sek": body.get("amount_sek"),
    "exchange_rate_difference": body.get("exchange_rate_difference"),
    "payment_account": body.get("payment_account") or None,
    "lines": body.get("lines"),
    "notes": body.get("notes"),
    "force": body.get("force"),
  }


def _refusal(code: str, details: Any = None, error: BaseException | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details, error=error)


def _payable_refusal(invoice: Mapping[str, Any]) -> OperationOutcome | None:
  """The document and its status: what makes an invoice payable at all."""
  if invoice.get("is_credit_note"):
    return _refusal("SI_PAID_NOT_PAYABLE", {"reason": "credit_note"})
  status = invoice["status"]
  if is_matchable_supplier_invoice_status(status):
    return None
  settled = status in ("paid", "credited", "reversed")
  return _refusal("SI_PAID_ALREADY" if settled else "SI_PAID_NOT_PAYABLE", {"current_status": status})


def _supplier(invoice: Mapping[str, Any]) -> Mapping[str, Any]:
  return invoice.get("supplier") or {}


def _detector_invoice(invoice: Mapping[str, Any]) -> dict[str, Any]:
  """What the duplicate detector reads of the invoice."""
  return {
    "supplier_invoice_number": invoice.get("supplier_invoice_number"),
    "payment_reference": invoice.get("payment_reference"),
    "supplier_name": _supplier(invoice).get("name"),
    "currency": invoice.get("currency"),
    "total": invoice.get("total"),
    "total_sek": invoice.get("total_sek"),
    "exchange_rate": invoice.get("exchange_rate"),
  }


async def plan_supplier_settlement(ctx: OperationContext, invoice: Mapping[str, Any], input_: SupplierSettlementInput) -> OperationOutcome:
  """Every check of a payment of `invoice` (its row with supplier and items), writing nothing: the SupplierSettlementPlan
  in `data`, or the refusal."""
  session, company_id = ctx.session, ctx.company_id
  payment_date = input_.get("payment_date") or today_iso_stockholm()
  lines = input_.get("lines")

  future_date = future_payment_date_refusal(payment_date)
  if future_date:
    return _refusal(future_date["code"], future_date["details"])

  not_payable = _payable_refusal(invoice)
  if not_payable:
    return not_payable

  # A bank payment signed for this invoice still executes: recording a payment made another way beside it pays the supplier
  # twice (crm#1243). No force: the way out is cancelling that payment first.
  signed = await order_signed_payment.find_signed_bank_payment(session, company_id, invoice["id"])
  if signed:
    return _refusal("SI_BANK_PAYMENT_UNDER_WAY", order_signed_payment.signed_bank_payment_details(signed))

  lock = await public_v1.check_period_lock(session, company_id, payment_date)
  if lock["locked"]:
    period = {"fiscal_period_id": lock["fiscal_period_id"]} if lock.get("fiscal_period_id") else {}
    return _refusal("SI_PAID_PERIOD_LOCKED", {"reason": lock.get("reason"), **period, "payment_date": payment_date})

  sek_input_issue = supplier_payment_sek_input_issue(
    currency=invoice.get("currency"),
    amount_sek=input_.get("amount_sek"),
    exchange_rate_difference=input_.get("exchange_rate_difference"),
    has_lines=lines is not None,
  )
  if sek_input_issue:
    return _refusal("VALIDATION_ERROR", dict(sek_input_issue))

  # In the invoice's currency, like remaining_amount and the payment row.
  owed = invoice.get("remaining_amount")
  if owed is None:
    owed = from_double(to_double(invoice["total"]) - to_double(invoice.get("paid_amount") or 0))
  amount = input_.get("amount")
  payment_amount = round_ore(owed if amount is None else amount)
  if payment_amount <= 0:
    return _refusal("VALIDATION_ERROR", {"field": "amount", "message": "amount must be positive."})

  ledger = plan_supplier_payment(invoice, payment_amount)
  if not ledger["ok"]:
    return _refusal(ledger["code"], ledger["details"])
  is_fully_paid = ledger["plan"]["isFullyPaid"]

  # Fail closed (accounted#58): an unreadable method refuses instead of clearing 2440 for a kontantmetod invoice that was
  # never booked.
  settings = await attempt(
    session, "SELECT accounting_method, last_supplier_payment_account FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)}
  )
  accounting_method = require_accounting_method(SettingsRead(data=settings.first, error=settings.error))

  # Route on the invoice's actual booking state, not the current setting: an invoice booked at receipt (Dr cost + 2641 /
  # Cr 2440) clears 2440 even after a switch to kontantmetoden, or the debt orphans and the cost counts twice.
  invoice_already_booked = bool(invoice.get("registration_journal_entry_id"))
  use_cash_entry = not invoice_already_booked and accounting_method == "cash"

  # The cash entry books the FULL invoice and takes no amount, so a partial or a part-paid completion of a never-booked
  # kontantmetoden invoice is refused instead of over-booking the cost. Edited rows are not exempt: the dialog pre-fills the
  # same full-invoice shape.
  cash_block = cash_partial_block_reason(
    invoice_already_booked=invoice_already_booked,
    accounting_method=accounting_method,
    prior_paid_amount=invoice.get("paid_amount"),
    pays_remaining_in_full=is_fully_paid,
  )
  if cash_block:
    return _refusal(
      "SI_CASH_PARTIAL_UNSUPPORTED",
      {"reason": cash_block, "payment_amount": payment_amount, "paid_amount": invoice.get("paid_amount"), "remaining_amount": owed},
    )

  # Faktureringsmetoden with defer_invoice_booking: an invoice registered without its verifikat is booked first by the
  # Bokför step, then paid. A refusal here refuses the payment before anything is written: never a 2440 clearing without the
  # registration that credits it.
  registration = await registration_first.plan_registration_before_settlement(ctx, invoice, settlement_date=payment_date)
  if not registration["ok"]:
    return _refusal(registration["code"], registration.get("details"), registration.get("error"))

  # The 2440 clearing books SEK: resolved from the ledger, never the invoice-currency amount (#2955). Custom rows are SEK
  # already and the cash entry converts on its own.
  clearing_sek: Any = payment_amount
  exchange_rate_difference = input_.get("exchange_rate_difference")
  if lines is None and not use_cash_entry:
    sek = await resolve_supplier_payment_sek(
      session,
      company_id,
      invoice,
      {
        "amount": payment_amount,
        "amountSek": input_.get("amount_sek"),
        "exchangeRateDifference": exchange_rate_difference,
        **({"pendingRegistrationPayableSek": registration["payableSek"]} if registration["required"] else {}),
      },
    )
    if not sek["ok"]:
      return _refusal(sek["code"], sek["details"])
    clearing_sek, exchange_rate_difference = sek["clearingSek"], sek["exchangeRateDifference"]

  # Edited rows must balance and name accounts the engine can resolve, and the payment date needs a fiscal period: all
  # refused before the registration.
  lines_period_id: str | None = None
  if lines is not None:
    balance = line_balance(lines)
    if not balance.balanced:
      return _refusal("INVOICE_PAID_LINES_UNBALANCED", {"totalDebit": balance.total_debit, "totalCredit": balance.total_credit})
    unresolvable = await accounts.find_unresolvable_accounts(session, company_id, [line["account_number"] for line in lines])
    if unresolvable:
      error = AccountsNotInChartError(unresolvable)
      return _refusal(error.code, error=error)
    period_id = await engine.find_fiscal_period(session, company_id, payment_date)
    if not period_id:
      return _refusal("INVOICE_PAID_NO_FISCAL_PERIOD", {"payment_date": payment_date})
    lines_period_id = str(period_id)

  # Duplicate guard: last, so a warning never hides a refusal. A bank row that already looks like this payment is surfaced
  # before a new payment entry is booked; a partial is an explicit, deliberate action and is not asked about. match_reason
  # `already_booked` is a row that is already a verifikat: the remedy is a rättelse, not a link, and the UI words it that way.
  force = input_.get("force") is True
  if is_fully_paid and not force:
    candidates = await invoices.find_duplicate_payment_candidates_for_supplier_invoice(
      session,
      {
        "companyId": str(company_id),
        "invoice": _detector_invoice(invoice),
        # In the invoice's currency; the detector bands bank rows per currency.
        "paymentAmount": payment_amount,
        "paymentDate": payment_date,
      },
    )
    if candidates:
      return _refusal("SI_PAID_LIKELY_DUPLICATE", {"candidates": candidates})

  payment_account = input_.get("payment_account")
  if payment_account is None:
    payment_account = await settlement_account.resolve_primary_bank_account(session, company_id, ctx.log)
  plan: SupplierSettlementPlan = {
    "invoice": invoice,
    "input": input_,
    "payment_date": payment_date,
    "payment_amount": payment_amount,
    "payment_account": payment_account,
    "new_paid_amount": ledger["plan"]["newPaidAmount"],
    "new_remaining": ledger["plan"]["newRemaining"],
    "new_status": ledger["plan"]["newStatus"],
    "paid_at": invoices.paid_at_from_date(payment_date) if is_fully_paid else None,
    "accounting_method": accounting_method,
    "invoice_already_booked": invoice_already_booked,
    "use_cash_entry": use_cash_entry,
    "clearing_sek": clearing_sek,
    "exchange_rate_difference": exchange_rate_difference,
    "registration": registration,
    "lines_period_id": lines_period_id,
    "overrides_duplicate_guard": force and is_fully_paid,
    "last_payment_account": (settings.first or {}).get("last_supplier_payment_account"),
  }
  return OperationOutcome(ok=True, data=plan)


async def book_supplier_settlement(ctx: OperationContext, plan: SupplierSettlementPlan, actor: Mapping[str, Any]) -> OperationOutcome:
  """Book a plan: the registration first when it is required, then the payment verifikat, its row and the status. The
  SupplierSettlementResult in `data`, the registration's `warnings` beside it."""
  session, company_id, user_id, log = ctx.session, ctx.company_id, ctx.user_id, ctx.log
  invoice, input_, payment_date, payment_amount = plan["invoice"], plan["input"], plan["payment_date"], plan["payment_amount"]
  new_paid_amount, new_remaining, new_status, paid_at = plan["new_paid_amount"], plan["new_remaining"], plan["new_status"], plan["paid_at"]
  invoice_id = str(invoice["id"])

  # Every check has run: the registration (a no-op unless required), then the payment against the 2440 it credits.
  registration = await registration_first.book_registration_before_settlement(ctx, plan["registration"])  # type: ignore[arg-type]
  if not registration["ok"]:
    return _refusal(registration["code"], registration.get("details"), registration.get("error"))
  registration_id = registration["journalEntryId"] if registration["bookedHere"] else None

  def failed(reason: str, code: str = "SI_PAID_FAILED") -> OperationOutcome:
    """A failure after the registration names it: that verifikat stands."""
    return _refusal(code, {"reason": reason, **({"registration_journal_entry_id": registration_id} if registration["bookedHere"] else {})})

  # The person (or, on an API key, the caller) states it is paid; the request scope records client_asserted on a machine
  # credential.
  link_basis: LinkBasisInput = {"basis": "user_created"}

  def posting() -> SupplierPaymentPostingContext:
    return {"link_basis": link_basis_columns_for(link_basis), "settled_amount": payment_amount}

  try:
    entry = await _post_payment_voucher(ctx, plan, posting)
  except PortStub:
    raise
  except Exception as err:
    if is_bookkeeping_error(err):
      return _refusal("SI_PAID_FAILED", error=err)
    log.exception("failed to create payment journal entry", error=str(err))
    return failed(get_error_message(err))

  # Fail closed: every supplier payment posts a voucher. A helper that returned None without raising never flips the
  # invoice: that would part the GL from the AP sub-ledger.
  if not entry or not entry.get("id"):
    log.error("supplier mark-paid produced no journal entry; refusing to mark paid")
    return failed("no_journal_entry_created")
  journal_entry_id = str(entry["id"])

  recorded = await record_supplier_invoice_payment_row(
    session,
    {
      "userId": user_id,
      "companyId": company_id,
      "invoice": invoice,
      "paymentDate": payment_date,
      "newPaidAmount": new_paid_amount,
      "journalEntryId": journal_entry_id,
      "exchangeRateDifference": plan["exchange_rate_difference"],
      "notes": input_.get("notes"),
      "linkBasis": link_basis,
    },
  )
  if not recorded["ok"]:
    log.error("failed to record supplier_invoice_payments row: cancelling the voucher", reason=recorded["error"])
    await cancel_orphaned_entry.cancel_orphaned_payment_entry(
      session, company_id, user_id, journal_entry_id, "Automatiskt makulerad: betalningspost kunde inte registreras"
    )
    return failed("payment_record_insert_failed")

  # Only if the status is still payable and nothing was paid since the plan read the invoice: a concurrent settle, part
  # payment or credit loses here, never after it. payment_order rows the insert settled follow the row's delete
  # (unsettle_payment_order_on_supplier_payment_delete).
  updated = None
  update_error: DBAPIError | None = None
  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text("""
            UPDATE supplier_invoices SET status = :status, remaining_amount = :remaining, paid_amount = :paid,
                   paid_at = CAST(CAST(:paid_at AS text) AS timestamptz), payment_journal_entry_id = CAST(:je AS uuid)
             WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = ANY(CAST(:statuses AS text[]))
               AND paid_amount = CAST(:prior AS numeric)
            RETURNING id
          """),
          {
            "status": new_status,
            "remaining": new_remaining,
            "paid": new_paid_amount,
            "paid_at": paid_at,
            "je": journal_entry_id,
            "id": invoice_id,
            "c": str(company_id),
            "statuses": list(MATCHABLE_SUPPLIER_INVOICE_STATUSES),
            "prior": from_double(to_double(invoice["paid_amount"])),
          },
        )
      ).first()
  except DBAPIError as err:
    update_error = err

  if updated is None:
    if update_error is not None:
      log.error("supplier invoice update failed", error=pg_error_message(update_error))
    await cancel_orphaned_entry.cancel_orphaned_payment_entry(
      session,
      company_id,
      user_id,
      journal_entry_id,
      "Automatiskt makulerad: fakturauppdatering misslyckades efter bokförd betalning"
      if update_error is not None
      else "Automatiskt makulerad: dubblettbokning förhindrad av samtidighetsskydd",
    )
    await remove_supplier_invoice_payment_row(session, company_id, recorded["id"])
    return failed("si_update_failed") if update_error is not None else failed("race", "SI_PAID_ALREADY")

  # Warned about a possible double payment and booked anyway: the books record it, naming the voucher (BFNAR 2013:2 p.
  # 9.16). After the voucher exists and never raises: the payment is already immutable.
  if plan["overrides_duplicate_guard"]:
    log.warning("duplicate-payment guard bypassed", reason="force=true", paymentAmount=payment_amount, paymentDate=payment_date)
    await invoices.record_supplier_invoice_duplicate_guard_bypass(
      session,
      {
        "companyId": str(company_id),
        "invoice": {"id": invoice_id, **_detector_invoice(invoice)},
        "paymentAmount": payment_amount,
        "paymentDate": payment_date,
        "paymentAccount": input_.get("payment_account"),
        "journalEntryId": journal_entry_id,
        "actor": actor,
      },
    )

  # Fully settled: retire every transaction's suggestion pointer at this invoice (issue #1259). This flow is not driven by a
  # bank transaction, so any pointer at it is now dead.
  if new_status == "paid":
    await invoices.clear_settled_invoice_suggestions(session, company_id, "supplier_invoice", invoice_id)

  # The kontantmetoden cash entry is the ONLY booking of the affärshändelse, so its underlag hangs on THIS verifikat (BFL 5
  # kap 6 §); under faktureringsmetoden the document normally sits on the registration already and this is a no-op. Never
  # raises: the payment is committed.
  await supplier_invoice_underlag.anchor_supplier_invoice_document(session, company_id, invoice_id)

  await invoices.emit_supplier_invoice_paid_if_settled(
    session,
    {
      "newStatus": new_status,
      "supplierInvoice": {
        **invoice,
        "status": new_status,
        "paid_amount": new_paid_amount,
        "remaining_amount": new_remaining,
        "paid_at": paid_at if paid_at is not None else invoice.get("paid_at"),
      },
      "paymentAmount": payment_amount,
      "companyId": str(company_id),
      "userId": str(user_id),
    },
  )

  result: SupplierSettlementResult = {
    "new_status": new_status,
    "new_paid_amount": new_paid_amount,
    "new_remaining": new_remaining,
    "paid_at": paid_at,
    "journal_entry_id": journal_entry_id,
    "registration_journal_entry_id": registration_id,
  }
  return OperationOutcome(ok=True, data=result, warnings=registration["warnings"])


async def _post_payment_voucher(ctx: OperationContext, plan: SupplierSettlementPlan, posting: Callable[[], SupplierPaymentPostingContext]) -> Any:
  """The payment voucher: the person's rows, the cash entry, or the 2440 clearing."""
  session, company_id, user_id = ctx.session, ctx.company_id, ctx.user_id
  invoice, input_, payment_date, use_cash_entry = plan["invoice"], plan["input"], plan["payment_date"], plan["use_cash_entry"]
  supplier = _supplier(invoice)
  lines = input_.get("lines")

  if lines is not None and plan["lines_period_id"]:
    entry_input: dict[str, Any] = {
      "fiscal_period_id": plan["lines_period_id"],
      "entry_date": payment_date,
      "description": build_supplier_description(
        "Utbetalning leverantörsfaktura",
        supplier_invoice_reference(invoice.get("supplier_invoice_number"), invoice.get("arrival_number")),
        supplier.get("name") or None,
      ),
      "source_type": "supplier_invoice_cash_payment" if use_cash_entry else "supplier_invoice_paid",
      "source_id": invoice["id"],
      "lines": lines,
    }
    return await posting_port.post_journal_entry(
      session,
      company_id,
      user_id,
      event=lambda: supplier_invoice_payment_business_event(
        invoice, entry_input, payment_account=input_.get("payment_account"), generated=False, bank_line=False, context=posting()
      ),
      input_=entry_input,
    )

  # No bank line and no bank fee on this door, in either generator.
  if use_cash_entry:
    return await entries.create_supplier_invoice_cash_entry(
      session,
      company_id,
      user_id,
      invoice,
      invoice.get("items") or [],
      payment_date,
      supplier.get("supplier_type") or "swedish_business",
      supplier.get("name"),
      plan["payment_account"],
      # Foreign invoice: the SEK that left the account pins the entry to the payment-date rate, as a bank match does.
      input_.get("amount_sek"),
      None,
      None,
      posting,
    )
  return await entries.create_supplier_invoice_payment_entry(
    session,
    company_id,
    user_id,
    invoice,
    plan["clearing_sek"],
    payment_date,
    plan["exchange_rate_difference"],
    supplier.get("name"),
    plan["payment_account"],
    None,
    None,
    None,
    posting,
  )
