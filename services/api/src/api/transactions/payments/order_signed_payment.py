"""The bank payment that will pay a supplier invoice unless someone cancels it: an order signed, or being signed, with BankID
(SIGNED_PAYMENT_ORDER_STATUSES; port of src/lib/payments/orders/signed-payment.ts).

While one exists, every door that settles or closes the invoice some other way pays the supplier twice, because the bank still executes the
signed order: mark paid, the link to an existing verifikat, the credit, and marking the invoice as typed into the internet bank by hand.
All refuse with SI_BANK_PAYMENT_UNDER_WAY, and the way out is to cancel the bank payment under Betalningar first (crm#1243). Once the money
has left, the bank refuses that cancel: the way out is then the match to the bank row, or the status sync moving the order to executed.

Deliberately not refused:
  - the bank row itself: a match to a bank row, one invoice or a samlingsbetalning, IS that payment arriving, so it must get through. It
    may as well be another debit of the same amount, and then the bank still pays the supplier on the order's date: the person or agent is
    warned before confirming instead (check_bank_held_payments);
  - a draft or approved order: never sent (the database cancels it when the invoice is paid);
  - an unsigned one: never executes (the status sync cancels it at the bank);
  - an executed one: settled by the payment that records it, so marking it paid by hand is one of the ways its debit gets booked.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.format import format_currency
from api.common.zod import js_trim
from api.invoices.service import OperationOutcome
from api.transactions.payments.order_bank_held_codes import BANK_PAYMENT_CHECK_FAILED_WARNING, SIGNED_BANK_PAYMENT_WARNING, UNSIGNED_BANK_PAYMENT_WARNING
from api.transactions.payments.order_status import BANK_HELD_PAYMENT_ORDER_STATUSES, SIGNED_PAYMENT_ORDER_STATUSES, PaymentOrderStatus

type BankHeldPaymentVia = Literal["bank_row", "other"]
"""How the invoice is about to be settled: with a bank row, which may be the held payment itself arriving, or another way (a payment
registered by hand, an existing verifikat, a credit), which a signed payment refuses (SI_BANK_PAYMENT_UNDER_WAY)."""


class SignedBankPayment(TypedDict):
  id: str
  status: str
  requested_execution_date: str | None


class BankHeldPayment(TypedDict):
  """A payment the bank holds for a supplier invoice, as a person or an agent is told of it."""

  supplier_invoice_id: str
  supplier_invoice_number: str | None
  """The supplier's number for the invoice: names it where several are settled at once."""
  payment_order_id: str
  status: PaymentOrderStatus
  signed: bool
  """Signed, or being signed: the bank pays it on requested_execution_date unless it is cancelled there. False for an unsigned one:
  nothing leaves without a signature, and once its invoice no longer needs paying the status sync asks the bank to cancel it."""
  requested_execution_date: str
  amount: Decimal
  currency: str
  payee_name: str


async def find_signed_bank_payment(session: AsyncSession, company_id: UUID | str, supplier_invoice_id: UUID | str) -> SignedBankPayment | None:
  """findSignedBankPayment: the invoice's newest order that is signed or being signed, or None. Raises on a failed read: a guard never
  passes on one."""
  row = (
    (
      await session.execute(
        text("""
          SELECT id::text AS id, status, requested_execution_date::text AS requested_execution_date FROM payment_orders
           WHERE company_id = :c AND supplier_invoice_id = :invoice AND status = ANY(CAST(:statuses AS text[]))
           ORDER BY created_at DESC LIMIT 1
        """),
        {"c": company_id, "invoice": supplier_invoice_id, "statuses": list(SIGNED_PAYMENT_ORDER_STATUSES)},
      )
    )
    .mappings()
    .one_or_none()
  )
  return SignedBankPayment(**row) if row else None  # type: ignore[typeddict-item]


def signed_bank_payment_details(payment: SignedBankPayment) -> dict[str, Any]:
  """signedBankPaymentDetails: the refusal's details: which payment, where it stands and when the bank pays it."""
  return {
    "payment_order_id": payment["id"],
    "payment_order_status": payment["status"],
    "requested_execution_date": payment["requested_execution_date"],
  }


async def find_bank_held_payments(session: AsyncSession, company_id: UUID | str, supplier_invoice_ids: Sequence[UUID | str]) -> dict[str, BankHeldPayment]:
  """findBankHeldPayments: the payment the bank holds for each of the given supplier invoices, by invoice id; an invoice without one is
  absent. An invoice has one open order at most (uq_payment_orders_open_per_supplier_invoice); were there two, the signed one answers, as
  the one that still executes. Raises on a failed read: a read that did not run never answers "none"."""
  ids = list(dict.fromkeys(str(id_) for id_ in supplier_invoice_ids))
  if not ids:
    return {}
  rows = await session.execute(
    text("""
      SELECT o.id::text AS id, o.supplier_invoice_id::text AS supplier_invoice_id, o.status, o.amount, o.currency, o.payee_name,
             o.requested_execution_date::text AS day, si.supplier_invoice_number
        FROM payment_orders o LEFT JOIN supplier_invoices si ON si.id = o.supplier_invoice_id
       WHERE o.company_id = :c AND o.supplier_invoice_id = ANY(CAST(CAST(:ids AS text[]) AS uuid[])) AND o.status = ANY(CAST(:statuses AS text[]))
       ORDER BY o.created_at DESC
    """),
    {"c": company_id, "ids": ids, "statuses": list(BANK_HELD_PAYMENT_ORDER_STATUSES)},
  )
  return bank_held_by_invoice(rows.mappings().all())


