"""Link a bank transaction to an already-posted journal entry without creating new bookkeeping (port of
src/lib/transactions/link-journal-entry.ts, ported early by banking.api.02).

Optionally settles a customer invoice in the same call: an invoice_payments row pointing at the existing verifikat
and the invoice status flipped under an optimistic lock. Shared by POST /transactions/{id}/link-journal-entry (the
duplicate-payment UI) and the MCP commit handler (gnubok_link_transaction_to_journal_entry). NEVER creates a journal
entry; the match log records 'linked_to_existing_voucher'.
"""

from decimal import Decimal
from typing import Any, Literal, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.common.logger import create_logger
from api.common.structured_errors import conflict_code
from api.events.bus import event_bus
from api.events.types import InvoiceMatchConfirmed, event
from api.invoices import service as invoices
from api.money import js_round2, round_ore, to_double
from api.transactions.inbox_underlag import propagate_underlag_for_booked_transaction
from api.transactions.is_booked import has_bank_line_junction_row

log = create_logger("transactions/link-journal-entry")

_OPEN = ("sent", "overdue", "partially_paid")


class LinkTransactionJournalEntryResult(TypedDict):
  transactionId: str
  journalEntryId: str
  voucherLabel: str
  invoiceId: str | None
  invoiceStatus: Literal["paid", "partially_paid"] | None
  paidAmount: Any
  remainingAmount: Any


class InvoiceLedgerUpdate(TypedDict):
  newPaidAmount: Decimal
  newRemaining: Decimal | int
  isFullyPaid: bool
  newStatus: Literal["paid", "partially_paid"]
  paymentAmount: Decimal


def invoice_ledger_update(tx_amount: Any, paid_amount: Any, remaining_amount: Any, total: Any) -> InvoiceLedgerUpdate:
  """The invoice's new ledger state once a same-currency bank line of `tx_amount` is linked to it, in doubles as the
  TS computed it: paid_amount + amount (Math.round(x*100)/100), the remaining amount (stored, else total - paid) less
  the amount, clamped at 0, the status it settles to, and the invoice.paid event's paymentAmount
  (roundOre(newPaid - paid_amount))."""
  amount = to_double(tx_amount)
  prior_paid = to_double(paid_amount or 0)
  new_paid_amount = js_round2(prior_paid + amount)
  current_remaining = to_double(remaining_amount) if remaining_amount is not None else to_double(total) - prior_paid
  new_remaining = max(0, js_round2(current_remaining - amount))
  is_fully_paid = new_remaining <= 0
  return {
    "newPaidAmount": new_paid_amount,
    "newRemaining": new_remaining,
    "isFullyPaid": is_fully_paid,
    "newStatus": "paid" if is_fully_paid else "partially_paid",
    "paymentAmount": round_ore(to_double(new_paid_amount) - to_double(paid_amount if paid_amount is not None else 0)),
  }


def format_voucher_label(voucher_series: str | None, voucher_number: int | str | None) -> str:
  """Canonical verifikat-label format `${series}-${number}` (e.g. "A-12"), shared by the MCP staging preview and the
  committed result so the label in the audit trail is the one the user approved (BFL 5 kap 7§)."""
  series = voucher_series if voucher_series is not None else "A"
  num = voucher_number if voucher_number is not None else ""
  return series if num == "" else f"{series}-{num}"


async def has_live_journal_entry_link(session: AsyncSession, company_id: Any, journal_entry_id: Any) -> bool:
  """Whether `journal_entry_id` references a posted verifikat. A reversed/cancelled/draft pointer counts as no live
  link (issue #988), so the caller may overwrite it. Fails closed (True) on a read error."""
  if not journal_entry_id:
    return False
  try:
    async with session.begin_nested():
      status = (
        await session.execute(
          text("SELECT status FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": str(journal_entry_id), "c": company_id}
        )
      ).scalar_one_or_none()
  except DBAPIError:
    return True
  return status == "posted"


