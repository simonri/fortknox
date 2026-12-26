"""Book one bank debit as the payment of one supplier invoice (port of src/lib/invoices/book-supplier-bank-match.ts,
invoicing.api.22; ported early by banking.delta.02 and .03 for the dashboard match route): the whole settlement behind every
door that matches them, as one function.

The caller has the transaction and the invoice and has refused what it refuses (a non-expense row, a row linked to a supplier
invoice, a paid invoice). The order here: every refusal first (the booked-row gate, the ledger duplicate guard, the
accounting method, the registration's dry run, the payment plan, the open period, the custom lines, an API key's ceiling),
then the writes: the registration a deferring company books first, the storno of the row's own categorization, the payment
verifikat through the engine, the bank row claimed behind a compare-and-set, the invoice's ledger behind a status
compare-and-set, the supplier_invoice_payments row, then the retired suggestions, the row's and the invoice's underlag on the
verifikat, the match log and the events.

A bank row that is already booked is refused, for every caller (accounted#58): matching it posted a second payment verifikat
and the bank account was credited twice. The one way past is the row's own categorization with `stornoExisting`, which a
person confirms. A verifikat that already books the payment outside the invoice is refused too
(MATCH_SI_POSSIBLE_DUPLICATE); a person who checked it passes `force` bound to that verifikat.

A match that stops after the payment verifikat posted undoes its own writes and cancels the verifikat. The registration
stays: it is a correct booking of the invoice whatever happens to the match.
"""

import json
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import account_validation
from api.accounts.ops import attempt
from api.bookkeeping import engine, ledger_carried_sek, posting_port
from api.bookkeeping import supplier_bank_match_entry as bank_match
from api.bookkeeping.bank_line_business_events import bank_line_storno_business_event
from api.bookkeeping.cancel_orphaned_entry import cancel_orphaned_payment_entry
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.invoice_entries import bank_booking_context
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.link_stamp import link_basis_columns, link_basis_columns_for
from api.bookkeeping.rows import pg_error_message, pg_row
from api.bookkeeping.service import AccountsNotInChartError, is_bookkeeping_error
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.bookkeeping.supplier_invoice_business_events import SupplierPaymentPostingContext, supplier_invoice_payment_business_event
from api.bookkeeping.supplier_invoice_description import build_supplier_description, supplier_invoice_reference
from api.bookkeeping.supplier_invoice_underlag import anchor_supplier_invoice_document
from api.bookkeeping.unattended_ceiling import actor_unattended_ceiling, debit_total, unattended_ceiling_refusal
from api.common.dates import today_iso_stockholm
from api.common.error_messages import get_error_message
from api.common.port_stub import PortStub
from api.companies.accounting_method import SettingsRead, check_accounting_method
from api.currency import riksbanken
from api.events.bus import event_bus
from api.events.types import SupplierInvoiceMatchConfirmed, event
from api.invoices import service as invoices
from api.invoices.matchable_statuses import MATCHABLE_SUPPLIER_INVOICE_STATUSES
from api.invoices.supplier_invoice_payment_row import record_supplier_invoice_payment_row
from api.money import from_double, to_double
from api.supplier_invoices import registration_first
from api.transactions import inbox_underlag
from api.transactions.is_booked import bank_row_refusal_code, decide_bank_row_rebooking

_RACED = "Automatiskt makulerad: dubblettbokning förhindrad av samtidighetsskydd"


def _db_number(value: Any) -> Any:
  """A plan amount as the numeric PostgREST wrote: a JS number's own digits (a double's shortest round-trip form), not
  its binary expansion."""
  return from_double(value) if isinstance(value, float) else value


def _refusal(code: str, details: Mapping[str, Any] | None = None, error: Any = None) -> dict[str, Any]:
  """{ok: False, code, details?, error?}: `error` is set when the route answers through the error, not the code."""
  out: dict[str, Any] = {"ok": False, "code": code}
  if details is not None:
    out["details"] = dict(details)
  if error is not None:
    out["error"] = error
  return out


async def _update(session: AsyncSession, sql: str, params: dict[str, Any]) -> tuple[int, DBAPIError | None]:
  """One Supabase update: how many rows it touched (the statement RETURNs them), and its error."""
  try:
    async with session.begin_nested():
      return len((await session.execute(text(sql), params)).all()), None
  except DBAPIError as err:
    return 0, err