def bank_held_by_invoice(rows: Sequence[Mapping[str, Any]]) -> dict[str, BankHeldPayment]:
  """The orders the bank holds (newest first) by their invoice: the signed one where an invoice has two."""
  held: dict[str, BankHeldPayment] = {}
  for row in rows:
    signed = row["status"] in SIGNED_PAYMENT_ORDER_STATUSES
    kept = held.get(row["supplier_invoice_id"])
    if kept and (kept["signed"] or not signed):
      continue
    held[row["supplier_invoice_id"]] = {
      "supplier_invoice_id": row["supplier_invoice_id"],
      "supplier_invoice_number": row["supplier_invoice_number"],
      "payment_order_id": row["id"],
      "status": row["status"],
      "signed": signed,
      "requested_execution_date": row["day"],
      "amount": row["amount"],
      "currency": row["currency"],
      "payee_name": row["payee_name"],
    }
  return held


def bank_held_payment_warning(payment: BankHeldPayment, via: BankHeldPaymentVia) -> dict[str, str]:
  """bankHeldPaymentWarning: what a person or an agent is told about a payment the bank holds, before the invoice is paid or closed
  another way: a warning, never a refusal, naming the order and its invoice so a client can act on it (POST /payment-orders/{id}/cancel).
  "Signed or being signed", as the refusal SI_BANK_PAYMENT_UNDER_WAY says it: awaiting_signature and awaiting_second_signer are not
  fully signed yet."""
  ids = {"payment_order_id": payment["payment_order_id"], "supplier_invoice_id": payment["supplier_invoice_id"]}
  amount = format_currency(payment["amount"], payment["currency"])
  number = js_trim(payment["supplier_invoice_number"] or "")
  invoice_sv = f"Leverantörsfaktura {number}" if number else "Fakturan"
  invoice_en = f"Supplier invoice {number}" if number else "The invoice"
  if not payment["signed"]:
    return {
      "code": UNSIGNED_BANK_PAYMENT_WARNING,
      "message_sv": f"{invoice_sv} har en osignerad betalning på {amount} hos banken. "
      + "Utan signering går inga pengar, och banken ombeds sedan att avbryta den.",
      "message_en": f"{invoice_en} has an unsigned payment of {amount} at the bank. "
      + "No money leaves without a signature, and the bank is then asked to cancel it.",
      **ids,
    }
  day = payment["requested_execution_date"]
  signed_sv = f"{invoice_sv} har en betalning på {amount} via banken som är signerad eller signeras just nu, med betalningsdag {day}."
  signed_en = f"{invoice_en} has a bank payment of {amount} that is signed or being signed, with payment date {day}."
  if via == "bank_row":
    way_out_sv = "Är den här bankraden inte den betalningen betalar banken ändå: avbryt betalningen under Betalningar eller i banken, eller välj en annan rad."
    way_out_en = "If this bank row is not that payment, the bank pays anyway: cancel the payment under Payments or in the bank, or pick another row."
  else:
    way_out_sv = "Banken genomför den ändå: avbryt den under Betalningar först, eller matcha dragningen mot fakturan när pengarna har gått."
    way_out_en = "The bank makes it anyway: cancel it under Payments first, or match its debit to the invoice once the money has left."
  return {"code": SIGNED_BANK_PAYMENT_WARNING, "message_sv": f"{signed_sv} {way_out_sv}", "message_en": f"{signed_en} {way_out_en}", **ids}


@dataclass(frozen=True, slots=True)
class BankHeldPaymentCheck:
  payments: list[BankHeldPayment]
  """The payments the bank holds, one per invoice that has one."""
  warnings: list[dict[str, str]]
  """One per payment (bank_held_payment_warning), or the one saying that the check could not run, which names no order and no invoice."""
  failed: bool = False
  """The read failed: payments is empty because nothing could be read, not because nothing is held."""
  error: Exception | None = None
  """Why it failed, for the caller's log."""


async def check_bank_held_payments(
  session: AsyncSession, company_id: UUID | str, supplier_invoice_ids: Sequence[UUID | str], via: BankHeldPaymentVia
) -> BankHeldPaymentCheck:
  """checkBankHeldPayments: the payments the bank holds for these supplier invoices, in the order the invoices were given, and what to say
  of them, for every door that pays or closes an invoice while one may stand. Never raises: a failed read is a warning of its own, so the
  action goes on and nobody takes a check that did not run for a clean one."""
  try:
    async with session.begin_nested():
      held = await find_bank_held_payments(session, company_id, supplier_invoice_ids)
  except Exception as e:
    failed = {
      "code": BANK_PAYMENT_CHECK_FAILED_WARNING,
      "message_sv": "Det gick inte att kontrollera om banken har en betalning av fakturan. Titta under Betalningar innan du fortsätter.",
      "message_en": "Could not check whether the bank holds a payment of the invoice. Look under Payments before you go on.",
    }
    return BankHeldPaymentCheck([], [failed], failed=True, error=e)
  payments = [held[id_] for id_ in dict.fromkeys(str(id_) for id_ in supplier_invoice_ids) if id_ in held]
  return BankHeldPaymentCheck(payments, [bank_held_payment_warning(payment, via) for payment in payments])


def with_bank_held_payment_warnings(outcome: OperationOutcome, check: BankHeldPaymentCheck) -> OperationOutcome:
  """withBankHeldPaymentWarnings: an operation's outcome with what the check found: the orders (bank_payments) and their warnings in a dry
  run's preview, the warnings beside a write's answer. A refusal stays as it is: nothing was written."""
  if not outcome.ok or not check.warnings:
    return outcome
  if outcome.dry_run:
    earlier = outcome.preview.get("warnings")
    warnings = [*(earlier if isinstance(earlier, list) else []), *check.warnings]
    return replace(outcome, preview={**outcome.preview, "bank_payments": check.payments, "warnings": warnings})
  return replace(outcome, warnings=[*(outcome.warnings or []), *check.warnings])
