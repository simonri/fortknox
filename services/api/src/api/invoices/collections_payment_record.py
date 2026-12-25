"""Port of src/lib/collections/payment-record.tsx (early, for invoicing.api.17): the payment record of a payment the collections
provider collected, the underlag of the C voucher.

The C voucher (Dr clearing / Cr 1510, or revenue and VAT under kontantmetoden) rests on no document the company received: the
debtor paid the provider, and the provider's payout specification only comes later and covers many payments. BFL 5 kap 6 and 7 §§
want the verifikation to show what happened, so the ledger writes it down from the provider's own payment list when it books. The
PDF is archived WORM through the document service BEFORE the voucher (collected_payments.py), so no C voucher exists without an
underlag to link; the settlement PDF is linked to the same voucher later as a copy.

Swedish only on purpose: underlag is räkenskapsinformation, like invoice PDFs and SIE files. The provider's name comes from the
connection at runtime, never from code.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import document_service
from api.common.format import format_amount
from api.common.invariants.org_number import format_org_number_display
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.pdf.number_text import pdf_text
from api.common.pdf.render import render_pdf
from api.common.zod import js_trim
from api.money import round_ore

_TEMPLATES = Path(__file__).parent / "templates"
_STOCKHOLM = ZoneInfo("Europe/Stockholm")
_NOT_IN_FILE_NAME = js_re(r"[^A-Za-z0-9_-]")


@dataclass(frozen=True, slots=True)
class PaymentRecordModel:
  provider_name: str
  company_name: str | None
  org_number: str | None
  invoice_number: str | None
  customer_name: str | None
  case_number: str | None
  provider_payment_ref: str
  paid_at: str
  currency: str
  total: Decimal | None
  capital_paid: Decimal
  to_creditor_other: Decimal
  to_agency: Decimal
  clearing_account: str
  # When the booking ran, Swedish time, "YYYY-MM-DD HH:MM".
  booked_at: str
  # The person who booked, or for whom the automatic booking ran.
  booked_by: str
  automatic: bool
  # A rebook: the earlier voucher of this payment and its storno ("C12, stornerad genom C13").
  replaces: str | None


def format_stockholm_time(at: datetime) -> str:
  """ "YYYY-MM-DD HH:MM" in Swedish time."""
  return at.astimezone(_STOCKHOLM).strftime("%Y-%m-%d %H:%M")


def build_payment_record_model(
  *,
  provider_name: str | None,
  company: Mapping[str, Any] | None,
  invoice_number: str | None,
  customer_name: str | None,
  case_number: str | None,
  payment: Mapping[str, Any],
  currency: str,
  clearing_account: str,
  booked_at: datetime,
  booked_by: str,
  automatic: bool,
  replaces: str | None = None,
) -> PaymentRecordModel:
  """Pure: everything the PDF shows. `company` is {company_name, org_number}, `payment` a collection_collected_payments row."""
  org_number = js_trim((company or {}).get("org_number") or "")
  return PaymentRecordModel(
    provider_name=js_trim(provider_name or "") or "inkassobolaget",
    company_name=(company or {}).get("company_name"),
    org_number=format_org_number_display(org_number) if org_number else None,
    invoice_number=invoice_number,
    customer_name=customer_name,
    case_number=case_number,
    provider_payment_ref=payment["provider_payment_ref"],
    paid_at=payment["paid_at"],
    currency=currency,
    total=None if payment["total"] is None else round_ore(payment["total"]),
    capital_paid=round_ore(payment["capital_paid"]),
    to_creditor_other=round_ore(payment["to_creditor_other"]),
    to_agency=round_ore(payment["to_agency"]),
    clearing_account=clearing_account,
    booked_at=format_stockholm_time(booked_at),
    booked_by=booked_by,
    automatic=automatic,
    replaces=js_trim(replaces or "") or None,
  )


def payment_record_filename(model: PaymentRecordModel) -> str:
  ref = js_slice(_NOT_IN_FILE_NAME.sub("", model.provider_payment_ref), 40) or "betalning"
  invoice = js_slice(_NOT_IN_FILE_NAME.sub("", model.invoice_number or ""), 40)
  return f"Inbetalning_inkasso{f'_{invoice}' if invoice else ''}_{model.paid_at}_{ref}.pdf"


def payment_record_rows(model: PaymentRecordModel) -> list[tuple[str, str]]:
  """The rows of the record, in order, as label and value."""

  def money(amount: Decimal) -> str:
    return f"{pdf_text(format_amount(amount))} {model.currency}"

  provider = model.provider_name
  rows = [("Faktura", model.invoice_number if model.invoice_number is not None else "Uppgift saknas")]
  if model.customer_name:
    rows.append(("Kund", model.customer_name))
  rows += [
    (f"Ärende hos {provider}", model.case_number if model.case_number is not None else "Uppgift saknas"),
    (f"Kunden betalade till {provider}", model.paid_at),
    (f"Betalningsreferens hos {provider}", model.provider_payment_ref),
  ]
  if model.total is not None:
    rows.append(("Kunden betalade totalt", money(model.total)))
  rows.append(("Varav kapital, minskar kundfordran", money(model.capital_paid)))
  if model.to_creditor_other != 0:
    rows.append(("Varav övrigt till företaget", money(model.to_creditor_other)))
  if model.to_agency != 0:
    rows.append((f"Varav avgifter och ränta som {provider} behåller", money(model.to_agency)))
  rows.append(("Bokförs mot konto", f"{model.clearing_account} (inkasserat, ännu inte utbetalt)"))
  # A rebook: the new voucher's underlag names the voucher it replaces (BFL 5 kap 5 §, the rättelse can be followed both ways).
  if model.replaces:
    rows.append(("Ersätter verifikation", model.replaces))
  rows.append(("Bokförd", model.booked_at))
  rows.append(("Bokförd av", f"Automatisk bokföring för {model.booked_by}" if model.automatic else model.booked_by))
  return rows


async def render_payment_record_pdf(model: PaymentRecordModel) -> bytes:
  return await render_pdf("payment_record.html", {"model": model, "rows": payment_record_rows(model)}, [_TEMPLATES])


async def archive_payment_record(session: AsyncSession, *, company_id: Any, user_id: Any, model: PaymentRecordModel) -> str:
  """Render the record and archive it WORM (not yet linked to a voucher). Answers the document id."""
  document = await document_service.upload_document(
    session,
    user_id,
    company_id,
    {"name": payment_record_filename(model), "buffer": await render_payment_record_pdf(model), "type": "application/pdf"},
    # Generated from structured data: nothing to extract.
    {"upload_source": "system", "extractionOwner": "none"},
  )
  return str(document["id"])
