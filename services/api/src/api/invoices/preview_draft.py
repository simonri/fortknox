"""src/lib/invoices/preview-draft.ts (ported early by invoicing.api.01): the invoice editor's draft as the customer
would receive it, built from the form as it is now (InvoicePreviewSchema) without writing anything. The one input of
the PDF preview (POST /invoices/preview-pdf) and the email preview (POST /invoices/preview-email).

Parity with the write path (build_invoice_write): the same VAT decision, the same line, deduction and SEK arithmetic,
the same payee choice. A credit preview is the kreditfaktura POST /invoices creates for that invoice. A live preview
renders a half-filled form instead of refusing it: each gap renders with a placeholder and is reported in `missing`
('customer', 'rows', 'payee').

The result is {"ok": True, "draft": {...}} or {"ok": False, "code", "details"?}; the draft keeps the TS's keys
(invoice, items, customer, company, payee, originalInvoiceNumber?, language, missing, exchangeRate).
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.zod import js_trim
from api.currency import riksbanken
from api.currency.currency_utils import is_kronor_currency, sek_of_foreign
from api.customers.protect_personal_number import reveal_stored_customer_personal_number
from api.invoices.build_credit_note import build_credit_note_fields, build_credit_note_item, credit_note_number, credit_note_original_reference
from api.invoices.line_amounts import compute_line_net, compute_line_vat
from api.invoices.payee import resolve_invoice_payee_choice
from api.invoices.payment_accounts import company_with_invoice_payment_account, has_required_invoice_payment_account, invoice_requires_payment_account
from api.invoices.payment_rows import build_invoice_payment_rows, prints_payable_row
from api.invoices.rot_rut_rules import compute_line_deductions
from api.invoices.rows import ITEMS_JSON, select_one
from api.invoices.vat_rules import derive_invoice_vat_header, resolve_invoice_vat_rules
from api.money import from_double, round_ore, to_double
from api.salary import service as salary
from api.vat import service as vat

log = structlog.get_logger("invoice.preview")

PREVIEW_PLACEHOLDER_ROW_TEXT = {"sv": "Inga rader ännu", "en": "No rows yet"}


def _now_iso() -> str:
  """`new Date().toISOString()`."""
  return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def preview_placeholder_customer(now_iso: str | None = None) -> dict[str, Any]:
  """The sample customer a draft without a customer prints."""
  now_iso = now_iso or _now_iso()
  return {
    "id": "preview-customer",
    "user_id": "preview-user",
    "company_id": "preview-company",
    "name": "Exempel AB",
    "customer_type": "swedish_business",
    "customer_number": None,
    "email": "kund@exempel.se",
    "phone": None,
    "address_line1": "Storgatan 1",
    "address_line2": None,
    "postal_code": "111 22",
    "city": "Stockholm",
    "country": "SE",
    "org_number": "556677-8899",
    "vat_number": None,
    "vat_number_validated": False,
    "vat_number_validated_at": None,
    "personal_number": None,
    "contact_person": None,
    "invoice_email_cc_addresses": None,
    "invoice_email_bcc_addresses": None,
    "language": "sv",
    "default_payment_terms": 30,
    "invoice_reference": None,
    "invoice_marking": None,
    "notes": None,
    "created_at": now_iso,
    "updated_at": now_iso,
  }


def is_preview_placeholder_customer(customer: Mapping[str, Any]) -> bool:
  return customer.get("id") == "preview-customer"


def _optional_trimmed(value: Any) -> str | None:
  return value.strip() if isinstance(value, str) and value.strip() else None


def _resolve_preview_personnummer_masked(typed: str | None, customer: Mapping[str, Any]) -> str | None:
  """The masked personnummer the deduction box prints, resolved like the write path: the typed value, else an
  individual customer's kundkort personnummer when it expands to a valid 12-digit number."""
  if typed:
    expanded = salary.expand_personnummer_to12(typed)
    return salary.mask_personnummer(expanded) if expanded else None
  if customer.get("customer_type") != "individual":
    return None
  try:
    revealed = reveal_stored_customer_personal_number(customer.get("personal_number"))
    expanded = salary.expand_personnummer_to12(revealed) if revealed else None
    if expanded and salary.validate_personnummer(expanded)["valid"]:
      return salary.mask_personnummer(expanded)
  except Exception as e:
    # Undecryptable customer value: same as absent. A PortStub is not undecryptable: it propagates.
    from api.common.port_stub import PortStub

    if isinstance(e, PortStub):
      raise
  return None