def _refused(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  out: dict[str, Any] = {"ok": False, "code": code}
  if details is not None:
    out["details"] = details
  return out


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.single()`: the row, or None on no row or any error."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().one_or_none()
  except DBAPIError:
    return None
  return pg_row(row) if row else None


async def link_transaction_to_journal_entry(
  session: AsyncSession, user_id: Any, company_id: Any, params: dict[str, Any], *, dry_run: bool = False
) -> dict[str, Any]:
  """`params` {transactionId, journalEntryId, invoiceId?}. {ok: true, result, dryRun?} or {ok: false, code,
  details?}."""
  transaction_id = params["transactionId"]
  journal_entry_id = params["journalEntryId"]
  invoice_id = params.get("invoiceId")

  # Data minimization (GDPR Art.5(1)(c)): only the columns validation, the CAS update and the rollback need. The
  # junction rides along: a bulk-booked or split row keeps journal_entry_id NULL and must still refuse.
  row = await _one(
    session,
    """
      SELECT t.id, t.date, t.amount, t.currency, t.exchange_rate, t.journal_entry_id, t.invoice_id, t.is_business,
             t.potential_invoice_id, t.potential_supplier_invoice_id, t.potential_rot_rut_payout_request_id,
             COALESCE((
               SELECT json_agg(json_build_object('journal_entry_id', l.journal_entry_id, 'role', l.role) ORDER BY l.created_at, l.id)
               FROM transaction_voucher_links l WHERE l.transaction_id = t.id
             ), '[]'::json) AS transaction_voucher_links
      FROM transactions t WHERE t.id = CAST(:id AS uuid) AND t.company_id = :c
    """,
    {"id": transaction_id, "c": company_id},
  )
  if row is None:
    return _refused("TX_CATEGORIZE_TX_NOT_FOUND")
  junction_links = row.pop("transaction_voucher_links")
  transaction = row
  if has_bank_line_junction_row(junction_links):
    bank_line = next(r for r in junction_links if (r.get("role") or "bank_line") == "bank_line")
    return _refused("LINK_TX_TX_ALREADY_LINKED", {"existingJournalEntryId": bank_line["journal_entry_id"]})

  # Only a LIVE (posted) pointer blocks re-linking; a storno's stale pointer is overwritten below (issue #988).
  if transaction["journal_entry_id"] and await has_live_journal_entry_link(session, company_id, transaction["journal_entry_id"]):
    return _refused("LINK_TX_TX_ALREADY_LINKED", {"existingJournalEntryId": transaction["journal_entry_id"]})

  journal_entry = await _one(
    session,
    "SELECT id, status, voucher_series, voucher_number, entry_date FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = :c",
    {"id": journal_entry_id, "c": company_id},
  )
  if journal_entry is None:
    return _refused("LINK_TX_JE_NOT_FOUND")
  if journal_entry["status"] != "posted":
    return _refused("LINK_TX_JE_NOT_POSTED", {"currentStatus": journal_entry["status"]})

  invoice: dict[str, Any] | None = None
  new_paid_amount: Any = 0
  new_remaining: Any = 0
  is_fully_paid = False
  new_status: Literal["paid", "partially_paid"] = "paid"
  payment_amount = Decimal(0)

  if invoice_id:
    # Explicit column list (GDPR Art.5(1)(c) / SOC 2 CC6.1): a new PII column on invoices does not widen this read.
    invoice_row = await _one(
      session,
      """
        SELECT i.id, i.status, i.total, i.paid_amount, i.remaining_amount, i.currency, i.exchange_rate, i.paid_at, i.invoice_number,
               i.credited_invoice_id, (SELECT json_build_object('name', cu.name) FROM customers cu WHERE cu.id = i.customer_id) AS customer
        FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = :c
      """,
      {"id": invoice_id, "c": company_id},
    )
    if invoice_row is None:
      return _refused("LINK_TX_INVOICE_NOT_FOUND")
    if invoice_row["credited_invoice_id"]:
      return _refused("LINK_TX_INVOICE_CREDIT_NOTE")
    if invoice_row["status"] not in _OPEN:
      return _refused("LINK_TX_INVOICE_NOT_OPEN", {"currentStatus": invoice_row["status"]})
    invoice = invoice_row

    # paid_amount / remaining_amount are in the invoice's currency: same-currency only here; cross-currency goes
    # through match-invoice, which posts the FX difference (BFL 5 kap 2§).
    if transaction["currency"] != invoice["currency"]:
      return _refused("LINK_TX_INVOICE_CURRENCY_MISMATCH", {"transactionCurrency": transaction["currency"], "invoiceCurrency": invoice["currency"]})

    update = invoice_ledger_update(transaction["amount"], invoice["paid_amount"], invoice["remaining_amount"], invoice["total"])
    new_paid_amount, new_remaining = update["newPaidAmount"], update["newRemaining"]
    is_fully_paid, new_status, payment_amount = update["isFullyPaid"], update["newStatus"], update["paymentAmount"]

  def result(voucher_label: str) -> LinkTransactionJournalEntryResult:
    return {
      "transactionId": transaction_id,
      "journalEntryId": journal_entry_id,
      "voucherLabel": voucher_label,
      "invoiceId": invoice_id if invoice_id is not None else None,
      "invoiceStatus": new_status if invoice else None,
      "paidAmount": new_paid_amount if invoice else None,
      "remainingAmount": new_remaining if invoice else None,
    }

  voucher_label = format_voucher_label(journal_entry["voucher_series"], journal_entry["voucher_number"])
  # Dry run (the v1 ?dry_run=true door): every check above ran on the same reads; nothing is written.
  if dry_run:
    return {"ok": True, "dryRun": True, "result": result(voucher_label)}

  # Snapshot for the compensating rollback if a later step fails.
  prior_tx_state = {
    "journal_entry_id": transaction["journal_entry_id"],
    "invoice_id": transaction["invoice_id"],
    "potential_invoice_id": transaction["potential_invoice_id"],
    "potential_supplier_invoice_id": transaction["potential_supplier_invoice_id"],
    "potential_rot_rut_payout_request_id": transaction["potential_rot_rut_payout_request_id"],
    "is_business": transaction["is_business"],
  }

  # Optimistic lock on the validated pointer: NULL for a free row, or the exact stale id being detached.
  previous_journal_entry_id = transaction["journal_entry_id"]
  pointer = "journal_entry_id IS NULL" if previous_journal_entry_id is None else "journal_entry_id = CAST(:prev AS uuid)"
  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text(f"""
            UPDATE transactions SET journal_entry_id = CAST(:je AS uuid), invoice_id = CAST(:inv AS uuid), potential_invoice_id = NULL,
                   potential_supplier_invoice_id = NULL, potential_rot_rut_payout_request_id = NULL, is_business = true
            WHERE id = CAST(:id AS uuid) AND company_id = :c AND {pointer}
            RETURNING id
          """),
          {"je": journal_entry_id, "inv": invoice_id, "id": transaction_id, "c": company_id, "prev": previous_journal_entry_id},
        )
      ).all()
  except DBAPIError as e:
    message = pg_error_message(e)
    return _refused(conflict_code(message) if pg_error_code(e) == "PT409" else "LINK_TX_DB_ERROR", {"reason": message})
  # CAS lost: a concurrent linker changed the pointer. Fail BEFORE any invoice side effect.
  if not updated:
    return _refused("LINK_TX_TX_ALREADY_LINKED", {"existingJournalEntryId": previous_journal_entry_id})

  async def rollback_tx_link(reason: str) -> None:
    """SOC 2 PI1.3: a failed rollback is surfaced (ids only) so reconciliation can repair the divergence."""
    try:
      async with session.begin_nested():
        await session.execute(
          text("""
            UPDATE transactions SET journal_entry_id = :journal_entry_id, invoice_id = :invoice_id, potential_invoice_id = :potential_invoice_id,
                   potential_supplier_invoice_id = :potential_supplier_invoice_id,
                   potential_rot_rut_payout_request_id = :potential_rot_rut_payout_request_id, is_business = :is_business
            WHERE id = CAST(:id AS uuid) AND company_id = :c
          """),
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
              WHERE id = CAST(:id AS uuid) AND company_id = :c AND status IN ('sent', 'overdue', 'partially_paid')
              RETURNING id
            """),
            {"status": new_status, "paid_at": paid_at, "paid": new_paid_amount, "remaining": new_remaining, "id": invoice_id, "c": company_id},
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
      "newState": {"journal_entry_id": journal_entry_id, "invoice_id": invoice_id, "invoice_status": new_status if invoice else None},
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
          "paymentAmount": payment_amount,
          "paymentDate": transaction["date"],
          "userId": str(user_id),
          "companyId": str(company_id),
        },
      )

  return {"ok": True, "result": result(voucher_label)}
