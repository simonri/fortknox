"""Link a bank transaction to an already-posted journal entry without creating new bookkeeping (port of
src/lib/transactions/link-journal-entry.ts at f55bc8614, ported early by banking.api.02 and banking.delta.14).

Optionally settles a customer invoice in the same call: an invoice_payments row pointing at the existing verifikat
and the invoice status flipped under an optimistic lock. Shared by POST /transactions/{id}/link-journal-entry (the
duplicate-payment UI, where the user confirms the suggested voucher) and the operation transactions.link-journal-entry
(v1, the MCP tool gnubok_link_transaction_to_journal_entry and its approval). The bank side (which pairs may link, and the
locked pointer write) is the bank link core, api.transactions.bank_link, shared with the reconciliation page's manual_link.

Creates no payment entry: the existing verifikat is the payment. The one exception is the sale of an invoice the company
books in a separate step (faktureringsmetoden with defer_invoice_booking) and has not booked yet: when the linked verifikat
clears the receivable (credits 151x), the Bokför step books the sale first, on its invoice date (api.invoices.sale_first), so
1510 never carries a credit no sale debited. A verifikat that books the revenue itself never gets that far: the settlement
side (api.invoices.invoice_settlement_side, #3440) refuses it for every invoice outside kontantmetoden.

A key, an agent or cron may not link a row a booking review rule matches (accounted#130, BOOKING_REVIEW_REQUIRED).
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.booking_review_check import is_person_review, match_booking_of_rows
from api.bookkeeping.booking_review_rules import load_active_booking_review_rules
from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.ledger_carried_sek import carried_sek_of
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.logger import create_logger
from api.common.structured_errors import conflict_code
from api.currency.currency_utils import is_kronor_currency
from api.events.bus import event_bus
from api.events.types import InvoiceMatchConfirmed, event
from api.invoices import sale_first
from api.invoices import service as invoices
from api.invoices.apply_invoice_payment import ROT_RUT_RECEIVABLE_ACCOUNT
from api.invoices.customer_loss_doubtful import release_doubtful_reserve_after_change
from api.invoices.invoice_settlement_side import resolve_invoice_settlement_side
from api.invoices.matchable_statuses import MATCHABLE_INVOICE_STATUSES
from api.invoices.voucher_matching_shared import SettlementVoucher, VoucherPaymentUse, stored_remaining, voucher_capacity
from api.money import equal_ore, round_ore, sum_ore, to_double
from api.reconciliation import db
from api.transactions import link_learning
from api.transactions.bank_link import BankLinkRefusal, bank_link_method, prepare_bank_link, write_bank_link
from api.transactions.inbox_underlag import propagate_underlag_for_booked_transaction
from api.transactions.invoice_document_refusal import has_active_credit_note
from api.transactions.is_booked import has_live_journal_entry_link as has_live_journal_entry_link

log = create_logger("transactions/link-journal-entry")

# Data minimization (GDPR Art.5(1)(c)): what the checks, the rollback and the events need of the row.
_TX_COLUMNS = (
  "id",
  "date",
  "amount",
  "amount_sek",
  "currency",
  "exchange_rate",
  "description",
  "merchant_name",
  "original_description",
  "cash_account_id",
  "journal_entry_id",
  "reconciliation_method",
  "invoice_id",
  "is_business",
  "is_ignored",
  "potential_invoice_id",
  "potential_supplier_invoice_id",
  "potential_rot_rut_payout_request_id",
)


class LinkTransactionJournalEntryResult(TypedDict):
  transactionId: str
  journalEntryId: str
  voucherLabel: str
  invoiceId: str | None
  invoiceStatus: Literal["paid", "partially_paid"] | None
  paidAmount: Any
  remainingAmount: Any
  # The sale verifikat this link booked first (defer_invoice_booking).
  saleJournalEntryId: str | None


class LinkTransactionJournalEntrySubject(TypedDict):
  """What a dry run read on the way, so an approver can recognise the pair."""

  transactionDescription: str | None
  transactionAmount: Any
  transactionCurrency: str
  transactionDate: str
  voucherDate: str
  invoiceNumber: str | None
  # The sale verifikat the link books first (defer_invoice_booking), as the Bokför dry run builds it.
  saleEntry: dict[str, Any] | None


class LinkTransactionJournalEntryOutcome(TypedDict):
  ok: bool
  result: NotRequired[LinkTransactionJournalEntryResult]
  dryRun: NotRequired[bool]
  subject: NotRequired[LinkTransactionJournalEntrySubject]
  code: NotRequired[str]
  details: NotRequired[dict[str, Any]]


def _refused(code: str, details: dict[str, Any] | None = None) -> LinkTransactionJournalEntryOutcome:
  if details is None:
    return {"ok": False, "code": code}
  return {"ok": False, "code": code, "details": details}


def _link_refusal(refusal: BankLinkRefusal) -> LinkTransactionJournalEntryOutcome:
  """linkRefusal: a refusal of the bank link core as this door's structured error code, on the dry run and the approval
  alike, instead of the database's bank-anchor guard answering at the write."""
  match refusal.code:
    case "TRANSACTION_NOT_FOUND":
      return _refused("TX_CATEGORIZE_TX_NOT_FOUND")
    case "TRANSACTION_ALREADY_LINKED":
      return _refused("LINK_TX_TX_ALREADY_LINKED", {"existingJournalEntryId": refusal.existing_journal_entry_id})
    case "TRANSACTION_IGNORED":
      return _refused("LINK_TX_TX_IGNORED")
    case "ENTRY_NOT_FOUND":
      return _refused("LINK_TX_JE_NOT_FOUND")
    case "ENTRY_NOT_POSTED" | "ENTRY_REVERSED":
      return _refused("LINK_TX_JE_NOT_POSTED", {"currentStatus": refusal.entry_status})
    case "ENTRY_NOT_BANK_MOVEMENT":
      return _refused("LINK_TX_JE_NOT_BANK_MOVEMENT")
    case "CURRENCY_MISMATCH":
      return _refused("BANK_BOOKING_CURRENCY_MISMATCH", {"reason": refusal.error})
    case "VOUCHER_BANK_LEG_CONSUMED":
      # Its own code, so an agent books the row instead of retrying the link (GitHub #3507).
      leg = refusal.bank_leg
      return _refused(
        "VOUCHER_BANK_LEG_CONSUMED",
        {
          "reason": refusal.error,
          "booked": leg.booked if leg else None,
          "held": leg.held if leg else None,
          "remaining": leg.remaining if leg else None,
        },
      )
    case _:
      # NOT_SETTLED, BANK_ANCHOR_REFUSED (a verifikat that books nothing in the row's direction) and
      # TRANSACTION_OTHER_ACCOUNT (impossible on the row's own account): the bank-anchor guard's answer at the write.
      return _refused("BANK_ANCHOR_SETTLEMENT_CHANGED", {"reason": refusal.error})


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.single()`: the row, or None on no row or any error."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().one_or_none()
  except DBAPIError:
    return None
  return pg_row(row) if row else None


async def _verifikat_clears_receivable(session: AsyncSession, journal_entry_id: str) -> bool | None:
  """verifikatClearsReceivable: whether the verifikat's lines clear the receivable (credit 151x), the payment the sale must
  be booked before. None when the lines cannot be read."""
  lines, error = await db.attempt(
    session,
    lambda: db.rows(
      session, "SELECT account_number, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid)", {"je": journal_entry_id}
    ),
  )
  if error is not None:
    log.warn("failed to read the linked verifikat lines for the sale-first check", {"journalEntryId": journal_entry_id, "error": pg_error_message(error)})
    return None
  return sale_first.clears_receivable(lines or [])


async def _clears_booked_ore(
  session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], journal_entry_id: str, row_amount: Any, side_lines: Sequence[Mapping[str, Any]]
) -> bool:
  """clearsBookedOre: whether the bank row and the linked verifikat settle in full a SEK invoice whose own verifikat booked
  the öresavrundning. carried_sek_of answers what 1510 carries for it only then, and both the row and what the verifikat's
  151x credit has left after the rows of other invoices it settles must be exactly that. A failed read answers False: the
  row is then planned against the remainder."""
  if not is_kronor_currency(invoice["currency"]):
    return False
  try:
    async with session.begin_nested():
      carried = await carried_sek_of(session, company_id, "customer", invoice)
  except Exception as err:
    log.warn(
      "carried SEK read failed; the row is planned against the remainder", {"companyId": str(company_id), "invoiceId": invoice["id"], "message": str(err)}
    )
    return False
  if carried is None or not equal_ore(row_amount, carried):
    return False
  rows, error = await db.attempt(
    session,
    lambda: db.rows(
      session,
      "SELECT invoice_id, amount, currency FROM invoice_payments WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:je AS uuid)",
      {"c": str(company_id), "je": journal_entry_id},
    ),
  )
  if error is not None:
    log.warn(
      "payment rows of the verifikat unreadable; the row is planned against the remainder",
      {"companyId": str(company_id), "journalEntryId": journal_entry_id, "message": pg_error_message(error)},
    )
    return False
  # 1513 is Skatteverket's ROT/RUT share, never what 1510 carries, so it is not counted.
  credited = sum_ore(line["credit_amount"] or 0 for line in side_lines if line["account_number"] != ROT_RUT_RECEIVABLE_ACCOUNT)
  uses: list[VoucherPaymentUse] = [{"invoice_id": str(row["invoice_id"]), "amount": row["amount"], "currency": row["currency"]} for row in rows or []]
  capacity = voucher_capacity(SettlementVoucher(entry={}, amount=to_double(credited), line_currency="SEK"), uses, str(invoice["id"]), "SEK")
  return capacity is not None and equal_ore(capacity[0], carried)


async def link_transaction_to_journal_entry(
  session: AsyncSession, user_id: Any, company_id: Any, params: dict[str, Any], *, dry_run: bool = False
) -> LinkTransactionJournalEntryOutcome:
  """`params` {transactionId, journalEntryId, invoiceId?}. {ok: true, result, dryRun?, subject?} or {ok: false, code,
  details?}: a link refusal, or the Bokför step's code when the sale the link books first was refused."""
  transaction_id = params["transactionId"]
  journal_entry_id = params["journalEntryId"]
  invoice_id = params.get("invoiceId")

  prepared = await prepare_bank_link(session, company_id, transaction_id=transaction_id, journal_entry_id=journal_entry_id, account_number=None)
  if isinstance(prepared, BankLinkRefusal):
    return _link_refusal(prepared)
  transaction = {column: prepared.tx[column] for column in _TX_COLUMNS}
  journal_entry = prepared.entry

  # Hard blocks (accounted#130 step 2): linking the row books it on the verifikat's lines. A key, an agent or cron may not
  # book a row a booking review rule matches that way either (a verifikat posted first, then linked); a person linking it in
  # the app has the verifikat in front of them.
  link_actor = get_actor()
  if link_actor is not None and not is_person_review(link_actor):
    rules = await load_active_booking_review_rules(session, company_id)
    if rules:
      entry_lines, _ = await db.attempt(
        session,
        lambda: db.rows(
          session,
          "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:je AS uuid)",
          {"je": journal_entry_id},
        ),
      )
      matched = await match_booking_of_rows(session, company_id, [transaction], entry_lines or [], rules)
      if matched:
        return _refused("BOOKING_REVIEW_REQUIRED", {"transaction_id": transaction_id, "matched_rules": matched})

  invoice: dict[str, Any] | None = None
  new_paid_amount: Any = 0
  new_remaining: Any = 0
  is_fully_paid = False
  new_status: Literal["paid", "partially_paid"] = "paid"

  if invoice_id:
    # Explicit column list (GDPR Art.5(1)(c) / SOC 2 CC6.1): a new PII column on invoices does not widen this read.
    invoice_row = await _one(
      session,
      """
        SELECT i.id, i.status, i.total, i.paid_amount, i.remaining_amount, i.currency, i.exchange_rate, i.paid_at, i.invoice_number,
               i.credited_invoice_id, i.journal_entry_id,
               (SELECT json_build_object('name', cu.name) FROM customers cu WHERE cu.id = i.customer_id) AS customer,
               (SELECT COALESCE(json_agg(json_build_object('id', cn.id, 'status', cn.status, 'creation_complete', cn.creation_complete)), '[]')
                FROM invoices cn WHERE cn.credited_invoice_id = i.id AND cn.company_id = i.company_id) AS credit_notes
        FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = :c
      """,
      {"id": invoice_id, "c": company_id},
    )
    if invoice_row is None:
      return _refused("LINK_TX_INVOICE_NOT_FOUND")
    # One rule with the match doors: a credit note, or an original with an active credit note, takes no payment.
    if is_credit_note_document(invoice_row) or has_active_credit_note(invoice_row):
      return _refused("LINK_TX_INVOICE_CREDIT_NOTE")
    if invoice_row["status"] not in MATCHABLE_INVOICE_STATUSES:
      return _refused("LINK_TX_INVOICE_NOT_OPEN", {"currentStatus": invoice_row["status"]})
    invoice = invoice_row

    # paid_amount / remaining_amount are in the invoice's currency: same-currency only here; cross-currency goes
    # through match-invoice, which posts the FX difference (BFL 5 kap 2§).
    if transaction["currency"] != invoice["currency"]:
      return _refused("LINK_TX_INVOICE_CURRENCY_MISMATCH", {"transactionCurrency": transaction["currency"], "invoiceCurrency": invoice["currency"]})

    # The verifikat must settle the invoice on the invoice's own side: a carried kontantmetod invoice linked to a voucher
    # that books revenue and moms would declare its moms a second time and leave 1510 open (#3440).
    side = await resolve_invoice_settlement_side(session, company_id, invoice_id)
    side_lines, error = await db.attempt(
      session,
      lambda: db.rows(
        session,
        """
          SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines
          WHERE journal_entry_id = CAST(:je AS uuid) AND account_number LIKE :prefix
        """,
        {"je": journal_entry_id, "prefix": f"{side.account_prefix}%"},
      ),
    )
    if error is not None or side_lines is None:
      return _refused("LINK_TX_DB_ERROR", {"reason": pg_error_message(error) if error is not None else ""})
    if not any(to_double(line[f"{side.entry_side}_amount"] or 0) > 0 for line in side_lines):
      return _refused("LINK_TX_INVOICE_SETTLEMENT_SIDE", {"settlementSide": side.side, "accountPrefix": side.account_prefix, "entrySide": side.entry_side})

    # A SEK invoice whose own verifikat booked the öresavrundning is settled in full when the row and the verifikat both
    # clear exactly what 151x carries for it. Otherwise the one payment plan, strict: no öre absorption, and a bank row
    # larger than the invoice's remainder is refused before anything is written.
    settles_carried = side.side == "ar_credit" and await _clears_booked_ore(session, company_id, invoice, journal_entry_id, transaction["amount"], side_lines)
    payment = invoices.plan_invoice_payment(invoice, stored_remaining(invoice) if settles_carried else transaction["amount"])
    if not payment["ok"]:
      return _refused(payment["code"], payment["details"])
    plan = payment["plan"]
    new_paid_amount, new_remaining = plan["newPaidAmount"], plan["newRemaining"]
    is_fully_paid, new_status = plan["isFullyPaid"], plan["newStatus"]

  # Faktureringsmetoden with defer_invoice_booking: an invoice sent without its verifikat gets its sale booked first when
  # the verifikat clears the receivable. Planned here, so a refusal comes before anything is written.
  sale_plan = sale_first.SALE_FIRST_NOT_REQUIRED
  # sale_first and the Bokför step behind it log through structlog, not api.common.logger.
  sale_log = structlog.get_logger("transactions/link-journal-entry").bind(transactionId=transaction_id, journalEntryId=journal_entry_id)
  sale_ctx = sale_first.SaleFirstContext(session, company_id, user_id, sale_log)
  if invoice and invoice_id:
    planned = await sale_first.plan_sale_before_settlement_by_id(sale_ctx, str(invoice_id))
    if isinstance(planned, sale_first.SaleFirstRefusal):
      return _refused(sale_first.sale_first_refusal_code(planned), planned.details)
    if planned.required:
      clears = await _verifikat_clears_receivable(session, journal_entry_id)
      if clears is None:
        return _refused("LINK_TX_DB_ERROR", {"reason": "journal entry lines unreadable"})
      if clears:
        sale_plan = planned

  # "A-12": the form the v1 voucher_label is documented in, the same on the dry run and the commit, so the label the
  # approver saw is the label the audit trail keeps (BFL 5 kap 7 §).
  voucher_label = format_voucher(journal_entry, separator="-")

  def result(sale_journal_entry_id: str | None) -> LinkTransactionJournalEntryResult:
    return {
      "transactionId": transaction_id,
      "journalEntryId": journal_entry_id,
      "voucherLabel": voucher_label,
      "invoiceId": invoice_id if invoice_id is not None else None,
      "invoiceStatus": new_status if invoice else None,
      "paidAmount": new_paid_amount if invoice else None,
      "remainingAmount": new_remaining if invoice else None,
      "saleJournalEntryId": sale_journal_entry_id,
    }

  # Dry run (the v1 ?dry_run=true door): every check above ran on the same reads; nothing is written.
  if dry_run:
    return {
      "ok": True,
      "dryRun": True,
      "result": result(None),
      "subject": {
        "transactionDescription": transaction["merchant_name"] or transaction["description"],
        "transactionAmount": transaction["amount"],
        "transactionCurrency": transaction["currency"] if transaction["currency"] is not None else "SEK",
        "transactionDate": transaction["date"],
        "voucherDate": journal_entry["entry_date"],
        "invoiceNumber": invoice["invoice_number"] if invoice else None,
        "saleEntry": sale_plan.entry if sale_plan.required else None,
      },
    }

  # Snapshot for the compensating rollback if a later step fails.
  prior_tx_state = {
    "journal_entry_id": prepared.previous_journal_entry_id,
    "reconciliation_method": transaction["reconciliation_method"],
    "invoice_id": transaction["invoice_id"],
    "potential_invoice_id": transaction["potential_invoice_id"],
    "potential_supplier_invoice_id": transaction["potential_supplier_invoice_id"],
    "potential_rot_rut_payout_request_id": transaction["potential_rot_rut_payout_request_id"],
    "is_business": transaction["is_business"],
  }
  # A link to a voucher on a sibling ledger moved the row there.
  if prepared.repoint_cash_account_id:
    prior_tx_state["cash_account_id"] = transaction["cash_account_id"]

  # The sale first: a correct booking of the sent invoice whatever happens to the link after it.
  sale = await sale_first.book_sale_before_settlement(sale_ctx, sale_plan)
  if isinstance(sale, sale_first.SaleFirstRefusal):
    return _refused(sale_first.sale_first_refusal_code(sale), sale.details)
  sale_journal_entry_id = sale.journal_entry_id if sale.booked_here else None

  written = await write_bank_link(
    session,
    company_id,
    transaction_id=transaction_id,
    journal_entry_id=journal_entry_id,
    prepared=prepared,
    fields={"invoice_id": invoice_id, "potential_invoice_id": None, "potential_supplier_invoice_id": None, "potential_rot_rut_payout_request_id": None},
    # The caller named this verifikat for this row; the request scope says whether a person approved it.
    link_basis={"basis": "user_confirmed"},
  )
  if isinstance(written, DBAPIError):
    message = pg_error_message(written)
    return _refused(conflict_code(message) if pg_error_code(written) == "PT409" else "LINK_TX_DB_ERROR", {"reason": message})
  # CAS lost: a concurrent linker changed the pointer. Fail BEFORE any invoice side effect.
  if written == "race":
    return _refused("LINK_TX_TX_ALREADY_LINKED", {"existingJournalEntryId": prepared.previous_journal_entry_id})

  async def rollback_tx_link(reason: str) -> None:
    """SOC 2 PI1.3: a failed rollback is surfaced (ids only) so reconciliation can repair the divergence."""
    columns = ", ".join(f"{column} = :{column}" for column in prior_tx_state)
    try:
      async with session.begin_nested():
        await session.execute(
          text(f"UPDATE transactions SET {columns} WHERE id = CAST(:id AS uuid) AND company_id = :c"),
          {**prior_tx_state, "id": transaction_id, "c": company_id},
        )
    except DBAPIError as e:
      log.warn(
        "failed to roll back transaction link after subsequent step failed",
        {
          "companyId": str(company_id),
          "transactionId": transaction_id,
          "journalEntryId": journal_entry_id,
          "reason": reason,
          "rollbackError": pg_error_message(e),
        },
      )

  paid_at = invoices.paid_at_from_date(transaction["date"]) if invoice and is_fully_paid else None

  if invoice and invoice_id:
    try:
      async with session.begin_nested():
        updated_rows = (
          await session.execute(
            text("""
              UPDATE invoices SET status = :status, paid_at = CAST(CAST(:paid_at AS text) AS timestamptz), paid_amount = :paid, remaining_amount = :remaining
              WHERE id = CAST(:id AS uuid) AND company_id = :c AND status = ANY(:open)
              RETURNING id
            """),
            {
              "status": new_status,
              "paid_at": paid_at,
              "paid": new_paid_amount,
              "remaining": new_remaining,
              "id": invoice_id,
              "c": company_id,
              "open": list(MATCHABLE_INVOICE_STATUSES),
            },
          )
        ).all()
    except DBAPIError as e:
      await rollback_tx_link("invoice update errored")
      return _refused("LINK_TX_DB_ERROR", {"reason": pg_error_message(e)})
    if not updated_rows:
      await rollback_tx_link("invoice optimistic lock returned 0 rows")
      return _refused("LINK_TX_INVOICE_RACE")

    # The rate effective on the PAYMENT date (ML 8 kap 21-23§): the bank row's own rate, else null.
    recorded = await invoices.record_invoice_payment_row(
      session,
      {
        "userId": str(user_id),
        "companyId": str(company_id),
        "invoice": {
          "id": invoice_id,
          "currency": invoice["currency"],
          "exchange_rate": invoice["exchange_rate"],
          "paid_amount": invoice["paid_amount"],
        },
        "paymentDate": transaction["date"],
        "newPaidAmount": new_paid_amount,
        "journalEntryId": journal_entry_id,
        "transactionId": transaction_id,
        "exchangeRate": transaction["exchange_rate"],
        "notes": "Kopplad till befintlig verifikation (ingen ny bokföring skapad)",
        "source": "link",
        # The caller named the verifikat and the invoice it settles.
        "linkBasis": {"basis": "user_confirmed"},
      },
    )
    if not recorded["ok"] and recorded.get("code") != "23505":
      try:
        async with session.begin_nested():
          await session.execute(
            text("""
              UPDATE invoices SET status = :status, paid_at = CAST(CAST(:paid_at AS text) AS timestamptz), paid_amount = :paid, remaining_amount = :remaining
              WHERE id = CAST(:id AS uuid) AND company_id = :c
            """),
            {
              "status": invoice["status"],
              "paid_at": invoice["paid_at"],
              "paid": invoice["paid_amount"] if invoice["paid_amount"] is not None else 0,
              "remaining": invoice["remaining_amount"] if invoice["remaining_amount"] is not None else invoice["total"],
              "id": invoice_id,
              "c": company_id,
            },
          )
      except DBAPIError as e:
        log.warn(
          "failed to revert invoice status after payment insert failed",
          {"companyId": str(company_id), "invoiceId": invoice_id, "rollbackError": pg_error_message(e)},
        )
      await rollback_tx_link("invoice_payments insert failed")
      return _refused("MATCH_INVOICE_RECORD_PAYMENT_FAILED")

    # The invoice is settled: every transaction still suggesting it is dead (issue #1259).
    if is_fully_paid:
      await invoices.clear_settled_invoice_suggestions(session, str(company_id), "invoice", invoice_id)

  # Complete any matched inbox items against the verifikat (underlag link + consumed stamp). Best-effort.
  await propagate_underlag_for_booked_transaction(session, company_id, transaction_id, journal_entry_id)

  await invoices.log_match_event(
    session,
    user_id,
    transaction_id,
    "linked_to_existing_voucher",
    {
      "invoiceId": invoice_id,
      "newState": {
        "journal_entry_id": journal_entry_id,
        "reconciliation_method": bank_link_method(journal_entry, transaction_id),
        "invoice_id": invoice_id,
        "invoice_status": new_status if invoice else None,
      },
    },
  )

  if invoice and invoice_id:
    settled_invoice = {**invoice, "status": new_status, "paid_at": paid_at, "paid_amount": new_paid_amount, "remaining_amount": new_remaining}
    try:
      await event_bus.emit(
        event(
          InvoiceMatchConfirmed(
            invoice=settled_invoice,
            transaction={
              **transaction,
              "journal_entry_id": journal_entry_id,
              "invoice_id": invoice_id,
              "potential_rot_rut_payout_request_id": None,
              "potential_invoice_id": None,
              "potential_supplier_invoice_id": None,
              "is_business": True,
            },
            user_id=str(user_id),
            company_id=str(company_id),
          )
        ),
        session=session,
      )
    except Exception:
      pass
    # The payment that settles the invoice in full is its invoice.paid transition. Subscribers get the full
    # committed row (re-read on this transition only).
    if new_status == "paid":
      committed = await _one(session, "SELECT * FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": invoice_id, "c": company_id})
      await invoices.emit_invoice_paid_if_settled(
        session,
        {
          "newStatus": new_status,
          "invoice": committed if committed is not None else settled_invoice,
          "paymentAmount": round_ore(to_double(new_paid_amount) - to_double(invoice["paid_amount"] or 0)),
          "paymentDate": transaction["date"],
          "userId": str(user_id),
          "companyId": str(company_id),
        },
      )

    # A befarad kundförlust reserve the payment made unnecessary comes back (Dr 1519 / Cr 6352), as on every payment path.
    await release_doubtful_reserve_after_change(session, company_id, user_id, {"invoiceId": invoice_id, "entryDate": transaction["date"], "trigger": "payment"})

  # The caller named this verifikat for this row, so the row teaches its bank text from it at once (crm#1746). A link that
  # settles an invoice teaches nothing: the invoice match is that row's next proposal.
  if not invoice_id:
    await link_learning.learn_from_bank_link(session, company_id, {"transactionId": transaction_id, "journalEntryId": journal_entry_id}, "explicit")

  return {"ok": True, "result": result(sale_journal_entry_id)}
