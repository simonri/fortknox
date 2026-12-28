"""src/lib/invoices/rot-rut-payout-recognition.ts (ported early by invoicing.delta.03 and invoicing.delta.05): bokslutsmetodens
second step at Skatteverket's payout. Which invoices of a begäran still have their deduction share unbooked and the
försäljning and utgående moms the payout books for them (get_payout_recognition), and what the ledger holds of the share
when such an invoice is credited (get_deduction_share_booked_by_payout).

Under kontantmetoden the customer's payment books only the customer's share: the deduction is a fordran kontantmetoden
does not book, so it is received, and its moms reported, when Skatteverket pays (ML 2023:200 7 kap. 16 §; Skatteverket,
"Så fungerar rotavdraget").

An invoice's share is unbooked (deferred) only on positive evidence: the company is on kontantmetoden, the invoice has no
verifikat link of its own (a year-end carry or a registration would have put the share on 1513), it has a live kontantmetod
payment verifikat, and none of its payment verifikat carries a 1513 line. A payment verifikat dated before the payout's
räkenskapsår also keeps the 1513 path: the share was an unpaid fordran at that year's end, which the year-end carry books
on 1513. A credited invoice keeps it too: its kreditfaktura reversed what the ledger held, so what Skatteverket pays on it
afterwards is owed back, not a sale."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.invoice_lines import build_deduction_recognition_lines, split_deduction_share
from api.bookkeeping.rows import pg_row
from api.companies.entity_type import resolve_company_entity_type
from api.invoices.apply_invoice_payment import ROT_RUT_RECEIVABLE_ACCOUNT
from api.invoices.rows import ITEMS_JSON
from api.money import equal_ore, round_ore

_CASH_PAYMENT_SOURCE = "invoice_cash_payment"


@dataclass(frozen=True, slots=True)
class DeductionShareBooked:
  """DeductionShareBookedResult: `booked_sek` (see get_deduction_share_booked_by_payout), or a refusal's `code` and
  `details`."""

  booked_sek: Decimal | None = None
  code: str | None = None
  details: dict[str, Any] | None = None


async def _invoices_with_unbooked_share(
  session: AsyncSession, company_id: UUID | str, invoices: Sequence[Mapping[str, Any]], not_before: str | None
) -> set[str]:
  """invoicesWithUnbookedShare: the invoices whose own payment verifikat left Skatteverket's share unbooked (the positive
  evidence in the module docstring), with `not_before` none dated before it."""
  unlinked = [str(invoice["id"]) for invoice in invoices if not invoice.get("journal_entry_id")]
  if not unlinked:
    return set()
  rows = (
    await session.execute(
      text("""
        SELECT p.invoice_id, bool_or(e.source_type = :cash) AS cash,
               bool_or(e.entry_date < CAST(CAST(:nb AS text) AS date)) AS earlier,
               bool_or(EXISTS (SELECT 1 FROM journal_entry_lines l WHERE l.journal_entry_id = e.id AND l.account_number = :r)) AS on_receivable
          FROM invoice_payments p JOIN journal_entries e ON e.id = p.journal_entry_id
         WHERE p.invoice_id = ANY(CAST(:ids AS uuid[])) AND e.company_id = CAST(:c AS uuid) AND e.status = 'posted' AND e.reversed_by_id IS NULL
         GROUP BY p.invoice_id
      """),
      {"cash": _CASH_PAYMENT_SOURCE, "nb": not_before, "r": ROT_RUT_RECEIVABLE_ACCOUNT, "ids": unlinked, "c": str(company_id)},
    )
  ).all()
  return {str(row.invoice_id) for row in rows if row.cash and not row.on_receivable and not row.earlier}


async def _period_start_of(session: AsyncSession, company_id: UUID | str, date: str) -> str | None:
  """periodStartOf: the first day of the räkenskapsår holding `date`, None when none does."""
  start = (
    await session.execute(
      text("""
        SELECT period_start FROM fiscal_periods
         WHERE company_id = CAST(:c AS uuid) AND CAST(CAST(:d AS text) AS date) BETWEEN period_start AND period_end
         ORDER BY period_start DESC LIMIT 1
      """),
      {"c": str(company_id), "d": date},
    )
  ).scalar_one_or_none()
  return str(start) if start is not None else None


def _paid_per_invoice(items: Sequence[Mapping[str, Any]], requested_total: Decimal, paid_amount: Decimal) -> dict[str, Decimal] | None:
  """paidPerInvoice: what Skatteverket paid on each invoice of the begäran: the requested amounts when it paid the request
  in full, the one invoice's when there is one, the beslut's per-invoice amounts when they add up to the payout. None when
  the split is Skatteverket's and unknown: never guessed."""
  if len(items) == 1:
    return {str(items[0]["invoice_id"]): paid_amount}
  column = "requested_amount" if paid_amount >= requested_total else "decided_amount"
  paid: dict[str, Decimal] = {}
  for item in items:
    if item[column] is None:
      return None
    key = str(item["invoice_id"])
    paid[key] = round_ore(paid.get(key, Decimal(0)) + item[column])
  return paid if equal_ore(sum(paid.values(), Decimal(0)), paid_amount) else None