def _preview_payment_link(value: Any) -> str | None:
  """The link the write path would store: https only, else none."""
  trimmed = value.strip() if isinstance(value, str) else None
  if not trimmed:
    return None
  try:
    parts = urlsplit(trimmed)
  except ValueError:
    return None
  return trimmed if parts.scheme.lower() == "https" and parts.netloc else None


async def _load_preview_customer(session: AsyncSession, company_id: Any, customer_id: str | None) -> dict[str, Any]:
  if not customer_id:
    return {"ok": True, "customer": preview_placeholder_customer()}
  try:
    async with session.begin_nested():
      row = await select_one(
        session, "SELECT * FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": customer_id, "c": str(company_id)}
      )
  except DBAPIError:
    row = None
  if not row:
    return {"ok": False, "code": "INVOICE_CUSTOMER_NOT_FOUND"}
  return {"ok": True, "customer": row}


def _document_language(customer: Mapping[str, Any]) -> str:
  return "en" if customer.get("language") == "en" else "sv"


def _prints_payable_method(company: Mapping[str, Any], invoice: Mapping[str, Any], payee: Any, lang: str) -> bool:
  if not invoice_requires_payment_account(invoice):
    return True
  if not has_required_invoice_payment_account(company, invoice):
    return False
  return prints_payable_row(
    build_invoice_payment_rows(company=company_with_invoice_payment_account(company, invoice.get("currency"), payee), invoice=invoice, lang=lang)  # type: ignore[arg-type]
  )


async def _preview_article_numbers(
  session: AsyncSession, company_id: Any, company: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]
) -> dict[str, str | None]:
  """The numbers the write path would copy onto the draft's article lines: from the company's own articles, and only
  when the company prints them. A failed read previews without the numbers rather than refusing the preview."""
  if company.get("invoice_show_article_number") is not True:
    return {}
  ids = list(dict.fromkeys(str(row["article_id"]) for row in rows if row.get("line_type") != "text" and row.get("article_id")))
  if not ids:
    return {}
  try:
    async with session.begin_nested():
      found = await session.execute(
        text("SELECT CAST(id AS text) AS id, article_number FROM articles WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))"),
        {"c": str(company_id), "ids": ids},
      )
      numbers = {row.id: js_trim(row.article_number or "") or None for row in found}
  except DBAPIError as e:
    log.warning("preview article numbers could not be read; previewing without them", error=str(e))
    return {}
  # Postgres prints a uuid in lower case; the line keeps the spelling it was sent with.
  return {article_id: numbers.get(article_id.lower()) for article_id in ids}


