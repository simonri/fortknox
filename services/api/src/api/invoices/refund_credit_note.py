"""src/lib/invoices/refund-credit-note.ts (ported early by invoicing.delta.03): record the refund of a kreditfaktura, the
company paying the credit back to its customer (follow-up of crm#1435). The doors that mark an invoice paid call this when
the document is a credit note, so a refund is reached where a payment is.

The verifikat is the mirror of an invoice payment: Dr 1510 Kundfordringar (the credit the credit note's own verifikat left
there) / Cr the account the money left from, in both accounting methods. When that verifikat booked the öresavrundning (Cr
1510 1 000 / Dr 3740 0,25 on a credit of 999,75), the refund that settles the credit pays back what 1510 carries, 1 000,
and the credit note still records 999,75 settled (refund_ledger_amount), so the ledger and the kundreskontra both reach
zero. Under kontantmetoden the credit note of a paid original already reversed the revenue and the utgående moms in its
own period, so the refund moves money only and books no moms (ML 2023:200 17 kap 22-23 §§; BFL 5 kap: the refund is an
affärshändelse of its own with its own verifikation).

Order and compensation follow settle_invoice_payment: the verifikat through the posting port (the engine refuses a locked
period), then the invoice_payments row, then a compare-and-set on the credit note's paid_amount. A failed row or a lost
race cancels the just-posted voucher and removes the row, so the ledger and the reskontra never disagree."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping import engine, posting_port
from api.bookkeeping.cancel_orphaned_entry import cancel_orphaned_payment_entry
from api.bookkeeping.entry_lines import fetch_entry_lines
from api.bookkeeping.invoice_business_events import InvoicePaymentLineFacts, invoice_payment_business_event
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.link_stamp import LinkBasisInput, link_basis_columns_for
from api.bookkeeping.service import is_bookkeeping_error
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import add_days_iso
from api.common.port_stub import PortStub
from api.common.structured_errors import get_error_entry
from api.currency.currency_utils import is_ledger_currency
from api.dimensions.resolver import coerce_dimensions_bag
from api.invoices.credit_note_booked_ore import read_credit_note_booked_ore
from api.invoices.credit_note_refund_plan import (
  RECEIVABLE_ACCOUNT,
  REFUNDABLE_CREDIT_NOTE_STATUSES,
  RefundRefusal,
  plan_credit_note_refund,
  refund_ledger_amount,
)
from api.invoices.invoice_payment_row import record_invoice_payment_row, remove_invoice_payment_row
from api.invoices.paid_events import paid_at_from_date
from api.invoices.payment_date import future_payment_date_refusal
from api.invoices.rows import select_one
from api.money import ORE_TOLERANCE, round_ore, sum_ore, to_double
from api.public_v1 import service as public_v1

# Skatteverket's share of a ROT/RUT invoice: never money paid out to the customer.
_ROT_RUT_RECEIVABLE_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "rot_rut_receivable")

# A person's statement that the refund was paid.
_REFUND_LINK_BASIS: LinkBasisInput = {"basis": "user_created"}


@dataclass(frozen=True, slots=True)
class RefundRecorded:
  """`amount`: kronor refunded by this call, what the verifikat takes off 1510. `owed_after`: still owed (0 once refunded
  in full). `paid_amount`: the credit note's paid_amount after the refund (negative, like its total). `refunded_at`: set
  when this refund settles the credit note in full."""

  dry_run: bool
  amount: Decimal
  owed_after: Decimal
  lines: list[dict[str, Any]]
  journal_entry_id: str | None
  paid_amount: Decimal
  refunded_at: str | None


async def _read_credit_used(session: AsyncSession, company_id: Any, credit_note: Mapping[str, Any]) -> Decimal | None:
  """The credit the credit note's verifikat already paid other invoices with: payment rows naming that verifikat on
  another invoice (a set-off). Kronor; None for a row in another currency, which cannot be read as kronor here."""
  if not credit_note.get("journal_entry_id"):
    return Decimal(0)
  async with session.begin_nested():
    rows = (
      await session.execute(
        text("""
          SELECT amount, currency FROM invoice_payments
           WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:je AS uuid) AND invoice_id <> CAST(:i AS uuid)
        """),
        {"c": str(company_id), "je": str(credit_note["journal_entry_id"]), "i": str(credit_note["id"])},
      )
    ).all()
  if any(not is_ledger_currency(row.currency) for row in rows):
    return None
  return sum_ore([abs(row.amount or 0) for row in rows])


async def _find_booked_refund_candidates(session: AsyncSession, company_id: Any, amount: Decimal, since: str) -> list[dict[str, Any]]:
  """Posted verifikat a person booked by hand (a manual verifikat, or the outgoing bank row categorised to 1510) that
  debit 1510 with exactly this amount, dated from a week before the credit note, and that no payment row claims: the
  refund most likely booked already. Read-only; a failed read finds nothing (the guard is advisory, never a reason to
  refuse a refund)."""
  try:
    async with session.begin_nested():
      rows = await fetch_entry_lines(
        session,
        entry_columns="id, entry_date, source_type, voucher_series, voucher_number",
        line_columns="journal_entry_id",
        filter_entries=lambda q: (
          q.eq("company_id", str(company_id)).eq("status", "posted").in_("source_type", ["manual", "bank_transaction"]).gte("entry_date", since)
        ),
        filter_lines=lambda q: (
          q.eq("account_number", RECEIVABLE_ACCOUNT)
          .gte("debit_amount", round_ore(amount - ORE_TOLERANCE))
          .lte("debit_amount", round_ore(amount + ORE_TOLERANCE))
        ),
      )
      # Ten lines are enough to name: the guard only asks "already booked?".
      rows = rows[:10]
      if not rows:
        return []
      claimed = {
        str(entry_id)
        for entry_id in (
          await session.execute(
            text("SELECT journal_entry_id FROM invoice_payments WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))"),
            {"c": str(company_id), "ids": list({str(row["journal_entry_id"]) for row in rows})},
          )
        ).scalars()
      }
  except SQLAlchemyError:
    return []

  candidates: dict[str, dict[str, Any]] = {}
  for row in rows:
    entry_id = str(row["journal_entry_id"])
    entry = row.get("journal_entries")
    if entry_id in claimed or entry_id in candidates or not entry:
      continue
    candidates[entry_id] = {
      "journal_entry_id": entry_id,
      "entry_date": entry["entry_date"],
      "voucher": format_voucher(entry) if entry.get("voucher_number") else None,
      "source_type": entry["source_type"],
    }
  return list(candidates.values())


def _guard_window_start(credit_note_date: str | None, refund_date: str) -> str:
  """A week before the credit note's date: a refund paid out just before the kreditfaktura was written still counts."""
  return add_days_iso(credit_note_date if credit_note_date and credit_note_date < refund_date else refund_date, -7)