async def supplier_bank_match_fx(
  session: AsyncSession,
  company_id: UUID | str,
  invoice: Mapping[str, Any],
  transaction: Mapping[str, Any],
  *,
  pending_payable_sek: Any = None,
  dry_run: bool = False,
) -> dict[str, Any]:
  """supplierBankMatchFx: what plan_supplier_bank_match needs of the world, read one way for the POST and its preview, as
  {paymentRate, carriedSek}: the payment-day rate of a row in another currency than the invoice, and what 244x carries for
  a foreign invoice. A registration this match books first has no voucher yet, so its dry run's skuld
  (`pending_payable_sek`) stands in. `dry_run` keeps a preview off the shared rate cache."""
  payment_rate: Any = None
  if transaction["currency"] != invoice["currency"]:
    rate = await riksbanken.fetch_exchange_rate(invoice["currency"], transaction["date"], None if dry_run else session)
    payment_rate = rate["rate"] if rate and to_double(rate["rate"]) > 0 else None
  carried = pending_payable_sek
  if carried is None:
    carried = await ledger_carried_sek.carried_sek_of(session, company_id, "supplier", invoice)
  return {"paymentRate": payment_rate, "carriedSek": carried}


async def book_supplier_bank_match(session: AsyncSession, args: Mapping[str, Any]) -> dict[str, Any]:
  """bookSupplierBankMatch. args, the TS's keys: {transaction (select *), invoice (with supplier and items), userId,
  companyId, log, customLines?, match: {action, method, confidence, newState?}, linkBasis: {basis, evidence?},
  stornoExisting?, force?, expectedJournalEntryId?}. Answers {ok: True, journalEntryId, plan, settledInvoice, paidAt,
  registrationJournalEntryId, paymentRowId} or {ok: False, code, details?, error?}."""
  transaction, invoice = pg_row(args["transaction"]), pg_row(args["invoice"])
  company_id, user_id, log = args["companyId"], args["userId"], args["log"]
  custom_lines, match = args.get("customLines"), args["match"]
  force, expected_id = args.get("force") is True, args.get("expectedJournalEntryId")
  transaction_id, supplier_invoice_id = str(transaction["id"]), str(invoice["id"])

  # Already booked? One answer for every caller, before anything else runs.
  rebooking = await decide_bank_row_rebooking(session, company_id, transaction, replace=args.get("stornoExisting") is True)
  if rebooking["outcome"] == "refuse":
    return _refusal(
      bank_row_refusal_code(rebooking, "MATCH_SI_TX_ALREADY_BOOKED"),
      {
        "journal_entry_id": rebooking["journalEntryId"],
        "voucher": rebooking["voucher"],
        "via": rebooking["via"],
        "storno_allowed": rebooking["replaceable"],
      },
    )
  replaced: str | None = rebooking["journalEntryId"] if rebooking["outcome"] == "replace" else None

  # Does a posted verifikat already book this payment? The customer match's soft-duplicate guard in its supplier reading
  # (skipClaimed): one that already pays or registers an invoice, or is linked to any bank row, is that booking, so two equal
  # invoices paid the same week never flag each other. A failed detection lets the match through without force and refuses
  # force, which needs a detected candidate.
  dismissed_duplicate_id: str | None = None
  try:
    candidate = await invoices.detect_duplicate_payment_voucher(
      session,
      {
        "companyId": company_id,
        "transactionId": transaction_id,
        "transactionDate": transaction["date"],
        "transactionAmount": transaction["amount"],
        "transactionCurrency": transaction.get("currency"),
        "transactionAmountSek": transaction.get("amount_sek"),
        "transactionExchangeRate": transaction.get("exchange_rate"),
        "cashAccountId": transaction.get("cash_account_id"),
      },
      {"skipClaimed": True},
    )
  except PortStub:
    raise
  except Exception as err:
    if force:
      log.exception("duplicate-payment-voucher detection failed under force=true", error=str(err))
      return _refusal("INTERNAL_ERROR", error=err)
    log.warning("duplicate-payment-voucher detection failed (continuing)", error=str(err))
  else:
    detected_id = str(candidate["journal_entry_id"]) if candidate else None
    if not force:
      if candidate:
        return _refusal("MATCH_SI_POSSIBLE_DUPLICATE", {"candidate": candidate})
    elif detected_id is None or detected_id != (str(expected_id) if expected_id else None):
      return _refusal(
        "MATCH_SI_FORCE_CANDIDATE_MISMATCH",
        {"expected_journal_entry_id": str(expected_id) if expected_id else None, "detected_journal_entry_id": detected_id},
      )
    else:
      dismissed_duplicate_id = detected_id
      log.warning(
        "soft-duplicate guard bypassed",
        reason="force=true",
        transactionId=transaction_id,
        supplierInvoiceId=supplier_invoice_id,
        userId=str(user_id),
        dismissedJournalEntryId=dismissed_duplicate_id,
      )

  # Fail closed (accounted#58): planned as faktureringsmetoden, a kontantmetod invoice that was never booked would only clear
  # 2440 and its cost and ingående moms would never be booked.
  read = await attempt(session, "SELECT accounting_method FROM company_settings WHERE company_id = :c", {"c": company_id})
  method = check_accounting_method(SettingsRead(data=read.first, error=read.error))
  if not method.ok:
    log.error("supplier bank match refused: accounting method unavailable", error=str(method.error))
    return _refusal(method.code or "ACCOUNTING_METHOD_UNAVAILABLE", method.details)

  # Credit the cash account THIS transaction belongs to, never the sticky last_supplier_payment_account.
  payment_account = await resolve_settlement_account(session, company_id, transaction["cash_account_id"], log)

  # A storno cannot be taken back, so every refusal the payment can still meet runs before it: the account the generated rows
  # credit must be in the chart (custom lines name their own accounts, checked with their balance).
  if replaced and not custom_lines:
    missing = await account_validation.find_unresolvable_accounts(session, company_id, [payment_account])
    if missing:
      return _refusal("ACCOUNTS_NOT_IN_CHART", error=AccountsNotInChartError(missing))

  # Faktureringsmetoden with defer_invoice_booking: an invoice registered without its verifikat is booked first by the Bokför
  # step, then paid. Its dry run runs every check first, so a refusal books nothing, and it says what the payment will clear.
  op_ctx = OperationContext(session=session, company_id=company_id, user_id=user_id, log=log)
  registration_plan = await registration_first.plan_registration_before_settlement(op_ctx, invoice, settlement_date=transaction["date"])
  if not registration_plan["ok"]:
    return registration_plan

  # The one payment plan, for edited lines too (the ledger update comes from it), refused BEFORE any verifikat so a doomed
  # match never burns a voucher number.
  try:
    fx = await supplier_bank_match_fx(
      session,
      company_id,
      invoice,
      transaction,
      pending_payable_sek=registration_plan["payableSek"] if registration_plan["required"] else None,
    )
  except PortStub:
    raise
  except Exception as err:
    return _refusal("MATCH_SI_JE_FAILED", error=err)
  planned = invoices.plan_supplier_bank_match({"invoice": invoice, "transaction": transaction, "accountingMethod": method.accounting_method, **fx})
  if not planned["ok"]:
    return _refusal(planned["code"], planned["details"])
  plan = planned["plan"]

  # One open-period gate for every booking shape below.
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, transaction["date"])
  if not fiscal_period_id:
    return _refusal("INVOICE_PAID_NO_FISCAL_PERIOD", {"paymentDate": transaction["date"]})

  # User-edited lines must balance and name accounts the engine can resolve: both refused before the registration and the
  # storno below, which the engine's own refusal at posting would otherwise leave standing.
  if custom_lines:
    balance = line_balance(custom_lines)
    if not balance.balanced:
      return _refusal("INVOICE_PAID_LINES_UNBALANCED", {"totalDebit": balance.total_debit, "totalCredit": balance.total_credit})
    unresolvable = await account_validation.find_unresolvable_accounts(session, company_id, [line["account_number"] for line in custom_lines])
    if unresolvable:
      return _refusal("ACCOUNTS_NOT_IN_CHART", error=AccountsNotInChartError(unresolvable))

  # An API key's unattended ceiling, on the payment verifikat: the engine refuses it at commit too, but by then the
  # registration or the storno would stand without the payment.
  if actor_unattended_ceiling() is not None:
    payment_lines = custom_lines or bank_match.build_supplier_bank_match_lines(invoice, plan["booking"], payment_account)["lines"]
    over_ceiling = unattended_ceiling_refusal(debit_total(payment_lines))
    if over_ceiling is not None:
      return _refusal(over_ceiling.code, error=over_ceiling)

  registration = await registration_first.book_registration_before_settlement(op_ctx, registration_plan)
  if not registration["ok"]:
    return registration

  # The row's own categorization, which the person asked to replace: reversed last, once nothing above can refuse. The engine
  # releases the row with the storno. Through the posting port: while POSTING_EVENTS is on, the storno records ledger.storno of
  # the bank line, user_created as on the uncategorize door, dated the day.
  if replaced:
    try:
      await posting_port.reverse_journal_entry(
        session,
        company_id,
        user_id,
        entry_id=replaced,
        event=lambda: bank_line_storno_business_event(transaction_id, today_iso_stockholm(), link_basis_columns("user_created")),
      )
    except PortStub:
      raise
    except Exception as err:
      log.exception("supplier bank match: storno of the row's own booking failed", error=str(err), journalEntryId=replaced)
      return _refusal("MATCH_SI_JE_FAILED", error=err)
    await invoices.log_match_event(
      session,
      user_id,
      transaction_id,
      "storno_conflict_resolved",
      {"supplierInvoiceId": supplier_invoice_id, "previousState": {"journal_entry_id": replaced}, "newState": {"journal_entry_id": None}},
    )

  def posting() -> SupplierPaymentPostingContext:
    """The door's side of the purchase.paid event, read only while the port is on."""
    return {"link_basis": link_basis_columns_for(args["linkBasis"]), "settled_amount": plan["settledAmount"]}

  try:
    if custom_lines:
      entry_input = {
        "fiscal_period_id": fiscal_period_id,
        "entry_date": transaction["date"],
        "description": build_supplier_description(
          "Utbetalning leverantörsfaktura",
          supplier_invoice_reference(invoice.get("supplier_invoice_number"), invoice.get("arrival_number")),
          (invoice.get("supplier") or {}).get("name") or None,
        ),
        "source_type": "supplier_invoice_cash_payment" if plan["booking"]["kind"] == "cash" else "supplier_invoice_paid",
        "source_id": invoice["id"],
        "bank_booking_context": [bank_booking_context(transaction, payment_account)],
        "lines": custom_lines,
      }
      journal_entry = await posting_port.post_journal_entry(
        session,
        company_id,
        user_id,
        event=lambda: supplier_invoice_payment_business_event(
          invoice, entry_input, payment_account=payment_account, generated=False, bank_line=True, context=posting()
        ),
        input_=entry_input,
      )
    else:
      # The generator the plan names, with every input it carries: the lines the preview shows.
      journal_entry = await bank_match.create_supplier_bank_match_entry(
        session,
        company_id,
        user_id,
        {"invoice": invoice, "booking": plan["booking"], "paymentAccount": payment_account, "transaction": transaction, "posting": posting},
      )
  except PortStub:
    raise
  except Exception as err:
    log.exception("failed to create supplier invoice payment journal entry", error=str(err))
    # A failed payment voucher fails the whole match. A foreign invoice with no usable rate maps to the registered 400
    # (dispatch on its code), a bookkeeping error to its own structured answer.
    code = getattr(err, "code", None)
    if code == "SI_FX_RATE_MISSING":
      return _refusal("SI_FX_RATE_MISSING", error=err)
    if is_bookkeeping_error(err):
      return _refusal(code if isinstance(code, str) else "MATCH_SI_JE_FAILED", error=err)
    return _refusal("MATCH_SI_JE_FAILED", {"reason": get_error_message(err)})
  if not journal_entry or not journal_entry.get("id"):
    return _refusal("MATCH_SI_JE_FAILED")
  payment_entry_id = str(journal_entry["id"])

  # Claim the bank row right after its payment verifikat posts, as a compare-and-set on what the gate read: a concurrent
  # booking or match of the row makes this a no-op, and the verifikat just posted is cancelled instead of standing next to the
  # other booking. The pointer the gate let through is null, a verifikat no longer posted, or the categorization reversed
  # above, which the storno released to null: the pointer read is tried first, then none.
  link_columns = link_basis_columns_for(args["linkBasis"])

  async def claim_row(pointer: str | None) -> tuple[int, DBAPIError | None]:
    return await _update(
      session,
      """
        UPDATE transactions SET supplier_invoice_id = CAST(:si AS uuid), potential_supplier_invoice_id = NULL, journal_entry_id = CAST(:je AS uuid),
               is_business = true, reconciliation_method = NULL, link_basis = :basis, link_evidence = CAST(:evidence AS jsonb)
        WHERE id = CAST(:id AS uuid) AND company_id = :c AND supplier_invoice_id IS NULL AND journal_entry_id IS NOT DISTINCT FROM CAST(:pointer AS uuid)
        RETURNING id
      """,
      {
        "si": supplier_invoice_id,
        "je": payment_entry_id,
        "basis": link_columns["link_basis"],
        "evidence": None if link_columns["link_evidence"] is None else json.dumps(link_columns["link_evidence"]),
        "id": transaction_id,
        "c": company_id,
        "pointer": pointer,
      },
    )

  read_pointer = transaction.get("journal_entry_id")
  claimed, claim_error = await claim_row(read_pointer)
  if read_pointer and claim_error is None and claimed == 0:
    claimed, claim_error = await claim_row(None)
  if claim_error is not None or claimed == 0:
    await cancel_orphaned_payment_entry(session, company_id, user_id, payment_entry_id, _RACED)
    if claim_error is not None:
      log.error("failed to link transaction to supplier invoice", error=pg_error_message(claim_error))
      return _refusal("MATCH_SI_LINK_TX_FAILED")
    return _refusal("MATCH_SI_TX_ALREADY_BOOKED", {"journal_entry_id": None, "voucher": None, "via": "concurrent", "storno_allowed": False})

  async def unwind(explanation: str, *, undo_invoice: bool) -> None:
    """Undo what this call wrote after the payment verifikat, newest first, and cancel the verifikat: a match that stops here
    must leave neither a payment verifikat with no payment nor an invoice settled by a cancelled one. Each write is a
    compare-and-set on this call's own verifikat, so nothing a concurrent request wrote is touched."""
    if undo_invoice:
      _, error = await _update(
        session,
        """
          UPDATE supplier_invoices SET status = :status, remaining_amount = :remaining, paid_amount = :paid,
                 paid_at = CAST(CAST(:paid_at AS text) AS timestamptz), payment_journal_entry_id = CAST(:prior AS uuid), transaction_id = CAST(:tx AS uuid)
          WHERE id = CAST(:id AS uuid) AND company_id = :c AND payment_journal_entry_id = CAST(:je AS uuid) RETURNING id
        """,
        {
          "status": invoice["status"],
          "remaining": _db_number(invoice["remaining_amount"]),
          "paid": _db_number(invoice["paid_amount"]),
          "paid_at": invoice.get("paid_at"),
          "prior": invoice.get("payment_journal_entry_id"),
          "tx": invoice.get("transaction_id"),
          "id": supplier_invoice_id,
          "c": company_id,
          "je": payment_entry_id,
        },
      )
      if error is not None:
        log.error("supplier bank match: invoice ledger update not undone", error=pg_error_message(error), journalEntryId=payment_entry_id)
    _, release_error = await _update(
      session,
      """
        UPDATE transactions SET supplier_invoice_id = NULL, potential_supplier_invoice_id = CAST(:potential AS uuid), journal_entry_id = NULL,
               is_business = :is_business
        WHERE id = CAST(:id AS uuid) AND company_id = :c AND journal_entry_id = CAST(:je AS uuid) RETURNING id
      """,
      {
        "potential": transaction.get("potential_supplier_invoice_id"),
        "is_business": None if replaced else transaction.get("is_business"),
        "id": transaction_id,
        "c": company_id,
        "je": payment_entry_id,
      },
    )
    if release_error is not None:
      log.error("supplier bank match: bank row not released", error=pg_error_message(release_error), journalEntryId=payment_entry_id)
    await cancel_orphaned_payment_entry(session, company_id, user_id, payment_entry_id, explanation)

  # Ledger update from the plan computed up front. An öre-absorbed settlement reports remaining 0 / status paid: the residual
  # lives on 3740, not the supplier ledger.
  new_remaining, new_paid_amount = plan["newRemaining"], plan["newPaidAmount"]
  is_fully_paid, new_status = plan["isFullyPaid"], plan["newStatus"]
  paid_at = invoices.paid_at_from_date(transaction["date"]) if is_fully_paid else None
  updated, update_error = await _update(
    session,
    """
      UPDATE supplier_invoices SET status = :status, remaining_amount = :remaining, paid_amount = :paid,
             paid_at = CAST(CAST(:paid_at AS text) AS timestamptz), payment_journal_entry_id = CAST(:je AS uuid), transaction_id = CAST(:tx AS uuid)
      WHERE id = CAST(:id AS uuid) AND company_id = :c AND status = ANY(CAST(:statuses AS text[])) RETURNING id
    """,
    {
      "status": new_status,
      "remaining": _db_number(new_remaining),
      "paid": _db_number(new_paid_amount),
      "paid_at": paid_at,
      "je": payment_entry_id,
      "tx": transaction_id,
      "id": supplier_invoice_id,
      "c": company_id,
      "statuses": list(MATCHABLE_SUPPLIER_INVOICE_STATUSES),
    },
  )
  if update_error is not None:
    log.error("failed to update supplier invoice", error=pg_error_message(update_error))
    await unwind("Automatiskt makulerad: matchningen kunde inte sparas", undo_invoice=False)
    return _refusal("MATCH_SI_INVOICE_UPDATE_FAILED", error=update_error)
  if updated == 0:
    # Settled by a concurrent request: the verifikat belongs to no payment.
    await unwind(_RACED, undo_invoice=False)
    return _refusal("MATCH_SI_NOT_OPEN")

  # The row stores the debt settled, including any 3740 adjustment: the cash stays on the bank row and the payment account's
  # line.
  recorded = await record_supplier_invoice_payment_row(
    session,
    {
      "userId": user_id,
      "companyId": company_id,
      "invoice": invoice,
      "paymentDate": transaction["date"],
      "newPaidAmount": new_paid_amount,
      "journalEntryId": payment_entry_id,
      "transactionId": transaction_id,
      "linkBasis": args["linkBasis"],
    },
  )
  if not recorded["ok"]:
    # 23505: this row already pays this invoice. Either way the payment is not recorded, so nothing this call wrote may stay.
    await unwind("Automatiskt makulerad: betalningen kunde inte registreras på leverantörsfakturan", undo_invoice=True)
    if recorded.get("code") == "23505":
      return _refusal("MATCH_SI_DUPLICATE_PAYMENT")
    log.error("failed to record supplier invoice payment", error=recorded["error"])
    return _refusal("MATCH_SI_RECORD_PAYMENT_FAILED")

  # The invoice is settled: every OTHER transaction still suggesting it is dead (issue #1259).
  if is_fully_paid:
    await invoices.clear_settled_invoice_suggestions(session, str(company_id), "supplier_invoice", supplier_invoice_id, {"exceptTransactionId": transaction_id})

  # The bank row's own underlag, as on every booking of a row (BFL 5 kap 6-7 §), after the last step that can unwind:
  # anchoring cannot be undone. The match stands either way.
  await inbox_underlag.propagate_underlag_for_booked_transaction(session, company_id, transaction_id, payment_entry_id)
  # The supplier invoice's own retained document must sit on a posted verifikat too (no-op when already anchored).
  await anchor_supplier_invoice_document(session, company_id, supplier_invoice_id)

  await invoices.log_match_event(
    session,
    user_id,
    transaction_id,
    match["action"],
    {
      "supplierInvoiceId": supplier_invoice_id,
      "matchConfidence": match["confidence"],
      "matchMethod": match["method"],
      "newState": {
        "status": new_status,
        "paid_amount": new_paid_amount,
        "remaining_amount": new_remaining,
        # The verifikat a person dismissed as not this payment (force).
        **({"dismissed_duplicate_journal_entry_id": dismissed_duplicate_id} if dismissed_duplicate_id else {}),
        **(match.get("newState") or {}),
      },
    },
  )

  settled_invoice = {
    **invoice,
    "status": new_status,
    "remaining_amount": new_remaining,
    "paid_amount": new_paid_amount,
    "paid_at": paid_at,
    "payment_journal_entry_id": payment_entry_id,
    "transaction_id": transaction_id,
  }
  try:
    await event_bus.emit(
      event(
        SupplierInvoiceMatchConfirmed(
          supplier_invoice=settled_invoice,
          transaction={
            **transaction,
            "supplier_invoice_id": supplier_invoice_id,
            "potential_supplier_invoice_id": None,
            "journal_entry_id": payment_entry_id,
            "is_business": True,
          },
          user_id=str(user_id),
          company_id=str(company_id),
        )
      ),
      session=session,
    )
  except Exception as err:
    log.warning("supplier_invoice.match_confirmed event emission failed", error=str(err))
  # A match that settles the invoice in full is its supplier_invoice.paid transition; the CAS admits one winner.
  await invoices.emit_supplier_invoice_paid_if_settled(
    session,
    {
      "newStatus": new_status,
      "supplierInvoice": settled_invoice,
      "paymentAmount": plan["settledAmount"],
      "userId": str(user_id),
      "companyId": str(company_id),
    },
  )

  return {
    "ok": True,
    "journalEntryId": payment_entry_id,
    "plan": plan,
    "settledInvoice": settled_invoice,
    "paidAt": paid_at,
    "registrationJournalEntryId": registration["journalEntryId"] if registration["bookedHere"] else None,
    "paymentRowId": recorded["id"],
  }