async def build_invoice_preview_draft(
  session: AsyncSession, *, company_id: Any, user_id: Any, input_: Mapping[str, Any], today: str | None = None
) -> dict[str, Any]:
  """The draft of `input_` (InvoicePreviewSchema's parsed output). `today`: the date a credit note and an undated
  draft get, default today in Stockholm."""
  today = today or today_iso_stockholm()
  try:
    async with session.begin_nested():
      company = await select_one(session, "SELECT * FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  except DBAPIError:
    company = None
  if not company:
    return {"ok": False, "code": "INVOICE_SEND_COMPANY_SETTINGS_MISSING"}
  if input_.get("credited_invoice_id"):
    return await _build_credit_note_preview(session, company_id, user_id, input_, company, today, str(input_["credited_invoice_id"]))
  return await _build_draft_preview(session, company_id, user_id, input_, company, today)


async def _build_credit_note_preview(
  session: AsyncSession, company_id: Any, user_id: Any, input_: Mapping[str, Any], company: dict[str, Any], today: str, credited_invoice_id: str
) -> dict[str, Any]:
  try:
    async with session.begin_nested():
      original = await select_one(
        session,
        f"SELECT i.*, {ITEMS_JSON} AS items FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)",
        {"id": credited_invoice_id, "c": str(company_id)},
      )
  except DBAPIError:
    original = None
  if not original:
    return {"ok": False, "code": "INVOICE_CREDIT_ORIGINAL_NOT_FOUND"}

  # The same refusals as creating it: only a real faktura with a number can be credited.
  if original.get("document_type") and original["document_type"] != "invoice":
    return {"ok": False, "code": "INVOICE_CREDIT_NOT_INVOICE", "details": {"documentType": original["document_type"]}}
  original_reference = credit_note_original_reference(original)
  if not original_reference:
    return {"ok": False, "code": "INVOICE_CREDIT_NO_NUMBER"}

  customer_result = await _load_preview_customer(session, company_id, original.get("customer_id"))
  if not customer_result["ok"]:
    return customer_result
  customer = customer_result["customer"]

  now_iso = _now_iso()
  fields = build_credit_note_fields(original, original_reference=original_reference, reason=_optional_trimmed(input_.get("notes")), today=today)
  ordered = sorted(original.get("items") or [], key=lambda item: item.get("sort_order") or 0)
  items = [{**build_credit_note_item("preview", item), "id": f"preview-{index}", "created_at": now_iso} for index, item in enumerate(ordered)]

  invoice = {
    **fields,
    "id": "preview",
    "user_id": str(user_id),
    "invoice_number": credit_note_number(original_reference),
    "status": "draft",
    "document_type": "invoice",
    "converted_from_id": None,
    "paid_at": None,
    "paid_amount": None,
    "qr_mode": None,
    "ore_rounding": None,
    "payment_link_url": None,
    "valid_until": None,
    "created_at": now_iso,
    "updated_at": now_iso,
  }
  exchange_rate = (
    {"rate": original["exchange_rate"], "date": original.get("exchange_rate_date")}
    if original.get("currency") != "SEK" and original.get("exchange_rate")
    else None
  )
  return {
    "ok": True,
    "draft": {
      "invoice": invoice,
      "items": items,
      "customer": customer,
      "company": company,
      "payee": fields["payment_details"],
      "originalInvoiceNumber": original_reference,
      "language": _document_language(customer),
      "missing": ["customer"] if is_preview_placeholder_customer(customer) else [],
      "exchangeRate": exchange_rate,
    },
  }


def _sum(values: list[Any]) -> float:
  total = 0.0
  for value in values:
    total = total + to_double(value)
  return total


async def _build_draft_preview(
  session: AsyncSession, company_id: Any, user_id: Any, input_: Mapping[str, Any], company: dict[str, Any], today: str
) -> dict[str, Any]:
  doc_type = input_.get("document_type") or "invoice"
  currency = input_.get("currency") or "SEK"

  # The chosen bank account, validated as the create route does.
  payee_choice = await resolve_invoice_payee_choice(session, company_id, currency, input_.get("payment_cash_account_id"))
  if not payee_choice.ok:
    return {"ok": False, "code": payee_choice.code, "details": payee_choice.details}
  payee_fields = payee_choice.fields or {}
  payee = payee_fields.get("payment_details")

  customer_result = await _load_preview_customer(session, company_id, input_.get("customer_id"))
  if not customer_result["ok"]:
    return customer_result
  customer = customer_result["customer"]
  language = _document_language(customer)

  is_delivery_note = doc_type == "delivery_note"
  # A seller outside the VAT register charges no VAT: every line is momsfri, as the write path stores it.
  not_vat_registered = company.get("vat_registered") is False
  zero_vat = not_vat_registered and not is_delivery_note

  vat_override = {"vat_treatment": input_.get("vat_treatment"), "delivery_country": vat.normalize_country_code(input_.get("delivery_country"))}
  has_vat_override = vat_override["vat_treatment"] is not None or vat_override["delivery_country"] is not None
  if has_vat_override and not_vat_registered:
    return {"ok": False, "code": "INVOICE_VAT_TREATMENT_NOT_VAT_REGISTERED", "details": dict(vat_override)}
  resolved = resolve_invoice_vat_rules(customer, vat_override)
  if not resolved.ok:
    return {"ok": False, "code": resolved.code, "details": resolved.details}
  vat_rules = resolved.rules
  assert vat_rules is not None

  # Skattereduktion only exists on a real faktura.
  deductions_apply = doc_type == "invoice"
  claim_housing = _optional_trimmed(input_.get("deduction_housing_designation"))
  claim_apartment = _optional_trimmed(input_.get("deduction_apartment_number"))
  claim_brf = _optional_trimmed(input_.get("deduction_brf_org_number"))

  input_items = list(input_.get("items") or [])
  rows = input_items or [
    {"line_type": "text", "description": PREVIEW_PLACEHOLDER_ROW_TEXT[language], "quantity": 0, "unit": "", "unit_price": 0, "article_id": None}
  ]

  # The deduction each row stores, as the write path computes it: whole kronor per claim on a SEK invoice.
  line_deductions = (
    compute_line_deductions(
      [
        {"unit_price": 0, "quantity": 0, "deduction_type": None}
        if item.get("line_type") == "text"
        else {
          "unit_price": item.get("unit_price"),
          "quantity": item.get("quantity"),
          "discount_percent": item.get("discount_percent") if item.get("discount_percent") is not None else 0,
          "deduction_type": item.get("deduction_type"),
          "work_type": ((item.get("work_type") or "").strip() or None) if item.get("deduction_type") else None,
          # The base is the NET line total inkl. moms at the line's rate (HUSFL 6-9 §§).
          "vat_rate": 0 if zero_vat else (item["vat_rate"] if item.get("vat_rate") is not None else vat_rules.rate),
        }
        for item in rows
      ],
      currency,
    )
    if deductions_apply
    else []
  )

  article_numbers = await _preview_article_numbers(session, company_id, company, rows)

  now_iso = _now_iso()
  items: list[dict[str, Any]] = []
  for index, item in enumerate(rows):
    base = {"id": f"preview-{index}", "invoice_id": "preview", "sort_order": index, "created_at": now_iso}
    if item.get("line_type") == "text":
      # Free-text rows carry no amounts, as the write path stores them.
      items.append(
        {
          **base,
          "line_type": "text",
          "description": item.get("description"),
          "quantity": 0,
          "unit": "",
          "unit_price": 0,
          "discount_percent": 0,
          "line_total": 0,
          "vat_rate": 0,
          "vat_amount": 0,
          "deduction_type": None,
          "deduction_amount": 0,
          "labor_hours": None,
          "work_type": None,
          "housing_designation": None,
          "apartment_number": None,
          "brf_org_number": None,
        }
      )
      continue
    discount_percent = item.get("discount_percent") if item.get("discount_percent") is not None else 0
    line_net = compute_line_net(item.get("quantity"), item.get("unit_price"), discount_percent)
    rate = 0 if zero_vat else (item["vat_rate"] if item.get("vat_rate") is not None else vat_rules.rate)
    deduction_type = item.get("deduction_type") if deductions_apply else None
    work_type = ((item.get("work_type") or "").strip() or None) if deduction_type else None
    deduction_amount = line_deductions[index] if deduction_type else 0
    items.append(
      {
        **base,
        "line_type": "product",
        "description": item.get("description"),
        "quantity": item.get("quantity"),
        "unit": item.get("unit"),
        "unit_price": item.get("unit_price"),
        "discount_percent": discount_percent,
        "article_id": item.get("article_id"),
        "article_number": article_numbers.get(str(item["article_id"])) if item.get("article_id") else None,
        "line_total": round_ore(line_net),
        "vat_rate": rate,
        # The write path's per-line VAT, from the unrounded net.
        "vat_amount": 0 if is_delivery_note else from_double(compute_line_vat(line_net, rate)),
        "deduction_type": deduction_type,
        "deduction_amount": deduction_amount,
        "labor_hours": item.get("labor_hours") if deduction_type else None,
        "work_type": work_type,
        # Per-line property info wins, else the claim card's is stamped onto every deduction line.
        "housing_designation": (_optional_trimmed(item.get("housing_designation")) or claim_housing) if deduction_type else None,
        "apartment_number": (_optional_trimmed(item.get("apartment_number")) or claim_apartment) if deduction_type else None,
        "brf_org_number": (_optional_trimmed(item.get("brf_org_number")) or claim_brf) if deduction_type else None,
      }
    )

  billable = [item for item in items if item["line_type"] != "text"]
  subtotal = from_double(0.0) if is_delivery_note else round_ore(_sum([i["line_total"] for i in billable]))
  vat_amount = from_double(0.0) if is_delivery_note else round_ore(_sum([i["vat_amount"] for i in billable]))
  total = from_double(0.0) if is_delivery_note else round_ore(to_double(subtotal) + to_double(vat_amount))

  # The header is the sum of its rows, as on the write path.
  deduction_total = round_ore(_sum([i.get("deduction_amount") or 0 for i in billable])) if deductions_apply else 0

  # Header treatment, ruta and statutory notice from the rates the lines carry, as the write path derives them.
  line_rates: list[Any] = []
  for i in billable:
    if to_double(i["vat_rate"]) not in [to_double(r) for r in line_rates]:
      line_rates.append(i["vat_rate"])
  vat_header = derive_invoice_vat_header(vat_rules, [to_double(r) for r in line_rates], vat_registered=not not_vat_registered)
  vat_rate = 0 if is_delivery_note else (None if len(line_rates) > 1 else (line_rates[0] if line_rates else vat_rules.rate))

  invoice_date = input_.get("invoice_date") or today
  # A quote has an expiry, not a due date; the write path mirrors it into due_date.
  valid_until = (input_.get("valid_until") or input_.get("due_date")) if doc_type == "quote" else None
  due_date = valid_until or input_.get("due_date") or invoice_date

  # SEK amounts of a foreign-currency draft (ML 17 kap 29 §), at the rate of the taxable event. Preliminary; a
  # failed fetch prints no SEK rows, as a write whose fetch fails stores none.
  exchange_rate: dict[str, Any] | None = None
  if currency != "SEK":
    try:
      rate_data = await riksbanken.fetch_exchange_rate(currency, input_.get("delivery_date") or invoice_date, session)
      if rate_data:
        exchange_rate = {"rate": rate_data["rate"], "date": rate_data["date"]}
    except Exception as err:
      log.warning("preview exchange rate unavailable; rendering without SEK amounts", currency=currency, error=str(err))

  def to_sek(amount: Any) -> Any:
    if is_delivery_note:
      return None
    if currency == "SEK":
      return amount
    return sek_of_foreign(amount, exchange_rate["rate"]) if exchange_rate else None

  invoice = {
    "id": "preview",
    "user_id": str(user_id),
    "customer_id": customer["id"],
    "invoice_number": _optional_trimmed(input_.get("invoice_number")),
    "invoice_date": invoice_date,
    "due_date": due_date,
    "delivery_date": input_.get("delivery_date"),
    "valid_until": valid_until,
    "status": "draft",
    "currency": currency,
    "exchange_rate": exchange_rate["rate"] if exchange_rate else None,
    "exchange_rate_date": exchange_rate["date"] if exchange_rate else None,
    "subtotal": subtotal,
    "subtotal_sek": to_sek(subtotal),
    "vat_amount": vat_amount,
    "vat_amount_sek": to_sek(vat_amount),
    "total": total,
    "total_sek": to_sek(total),
    "vat_treatment": vat_header["vat_treatment"],
    "vat_rate": vat_rate,
    "moms_ruta": vat_header["moms_ruta"],
    "reverse_charge_text": vat_header["reverse_charge_text"],
    "vat_treatment_override": vat_override["vat_treatment"],
    "delivery_country": vat_override["delivery_country"],
    "is_late_interest_invoice": input_.get("is_late_interest_invoice") is True,
    "your_reference": _optional_trimmed(input_.get("your_reference")),
    "our_reference": _optional_trimmed(input_.get("our_reference")),
    "invoice_marking": _optional_trimmed(input_.get("invoice_marking")),
    "delivery_address": input_.get("delivery_address"),
    "notes": input_.get("notes") or None,
    "payment_link_url": _preview_payment_link(input_.get("payment_link_url")),
    "payment_cash_account_id": payee_fields.get("payment_cash_account_id"),
    "payment_details": payee,
    "qr_mode": input_.get("qr_mode"),
    # Per-invoice öresavrundning; None inherits the company setting.
    "ore_rounding": input_.get("ore_rounding"),
    "credited_invoice_id": None,
    "document_type": doc_type,
    "converted_from_id": None,
    "paid_at": None,
    "paid_amount": None,
    "deduction_total": deduction_total,
    # A preview has no stored ciphertext: the template prints this instead.
    "deduction_personnummer_masked": (
      _resolve_preview_personnummer_masked(_optional_trimmed(input_.get("deduction_personnummer")), customer) if to_double(deduction_total) > 0 else None
    ),
    "created_at": now_iso,
    "updated_at": now_iso,
  }

  # What the issued invoice will say about Autogiro: a SEK faktura to a customer with an active mandate is debited, as
  # the draft trigger decides for the stored draft. Bankgirot debits kronor only.
  if doc_type == "invoice" and is_kronor_currency(currency) and not is_preview_placeholder_customer(customer):
    mandate = await select_one(
      session,
      "SELECT payer_number FROM autogiro_mandates WHERE company_id = CAST(:c AS uuid) AND customer_id = CAST(:id AS uuid) AND status = 'active'",
      {"c": str(company_id), "id": str(customer["id"])},
    )
    invoice["autogiro_payer_number"] = mandate["payer_number"] if mandate else None

  missing: list[str] = []
  if is_preview_placeholder_customer(customer):
    missing.append("customer")
  if not input_items:
    missing.append("rows")
  if not _prints_payable_method(company, invoice, payee, language):
    missing.append("payee")

  return {
    "ok": True,
    "draft": {
      "invoice": invoice,
      "items": items,
      "customer": customer,
      "company": company,
      "payee": payee,
      "language": language,
      "missing": missing,
      "exchangeRate": exchange_rate,
    },
  }