@dataclass(frozen=True, slots=True)
class RefundLines:
  amount: Decimal
  description: str
  lines: list[dict[str, Any]]


def build_credit_note_refund_lines(
  credit_note: Mapping[str, Any], owed: Decimal, settlement_account_number: str, custom_lines: Sequence[Mapping[str, Any]] | None = None
) -> RefundLines | RefundRefusal:
  """The refund's lines and amount: the person's own rows checked against the refund's shape, or the generated pair for
  the whole amount owed."""
  customer = credit_note.get("customer")
  name = customer.get("name") if isinstance(customer, Mapping) else None
  number = credit_note.get("invoice_number")
  description = f"Återbetalning kreditfaktura {'' if number is None else number}" + (f", {name}" if name else "")

  if custom_lines is None:
    dimensions = coerce_dimensions_bag(credit_note.get("default_dimensions"))
    tagged = {"dimensions": dimensions} if dimensions else {}
    return RefundLines(
      amount=owed,
      description=description,
      lines=[
        {"account_number": RECEIVABLE_ACCOUNT, "debit_amount": owed, "credit_amount": Decimal(0), "line_description": description, **tagged},
        {"account_number": settlement_account_number, "debit_amount": Decimal(0), "credit_amount": owed, "line_description": description, **tagged},
      ],
    )

  balance = line_balance(custom_lines)
  if not balance.balanced:
    return RefundRefusal("INVOICE_PAID_LINES_UNBALANCED", {"total_debit": balance.total_debit, "total_credit": balance.total_credit})
  # The refund clears the customer's credit on 1510 and nothing else: a debit elsewhere would book a cost or a moms change
  # the credit note already made, and a credit on a receivable would not be money paid out.
  if any(line["debit_amount"] > 0 and line["account_number"] != RECEIVABLE_ACCOUNT for line in custom_lines):
    return RefundRefusal("CREDIT_NOTE_REFUND_LINES_INVALID", {"reason": "debit_not_receivable"})
  if any(line["credit_amount"] > 0 and line["account_number"] in (RECEIVABLE_ACCOUNT, _ROT_RUT_RECEIVABLE_ACCOUNT) for line in custom_lines):
    return RefundRefusal("CREDIT_NOTE_REFUND_LINES_INVALID", {"reason": "credit_on_receivable"})
  if balance.total_debit > owed + ORE_TOLERANCE:
    return RefundRefusal("CREDIT_NOTE_REFUND_EXCEEDS_OWED", {"owed": owed, "amount": balance.total_debit})
  return RefundLines(
    amount=balance.total_debit,
    description=description,
    lines=[
      {
        "account_number": line["account_number"],
        "debit_amount": line["debit_amount"],
        "credit_amount": line["credit_amount"],
        "line_description": line.get("line_description") or description,
        **({"dimensions": line["dimensions"]} if line.get("dimensions") is not None else {}),
      }
      for line in custom_lines
    ],
  )