@dataclass(frozen=True, slots=True)
class PayoutRecognition:
  """The part of one begäran's payout booked as revenue and moms, not against 1513: `amount` (moms included), its credit
  `lines`, and the `invoices` recognised ({invoiceId, paid})."""

  amount: Decimal
  lines: list[dict[str, Any]]
  invoices: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class PayoutRecognitionResult:
  """PayoutRecognitionResult: ok with the `recognition` (None: the payout clears 1513), or a refusal's `code` and `details`."""

  recognition: PayoutRecognition | None = None
  code: str | None = None
  details: dict[str, Any] | None = None


async def get_payout_recognition(
  session: AsyncSession, company_id: UUID | str, request: Mapping[str, Any], paid_amount: Any, payment_date: str
) -> PayoutRecognitionResult:
  """getPayoutRecognition: the försäljning and moms the payout of `request` (id, requested_total) books on `payment_date`
  for the invoices whose customer payment left Skatteverket's share unbooked. A failed read raises."""
  settings = (
    (await session.execute(text("SELECT accounting_method, entity_type FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)}))
    .mappings()
    .first()
  )
  if settings is None or settings["accounting_method"] != "cash":
    return PayoutRecognitionResult()
  entity_type = await resolve_company_entity_type(session, company_id, settings["entity_type"])

  request_id = str(request["id"])
  items = (
    (
      await session.execute(
        text(
          "SELECT invoice_id, requested_amount, decided_amount FROM rot_rut_payout_request_items WHERE request_id = CAST(:r AS uuid) ORDER BY created_at, id"
        ),
        {"r": request_id},
      )
    )
    .mappings()
    .all()
  )
  if not items:
    return PayoutRecognitionResult()
  # No räkenskapsår for the date: the voucher cannot post either.
  period_start = await _period_start_of(session, company_id, payment_date)
  if not period_start:
    return PayoutRecognitionResult()

  invoices = [
    pg_row(row)
    for row in (
      await session.execute(
        text(f"SELECT i.*, {ITEMS_JSON} AS items FROM invoices i WHERE i.company_id = CAST(:c AS uuid) AND i.id = ANY(CAST(:ids AS uuid[])) ORDER BY i.id"),
        {"c": str(company_id), "ids": list(dict.fromkeys(str(item["invoice_id"]) for item in items))},
      )
    )
    .mappings()
    .all()
  ]
  unbooked = await _invoices_with_unbooked_share(session, company_id, invoices, period_start)
  deferred: list[dict[str, Any]] = []
  for invoice in invoices:
    if str(invoice["id"]) not in unbooked or invoice["status"] == "credited":
      continue
    invoice["items"] = sorted(invoice["items"] or [], key=lambda item: item.get("sort_order") or 0)
    if split_deduction_share(invoice["items"], invoice["currency"]) is not None:
      deferred.append(invoice)
  if not deferred:
    return PayoutRecognitionResult()

  paid = _paid_per_invoice(items, round_ore(request["requested_total"]), round_ore(paid_amount))
  if paid is None:
    return PayoutRecognitionResult(code="ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN", details={"request_id": request_id, "reason": "per_invoice_amounts_unknown"})

  lines: list[dict[str, Any]] = []
  recognised: list[dict[str, Any]] = []
  for invoice in deferred:
    invoice_id = str(invoice["id"])
    amount = round_ore(paid.get(invoice_id, Decimal(0)))
    if amount <= 0:
      continue
    built = build_deduction_recognition_lines(invoice, entity_type, amount)
    # More paid than the invoice's deduction: the begäran and the invoice disagree, and no rule says which share is which.
    if built is None or not equal_ore(built["totalSek"], amount):
      return PayoutRecognitionResult(
        code="ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN",
        details={"request_id": request_id, "invoice_id": invoice_id, "reason": "paid_exceeds_deduction"},
      )
    lines.extend(built["lines"])
    recognised.append({"invoiceId": invoice_id, "paid": amount})
  if not recognised:
    return PayoutRecognitionResult()
  return PayoutRecognitionResult(recognition=PayoutRecognition(amount=sum((r["paid"] for r in recognised), Decimal(0)), lines=lines, invoices=recognised))


async def get_deduction_share_booked_by_payout(
  session: AsyncSession, company_id: UUID | str, invoice: Mapping[str, Any], credit_date: str
) -> DeductionShareBooked:
  """getDeductionShareBookedByPayout: what the ledger holds of Skatteverket's share when the invoice is credited on
  `credit_date`. The caller knows that the company is on kontantmetoden.

  - None: the share is not on the two steps, so the ledger holds it whole (revenue, moms and 1513): one step at payment, a
    registration or year-end carry linked to the invoice, or a payment dated before the räkenskapsår of its payout, or, with
    no payout, before the credit's räkenskapsår. The credit reverses it all, as on any ROT/RUT invoice.
  - 0: on the two steps and no payout booked: the credit reverses the customer's share alone. A payout that arrives later is
    owed back.
  - more: what the payout booked on this invoice, by the payout's own rule. The credit reverses that part of the share and
    credits 1513 with it: what the company owes Skatteverket back.

  A partly approved begäran over several invoices whose beslut names no per-invoice amounts answers
  ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN: never guessed. A failed read raises."""
  if invoice.get("journal_entry_id"):
    return DeductionShareBooked()
  invoice_id = str(invoice["id"])
  # One active begäran per invoice (enforce_single_active_rot_rut_request), and settled means it points at its payout
  # verifikat.
  settled = (
    (
      await session.execute(
        text("""
          SELECT r.id, r.requested_total, r.decided_total, e.entry_date FROM rot_rut_payout_request_items i
            JOIN rot_rut_payout_requests r ON r.id = i.request_id
            LEFT JOIN journal_entries e ON e.id = r.settlement_journal_entry_id AND e.company_id = CAST(:c AS uuid)
           WHERE i.invoice_id = CAST(:i AS uuid) AND r.settlement_journal_entry_id IS NOT NULL AND r.status NOT IN ('cancelled', 'rejected')
           LIMIT 1
        """),
        {"i": invoice_id, "c": str(company_id)},
      )
    )
    .mappings()
    .first()
  )
  # The räkenskapsår the share is judged in: its payout's, else the credit's.
  decision_date = str(settled["entry_date"]) if settled and settled["entry_date"] is not None else credit_date
  period_start = await _period_start_of(session, company_id, decision_date)
  if invoice_id not in await _invoices_with_unbooked_share(session, company_id, [invoice], period_start):
    return DeductionShareBooked()
  if settled is None:
    return DeductionShareBooked(booked_sek=Decimal(0))

  items = (
    (
      await session.execute(
        text("SELECT invoice_id, requested_amount, decided_amount FROM rot_rut_payout_request_items WHERE request_id = :r"), {"r": settled["id"]}
      )
    )
    .mappings()
    .all()
  )
  # What the settle and the link record as paid (decided_total, else the request).
  requested_total = round_ore(settled["requested_total"])
  paid_amount = round_ore(settled["decided_total"]) if settled["decided_total"] is not None else requested_total
  paid = _paid_per_invoice(items, requested_total, paid_amount) if items else None
  if paid is None:
    return DeductionShareBooked(
      code="ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN",
      details={"request_id": str(settled["id"]), "invoice_id": invoice_id, "reason": "per_invoice_amounts_unknown"},
    )
  return DeductionShareBooked(booked_sek=round_ore(max(Decimal(0), paid.get(invoice_id, Decimal(0)))))
