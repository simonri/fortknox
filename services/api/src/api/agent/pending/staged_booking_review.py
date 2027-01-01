"""Hard blocks on staged operations (accounted#130 step 2, #145; port of src/lib/pending-operations/staged-booking-review.ts): what the
approval doors and the grant door ask before an operation is claimed.

A staged booking of a bank row is judged by api.bookkeeping.booking_review_operation_gate; a staged supplier invoice from the Inkorg
(create_supplier_invoice_from_inbox) here, where both the booking-review rules and the supplier-invoice rules may be read.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.booking_review import BookingReviewBankRow, facts_from_lines, grant_counterparty_key, match_booking_review_rules
from api.bookkeeping.booking_review_operation_gate import OperationBookingReview, operation_booking_review
from api.bookkeeping.booking_review_rules import load_active_booking_review_rules
from api.bookkeeping.chart_vat_treatments import fetch_chart_vat_treatments
from api.bookkeeping.supplier_invoice_registration_lines import supplier_invoice_registration_lines
from api.bookkeeping.vat_registration import seller_vat_is_cost
from api.common.js_error import is_number
from api.currency.currency_utils import sek_of_foreign
from api.invoices.register_booked_invoice_mode import is_register_booked_invoice_params
from api.operations.inbox_convert import fold_seller_vat
from api.reconciliation import db
from api.supplier_invoices.create import resolve_supplier_invoice_reverse_charge

log = structlog.get_logger("pending-operations/staged-booking-review")


async def staged_booking_review(session: AsyncSession, company_id: UUID | str, op: Mapping[str, Any]) -> OperationBookingReview | None:
  """stagedBookingReview: the rules a staged operation's booking matches and the amount a booking_review limit is judged on; None when
  nothing it books is matched."""
  if op["operation_type"] == "create_supplier_invoice_from_inbox":
    return await _supplier_invoice_review(session, company_id, op)
  return await operation_booking_review(session, company_id, op)


def _booking_row(item: Mapping[str, Any], reverse_charge: bool) -> dict[str, Any]:
  """A staged item as the executor stores it, under its reverse-charge rule."""
  line_total = db.num(item.get("line_total"))
  return {
    "account_number": item.get("account_number"),
    "line_total": line_total,
    "unit_price": db.num(item.get("unit_price")) or line_total,
    "vat_rate": Decimal(0) if reverse_charge else db.num(item.get("vat_rate")),
    "vat_amount": Decimal(0) if reverse_charge else db.num(item.get("vat_amount")),
    "reverse_charge_rate": item.get("reverse_charge_rate") if reverse_charge else None,
    "accrual_period_start": item.get("accrual_period_start"),
    "accrual_period_end": item.get("accrual_period_end"),
    "accrual_balance_account": item.get("accrual_balance_account"),
    "dimensions": item.get("dimensions"),
    "apply_slp": item.get("apply_slp") is True,
  }


async def _supplier_invoice_review(session: AsyncSession, company_id: UUID | str, op: Mapping[str, Any]) -> OperationBookingReview | None:
  """A staged supplier invoice, judged on the verifikat its registration books (the builder the executor posts through, over the items as it
  stores them) and on its supplier with the invoice total in SEK. None when it books nothing now (an already booked invoice, or a preview
  that says will_post_journal_entry false) or no rule matches. Lines that cannot be built (no exchange rate) count as a match while the
  company has rules: the operation waits for a person. commit_journal_entry judges the posted lines again."""
  params, preview = op.get("params") or {}, op.get("preview_data")
  if is_register_booked_invoice_params(params):
    return None
  if isinstance(preview, Mapping) and preview.get("will_post_journal_entry") is False:
    return None
  if not isinstance(params.get("supplier_id"), str):
    return None
  rules = await load_active_booking_review_rules(session, company_id)
  if not rules:
    return None
  supplier = await db.guarded(
    session,
    lambda: db.one(
      session,
      "SELECT name, supplier_type FROM suppliers WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)",
      {"id": params["supplier_id"], "c": str(company_id)},
    ),
    None,
  )
  settings = await db.guarded(
    session,
    lambda: db.one(session, "SELECT vat_registered FROM company_settings WHERE company_id = CAST(CAST(:c AS text) AS uuid)", {"c": str(company_id)}),
    None,
  )
  supplier_type = supplier["supplier_type"] if supplier else None
  staged = params.get("vat_treatment")
  stated = {"reverse_charge": staged == "reverse_charge", "vat_treatment": staged} if isinstance(staged, str) and staged else {}
  reverse_charge, vat_treatment = resolve_supplier_invoice_reverse_charge(supplier_type, stated)
  total = db.num(params.get("total"))
  rate = params.get("exchange_rate")
  exchange_rate = Decimal(str(rate)) if is_number(rate) else None
  amount_sek = abs(total) if exchange_rate is None else Decimal(str(sek_of_foreign(abs(total), exchange_rate)))
  header = {
    "currency": params["currency"] if isinstance(params.get("currency"), str) else "SEK",
    "exchange_rate": exchange_rate,
    "reverse_charge": reverse_charge,
    "reverse_charge_kind": params.get("reverse_charge_kind"),
    "vat_treatment": vat_treatment,
    "default_dimensions": params.get("default_dimensions"),
    "total": total,
  }
  items = params.get("items")
  rows = [_booking_row(item, reverse_charge) for item in (items if isinstance(items, list) else [])]
  if seller_vat_is_cost(settings["vat_registered"] if settings else None, reverse_charge):
    rows = fold_seller_vat(rows)[0]
  try:
    chart = await fetch_chart_vat_treatments(session, company_id) if reverse_charge else None
    lines = supplier_invoice_registration_lines(header, rows, supplier_type, "", chart)
  except Exception as error:
    # No rate or no momskoder: what it would book is not known, so it waits for a person.
    log.warning("a staged supplier invoice could not be judged before approval; it waits for a person", companyId=str(company_id), error=str(error))
    return OperationBookingReview([], amount_sek)
  counterparty = grant_counterparty_key(supplier["name"] if supplier else None, None, None)
  matched = match_booking_review_rules(rules, facts_from_lines(lines, [BookingReviewBankRow(counterparty, amount_sek)]))
  return OperationBookingReview(matched, amount_sek) if matched else None