async def refund_credit_note(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  *,
  credit_note: Mapping[str, Any],
  refund_date: str,
  settlement_account_number: str,
  custom_lines: Sequence[Mapping[str, Any]] | None = None,
  force: bool = False,
  dry_run: bool = False,
) -> RefundRecorded | RefundRefusal:
  """refundCreditNote. `credit_note` is the invoices row with its customer's name; `refund_date` the verifikat's date;
  `settlement_account_number` where the money left from (Cr), ignored when `custom_lines` carry their own. The person's
  own rows debit 1510 for at most what the refund takes off it and credit the bank; absent, the whole amount owed goes out.
  `force` skips the already-booked guard after the person confirmed it is another refund; `dry_run` runs every check and
  writes nothing."""
  future_date = future_payment_date_refusal(refund_date)
  if future_date:
    return RefundRefusal(future_date["code"], future_date["details"])

  try:
    original = None
    if credit_note.get("credited_invoice_id"):
      async with session.begin_nested():
        original = await select_one(
          session,
          "SELECT id, total, paid_amount FROM invoices WHERE id = CAST(:i AS uuid) AND company_id = CAST(:c AS uuid)",
          {"i": str(credit_note["credited_invoice_id"]), "c": str(company_id)},
        )
    credit_used = await _read_credit_used(session, company_id, credit_note)
  except SQLAlchemyError as error:
    return RefundRefusal("DB_ERROR", error=error)
  if credit_used is None:
    return RefundRefusal("CREDIT_NOTE_REFUND_UNSUPPORTED", {"reason": "foreign_currency"})

  plan = plan_credit_note_refund(credit_note, original, credit_used)
  if isinstance(plan, RefundRefusal):
    return plan

  try:
    booked_ore = await read_credit_note_booked_ore(session, company_id, credit_note)
  except SQLAlchemyError as error:
    return RefundRefusal("DB_ERROR", error=error)
  # The verifikat takes off 1510 what it carries for the credit; the credit note records the debt settled, so the
  # kundreskontra nets it to zero exactly when 1510 does.
  ledger_owed = refund_ledger_amount(plan.owed, plan.settles_credit, booked_ore)
  if ledger_owed <= ORE_TOLERANCE:
    return RefundRefusal("CREDIT_NOTE_REFUND_NOTHING_OWED", {"refunded": plan.refunded, "credit_used": credit_used})

  built = build_credit_note_refund_lines(credit_note, ledger_owed, settlement_account_number, custom_lines)
  if isinstance(built, RefundRefusal):
    return built
  amount = built.amount
  # Rows that pay back the whole credit at the kundreskontra's figure (999,75 where 1510 carries 1 000), or anything
  # between the two, would close the credit note with öre left on 1510: the whole refund is what 1510 carries.
  if ledger_owed > plan.owed + ORE_TOLERANCE and plan.owed - ORE_TOLERANCE <= amount < ledger_owed - ORE_TOLERANCE:
    return RefundRefusal("CREDIT_NOTE_REFUND_ORE_LEFT", {"owed": ledger_owed, "amount": amount})
  # What the credit note records settled: its whole open credit for a refund of what 1510 carries, else the refund's own
  # kronor (always less than owed).
  settled = plan.owed if amount >= ledger_owed - ORE_TOLERANCE else amount

  if not force:
    candidates = await _find_booked_refund_candidates(session, company_id, amount, _guard_window_start(credit_note.get("invoice_date"), refund_date))
    if candidates:
      return RefundRefusal("CREDIT_NOTE_REFUND_LIKELY_BOOKED", {"candidates": candidates, "amount": amount})

  prior_paid = round_ore(credit_note.get("paid_amount") or 0)
  paid_amount = round_ore(prior_paid - settled)
  owed_after = round_ore(plan.owed - settled)
  refunded_at = paid_at_from_date(refund_date) if owed_after <= ORE_TOLERANCE else None

  # Refused before anything is written, the dry run included: the engine's trigger would refuse the insert, but only
  # after a number was drawn.
  lock = await public_v1.check_period_lock(session, company_id, refund_date)
  if lock["locked"]:
    return RefundRefusal("PERIOD_LOCKED", {"payment_date": refund_date, "reason": lock.get("reason")})
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, refund_date)
  if not fiscal_period_id:
    return RefundRefusal("INVOICE_PAID_NO_FISCAL_PERIOD", {"payment_date": refund_date})

  if dry_run:
    return RefundRecorded(True, amount, owed_after, built.lines, None, paid_amount, refunded_at)

  input_ = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": refund_date,
    "description": built.description,
    # A payment voucher on the credit note: its storno restores the credit note's paid_amount, as for any payment.
    "source_type": "invoice_paid",
    "source_id": str(credit_note["id"]),
    "lines": built.lines,
  }
  generated = custom_lines is None
  try:
    entry = await posting_port.post_journal_entry(
      session,
      company_id,
      user_id,
      event=lambda: invoice_payment_business_event(
        credit_note,
        input_,
        InvoicePaymentLineFacts(payment_account=settlement_account_number if generated else None, generated=generated, bank_line=False),
        {"link_basis": link_basis_columns_for(_REFUND_LINK_BASIS), "settled_amount": settled},
      ),
      input_=input_,
    )
  except PortStub:
    raise
  except Exception as err:
    if is_bookkeeping_error(err):
      return RefundRefusal("BOOKKEEPING_ERROR", error=err)
    return RefundRefusal("INVOICE_PAID_BOOK_FAILED", {"reason": str(err)})
  journal_entry_id = str(entry["id"]) if entry and entry.get("id") else None
  if not journal_entry_id:
    return RefundRefusal("INVOICE_PAID_BOOK_FAILED", {"reason": "no_journal_entry_created"})

  recorded = await record_invoice_payment_row(
    session,
    {
      "userId": str(user_id),
      "companyId": str(company_id),
      "invoice": {
        "id": credit_note["id"],
        "currency": credit_note.get("currency"),
        "exchange_rate": credit_note.get("exchange_rate"),
        "paid_amount": prior_paid,
      },
      "paymentDate": refund_date,
      "newPaidAmount": paid_amount,
      "journalEntryId": journal_entry_id,
      "source": "manual",
      "linkBasis": _REFUND_LINK_BASIS,
    },
  )
  if not recorded["ok"]:
    await cancel_orphaned_payment_entry(
      session, company_id, user_id, journal_entry_id, "Automatiskt makulerad: återbetalningsraden kunde inte sparas efter bokförd återbetalning"
    )
    return RefundRefusal("INVOICE_PAID_BOOK_FAILED", {"reason": "payment_row_insert_failed", "error": recorded["error"]})

  # Compare-and-set on the paid_amount this refund was planned from: a concurrent refund moved it, and this one would
  # refund the credit twice.
  updated = None
  update_error: SQLAlchemyError | None = None
  try:
    async with session.begin_nested():
      updated = (
        await session.execute(
          text("""
            UPDATE invoices SET paid_amount = :paid, paid_at = CAST(CAST(:at AS text) AS timestamptz)
             WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status::text = ANY(:statuses)
               AND COALESCE(paid_amount, 0) > :above AND COALESCE(paid_amount, 0) < :below
            RETURNING id
          """),
          {
            "paid": paid_amount,
            "at": refunded_at,
            "id": str(credit_note["id"]),
            "c": str(company_id),
            "statuses": list(REFUNDABLE_CREDIT_NOTE_STATUSES),
            "above": prior_paid - ORE_TOLERANCE,
            "below": prior_paid + ORE_TOLERANCE,
          },
        )
      ).first()
  except SQLAlchemyError as error:
    update_error = error
  if updated is None:
    await cancel_orphaned_payment_entry(
      session,
      company_id,
      user_id,
      journal_entry_id,
      "Automatiskt makulerad: kreditfakturan kunde inte uppdateras efter bokförd återbetalning"
      if update_error
      else "Automatiskt makulerad: dubbel återbetalning förhindrad av samtidighetsskydd",
    )
    await remove_invoice_payment_row(session, company_id, recorded["id"])
    return RefundRefusal("DB_ERROR", error=update_error) if update_error else RefundRefusal("CREDIT_NOTE_REFUND_RACE")

  return RefundRecorded(False, amount, owed_after, built.lines, journal_entry_id, paid_amount, refunded_at)


def describe_refund_failure(failure: RefundRefusal) -> dict[str, Any]:
  """describeRefundFailure: a coded refusal as the agent doors (MCP staging and approval) relay it: the registered
  English message plus what the details add, with its HTTP status ({code, message, status})."""
  entry = get_error_entry(failure.code)
  parts = [f"{failure.code}.", entry.message_en if entry else None]
  details = failure.details or {}
  if isinstance(details.get("reason"), str):
    parts.append(f"Reason: {details['reason']}.")
  if details.get("owed") is not None:
    owed = to_double(details["owed"])
    parts.append(f"Owed: {int(owed) if owed.is_integer() else owed} kr.")
  if isinstance(details.get("candidates"), list):
    vouchers = ", ".join(c["voucher"] or c["journal_entry_id"] for c in details["candidates"])
    parts.append(f"Vouchers: {vouchers}.")
  return {"code": failure.code, "message": " ".join(p for p in parts if p), "status": entry.http_status if entry else 409}
