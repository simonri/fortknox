"""src/lib/invoices/build-invoice-write.ts and posting-account.ts (ported early by invoicing.api.01): the shared
invoice write-builder, the validation + computation that is identical whether an invoice (or proforma / delivery note
/ quote) is created (POST /invoices) or a draft is edited in place (PATCH /invoices/{id}):

- per-customer VAT rule gating (permitted rates) + not-VAT-registered zeroing, the per-invoice treatment (#2906)
- periodisering (accrual) guards
- subtotal / per-rate VAT / total, öre-exact per line (line_amounts)
- per-line posting-account and article validation against the company's own rows
- server-side ROT/RUT compute + personnummer encryption (never trust the client)
- mixed-rate detection, currency -> SEK conversion at the taxable event's rate

It does not allocate a number or emit events. `invoice_fields` exclude user_id, company_id, invoice_number and status;
`items` carry no invoice_id. The math runs on the TS's doubles.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_accounts import DEFAULT_DEFERRED_REVENUE_ACCOUNT
from api.common.zod import js_trim
from api.currency import riksbanken
from api.currency.currency_utils import sek_of_foreign
from api.customers.protect_personal_number import reveal_stored_customer_personal_number
from api.invoices.delivery_address import normalize_delivery_address
from api.invoices.line_amounts import compute_line_net, compute_line_vat
from api.invoices.rot_rut_rules import compute_invoice_deduction_total, compute_line_deductions, validate_invoice
from api.invoices.service import INVOICE_POSTING_ACCOUNT_REGEX
from api.invoices.vat_rules import derive_invoice_vat_header, explain_vat_treatment, resolve_invoice_vat_rules
from api.money import js_math_round, round_ore_double, to_double
from api.salary import service as salary_service
from api.vat import service as vat_service

__all__ = ["INVOICE_POSTING_ACCOUNT_REGEX", "BuildResult", "build_invoice_write_data", "is_balance_sheet_account"]


def is_balance_sheet_account(account: str) -> bool:
  """posting-account.ts isBalanceSheetAccount: BAS class 1-2."""
  return re.match(r"[12]", account) is not None


def _r2(x: float) -> float:
  return js_math_round(x * 100) / 100


def _num(value: Any) -> float:
  return to_double(value) if value is not None else 0.0


def _trim(value: Any) -> str:
  return js_trim(value) if isinstance(value, str) else ""


@dataclass(slots=True)
class BuildResult:
  ok: bool
  invoice_fields: dict[str, Any] = field(default_factory=dict)
  items: list[dict[str, Any]] = field(default_factory=list)
  warnings: list[dict[str, Any]] = field(default_factory=list)
  code: str | None = None
  details: dict[str, Any] | None = None
  db_error: Exception | None = None


def _fail(code: str, details: dict[str, Any] | None = None) -> BuildResult:
  return BuildResult(ok=False, code=code, details=details)


async def _scalar(session: AsyncSession, sql: str, params: dict[str, Any]) -> Any:
  try:
    async with session.begin_nested():
      return (await session.execute(text(sql), params)).scalar_one_or_none()
  except DBAPIError:
    return None


async def build_invoice_write_data(
  session: AsyncSession,
  *,
  company_id: Any,
  customer: Mapping[str, Any],
  document_type: str,
  input_: dict[str, Any],
  existing_personnummer: Mapping[str, Any] | None = None,
  existing_vat_override: Mapping[str, Any] | None = None,
) -> BuildResult:
  """`input_` holds the keys the request carried (an absent key is the TS's undefined). Its `items` are mutated as the
  TS mutated them (a non-momsregistrerad company's rates zeroed)."""
  items: list[dict[str, Any]] = input_["items"]
  company = str(company_id)

  # VAT registration gate: a non-momsregistrerad company books no output VAT.
  vat_registered = await _scalar(session, "SELECT vat_registered FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company})
  not_vat_registered = vat_registered is False
  if not_vat_registered and document_type != "delivery_note":
    for item in items:
      item["vat_rate"] = 0

  # What the invoice says about its own supply (#2906): a pair, replaced together, kept from the draft when unmentioned.
  override_sent = "vat_treatment" in input_ or "delivery_country" in input_
  stated = {"vat_treatment": input_.get("vat_treatment"), "delivery_country": input_.get("delivery_country")} if override_sent else existing_vat_override
  vat_override = {
    "vat_treatment": (stated or {}).get("vat_treatment"),
    "delivery_country": vat_service.normalize_country_code((stated or {}).get("delivery_country")),
  }
  has_override = vat_override["vat_treatment"] is not None or vat_override["delivery_country"] is not None
  if has_override and not_vat_registered:
    return _fail("INVOICE_VAT_TREATMENT_NOT_VAT_REGISTERED", dict(vat_override))

  resolved = resolve_invoice_vat_rules(customer, vat_override)
  if not resolved.ok:
    return _fail(resolved.code or "INVOICE_VAT_TREATMENT_DELIVERY_COUNTRY_MISMATCH", resolved.details)
  vat_rules = resolved.rules
  assert vat_rules is not None
  allowed_rates = list(dict.fromkeys(r.rate for r in resolved.permitted_rates))

  def item_rate(item: Mapping[str, Any]) -> float:
    return _num(item["vat_rate"]) if "vat_rate" in item and item["vat_rate"] is not None else vat_rules.rate

  # Periodisering guards.
  has_accrual = any(item.get("accrual_period_start") and item.get("accrual_period_end") for item in items)
  if has_accrual:
    if document_type != "invoice":
      return _fail("INVOICE_CREATE_ACCRUAL_INVALID", {"reason": "document_type", "documentType": document_type})
    if vat_rules.treatment in ("reverse_charge", "export"):
      return _fail("INVOICE_CREATE_ACCRUAL_INVALID", {"reason": "vat_treatment", "vatTreatment": vat_rules.treatment})
    method = await _scalar(session, "SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company})
    if (method or "accrual") != "accrual":
      return _fail("INVOICE_CREATE_ACCRUAL_INVALID", {"reason": "accounting_method"})

  # Free-text rows carry no amounts. Line totals are net of any per-line discount, each already in öre; the header sums
  # are rounded so float addition cannot leave a fraction of an öre.
  subtotal = 0.0
  for item in items:
    if item.get("line_type") != "text":
      subtotal = subtotal + compute_line_net(item.get("quantity"), item.get("unit_price"), item.get("discount_percent"))
  subtotal = round_ore_double(subtotal)

  vat_amount = 0.0
  if document_type != "delivery_note":
    for item in items:
      if item.get("line_type") == "text":
        continue
      rate = item_rate(item)
      if rate not in allowed_rates:
        return _fail("INVOICE_CREATE_VAT_RULE_VIOLATION", {"attemptedRate": rate, "allowedRates": allowed_rates, "customerType": customer["customer_type"]})
      # A class 1-2 posting override is only valid on zero-VAT lines.
      if item.get("revenue_account") and is_balance_sheet_account(item["revenue_account"]) and rate > 0:
        return _fail("INVOICE_CREATE_POSTING_ACCOUNT_VAT_CONFLICT", {"account": item["revenue_account"], "vatRate": rate})
      line_total = compute_line_net(item.get("quantity"), item.get("unit_price"), item.get("discount_percent"))
      vat_amount = round_ore_double(vat_amount + compute_line_vat(line_total, rate))
  total = 0 if document_type == "delivery_note" else round_ore_double(subtotal + vat_amount)

  # Posting-account overrides must be real, active class 1-3 accounts of this company.
  override_accounts = list(dict.fromkeys(item["revenue_account"] for item in items if item.get("revenue_account")))
  if override_accounts:
    try:
      async with session.begin_nested():
        valid = set(
          (
            await session.execute(
              text("""
                SELECT account_number FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_class >= 1 AND account_class <= 3
                   AND is_active = true AND account_number = ANY(CAST(:a AS text[]))
              """),
              {"c": company, "a": override_accounts},
            )
          ).scalars()
        )
    except DBAPIError as e:
      return BuildResult(ok=False, db_error=e)
    invalid = [a for a in override_accounts if a not in valid]
    if invalid:
      return _fail("INVOICE_CREATE_REVENUE_ACCOUNT_INVALID", {"invalidAccounts": invalid})

  # Article linkage is a tenancy invariant: the FK proves existence, not ownership.
  article_ids = list(dict.fromkeys(item["article_id"] for item in items if item.get("line_type") != "text" and item.get("article_id")))
  if article_ids:
    try:
      async with session.begin_nested():
        found = {
          str(a)
          for a in (
            await session.execute(
              text("SELECT id FROM articles WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))"), {"c": company, "ids": article_ids}
            )
          ).scalars()
        }
    except DBAPIError as e:
      return BuildResult(ok=False, db_error=e)
    invalid_articles = [a for a in article_ids if a not in found]
    if invalid_articles:
      return _fail("INVOICE_CREATE_ARTICLE_INVALID", {"invalidArticleIds": invalid_articles})

  # ROT/RUT-avdrag, computed server-side; only real invoices carry a deduction model.
  deduction_total = 0.0
  line_deductions: list[float] = []
  pn_encrypted: str | None = None
  pn_last4: str | None = None
  if document_type == "invoice":
    fastighet = bool(_trim(input_.get("deduction_housing_designation")))
    apartment = bool(_trim(input_.get("deduction_apartment_number")))
    brf = bool(_trim(input_.get("deduction_brf_org_number")))
    if (apartment or brf) and not (apartment and brf):
      return _fail(
        "INVOICE_CREATE_ROT_RUT_VALIDATION",
        {"errors": ["För bostadsrätt krävs både lägenhetsnummer och föreningens organisationsnummer."], "warnings": []},
      )
    housing_provided = fastighet or (apartment and brf)
    personnummer_raw = _trim(input_.get("deduction_personnummer"))

    validate_input = [
      {
        "unit_price": item.get("unit_price"),
        "quantity": item.get("quantity"),
        "discount_percent": item.get("discount_percent") if item.get("discount_percent") is not None else 0,
        "deduction_type": item.get("deduction_type"),
        "vat_rate": item_rate(item),
        "labor_hours": item.get("labor_hours"),
        "work_type": item.get("work_type"),
        "housing_designation": item.get("housing_designation"),
      }
      for item in items
    ]
    has_deduction_items = any(i["deduction_type"] is not None for i in validate_input)
    keep_stored = len(personnummer_raw) == 0 and has_deduction_items and bool(existing_personnummer)
    card_personnummer: str | None = None
    if len(personnummer_raw) == 0 and has_deduction_items and not keep_stored and customer.get("customer_type") == "individual":
      try:
        revealed = reveal_stored_customer_personal_number(customer.get("personal_number"))
        expanded = salary_service.expand_personnummer_to12(revealed) if revealed else None
        if expanded and salary_service.validate_personnummer(expanded)["valid"]:
          card_personnummer = expanded
      except Exception as err:
        # An unported owner is not an undecryptable value (ruling 14).
        from api.common.port_stub import PortStub

        if isinstance(err, PortStub):
          raise
    personnummer_provided = len(personnummer_raw) > 0 or keep_stored or card_personnummer is not None
    validation = validate_invoice(validate_input, personnummer_provided, housing_provided, {"currency": input_.get("currency")})
    if validation.errors:
      return _fail("INVOICE_CREATE_ROT_RUT_VALIDATION", {"errors": validation.errors, "warnings": validation.warnings})

    # SEK: whole kronor per claim, the amount Skatteverket pays; header and rows come from the same amounts.
    deduction_total = compute_invoice_deduction_total(validate_input, input_["currency"])
    line_deductions = compute_line_deductions(validate_input, input_["currency"])
    if keep_stored and existing_personnummer:
      pn_encrypted = existing_personnummer["encrypted"]
      pn_last4 = existing_personnummer.get("last4")
    elif personnummer_raw:
      pn_valid = salary_service.validate_personnummer(personnummer_raw)
      if not pn_valid["valid"]:
        return _fail("INVOICE_CREATE_ROT_RUT_PERSONNUMMER_INVALID", {"error": pn_valid.get("error")})
      pn_encrypted = salary_service.encrypt_personnummer(personnummer_raw)
      pn_last4 = salary_service.extract_last4(personnummer_raw)
    elif card_personnummer:
      pn_encrypted = salary_service.encrypt_personnummer(card_personnummer)
      pn_last4 = salary_service.extract_last4(card_personnummer)

  unique_rates = list(dict.fromkeys(item_rate(item) for item in items if item.get("line_type") != "text"))
  is_mixed = len(unique_rates) > 1
  vat_header = derive_invoice_vat_header(vat_rules, unique_rates, vat_registered=not not_vat_registered)

  exchange_rate: float | None = None
  exchange_rate_date: str | None = None
  subtotal_sek: float | None = None
  vat_amount_sek: float | None = None
  total_sek: float | None = None
  currency = input_["currency"]
  if currency != "SEK":
    # The rate at the taxable event (ML 8 kap 21-23 §): delivery_date when set, else invoice_date.
    rate_date = input_.get("delivery_date") or input_["invoice_date"]
    rate_data = await riksbanken.fetch_exchange_rate(currency, rate_date, session)
    if rate_data:
      exchange_rate = to_double(rate_data["rate"])
      exchange_rate_date = rate_data["date"]
      subtotal_sek = to_double(sek_of_foreign(subtotal, exchange_rate))
      vat_amount_sek = to_double(sek_of_foreign(vat_amount, exchange_rate))
      total_sek = to_double(sek_of_foreign(total, exchange_rate))
  else:
    subtotal_sek = _r2(subtotal)
    vat_amount_sek = _r2(vat_amount)
    total_sek = _r2(total)

  # A quote has no due date, only an expiry; due_date (NOT NULL) mirrors valid_until.
  valid_until = (input_.get("valid_until") if input_.get("valid_until") is not None else input_.get("due_date")) if document_type == "quote" else None
  is_delivery_note = document_type == "delivery_note"

  invoice_fields: dict[str, Any] = {
    "customer_id": input_["customer_id"],
    "invoice_date": input_["invoice_date"],
    "due_date": valid_until if valid_until is not None else input_.get("due_date"),
    "delivery_date": input_.get("delivery_date"),
    "valid_until": valid_until,
    "currency": currency,
    "exchange_rate": exchange_rate,
    "exchange_rate_date": exchange_rate_date,
    "subtotal": 0 if is_delivery_note else subtotal,
    "subtotal_sek": None if is_delivery_note else subtotal_sek,
    "vat_amount": vat_amount,
    "vat_amount_sek": None if is_delivery_note else vat_amount_sek,
    "total": total,
    "total_sek": None if is_delivery_note else total_sek,
    "remaining_amount": round_ore_double(total - deduction_total) if document_type == "invoice" else 0,
    "vat_treatment": vat_header["vat_treatment"],
    "vat_rate": 0 if is_delivery_note else (None if is_mixed else (unique_rates[0] if unique_rates else vat_rules.rate)),
    "moms_ruta": vat_header["moms_ruta"],
    "reverse_charge_text": vat_header["reverse_charge_text"],
    "vat_treatment_override": vat_override["vat_treatment"],
    "delivery_country": vat_override["delivery_country"],
    "invoice_marking": _trim(input_.get("invoice_marking")) or None,
    # Present only when the input carried it: an omitted address leaves the column alone.
    **({"delivery_address": normalize_delivery_address(input_["delivery_address"])} if "delivery_address" in input_ else {}),
    "payment_link_url": _trim(input_.get("payment_link_url")) or None,
    "payment_link_auto": input_["payment_link_auto"] if input_.get("payment_link_auto") is not None else True,
    "ore_rounding": input_.get("ore_rounding"),
    "document_type": document_type,
    "deduction_total": deduction_total,
    "deduction_personnummer_encrypted": pn_encrypted,
    "deduction_personnummer_last4": pn_last4,
    "default_dimensions": input_.get("default_dimensions") or {},
  }
  # undefined keys were dropped by supabase-js: an omitted reference or note leaves the column alone.
  for key in ("your_reference", "our_reference", "notes"):
    if key in input_:
      invoice_fields[key] = input_[key]
  if "qr_mode" in input_:
    invoice_fields["qr_mode"] = input_["qr_mode"]

  item_rows: list[dict[str, Any]] = []
  for index, item in enumerate(items):
    if item.get("line_type") == "text":
      item_rows.append(
        {
          "sort_order": index,
          "line_type": "text",
          "description": item.get("description") or "",
          "quantity": 0,
          "unit": "",
          "unit_price": 0,
          "discount_percent": 0,
          "line_total": 0,
          "vat_rate": 0,
          "vat_amount": 0,
          "article_id": None,
          "revenue_account": None,
          "sales_order_item_id": None,
          "deduction_type": None,
          "deduction_amount": 0,
          "labor_hours": None,
          "work_type": None,
          "housing_designation": None,
          "apartment_number": None,
          "brf_org_number": None,
          "accrual_period_start": None,
          "accrual_period_end": None,
          "accrual_balance_account": None,
          "dimensions": {},
        }
      )
      continue
    rate = item_rate(item)
    discount = item.get("discount_percent") if item.get("discount_percent") is not None else 0
    line_total = compute_line_net(item.get("quantity"), item.get("unit_price"), discount)
    item_vat = 0 if is_delivery_note else compute_line_vat(line_total, rate)
    deduction_type = item.get("deduction_type") if document_type == "invoice" else None
    deduction_amount = line_deductions[index] if deduction_type else 0
    is_invoice = document_type == "invoice"

    def claim(key: str, invoice_key: str, item: dict[str, Any] = item, deduction_type: Any = deduction_type, is_invoice: bool = is_invoice) -> Any:
      if not (is_invoice and deduction_type):
        return None
      per_line = item.get(key)
      return (per_line if per_line is not None else (_trim(input_.get(invoice_key)) if input_.get(invoice_key) is not None else None)) or None

    accrual_ok = is_invoice and not deduction_type
    item_rows.append(
      {
        "sort_order": index,
        "line_type": "product",
        "description": item.get("description"),
        "quantity": item.get("quantity"),
        "unit": item.get("unit"),
        "unit_price": item.get("unit_price"),
        "discount_percent": discount,
        "line_total": line_total,
        "vat_rate": rate,
        "vat_amount": item_vat,
        "article_id": item.get("article_id"),
        "revenue_account": item.get("revenue_account"),
        "sales_order_item_id": item.get("sales_order_item_id") if is_invoice else None,
        "deduction_type": deduction_type,
        "deduction_amount": deduction_amount,
        "labor_hours": item.get("labor_hours") if is_invoice else None,
        "work_type": (_trim(item.get("work_type")) or None) if is_invoice else None,
        "housing_designation": claim("housing_designation", "deduction_housing_designation"),
        "apartment_number": claim("apartment_number", "deduction_apartment_number"),
        "brf_org_number": claim("brf_org_number", "deduction_brf_org_number"),
        "accrual_period_start": item.get("accrual_period_start") if accrual_ok else None,
        "accrual_period_end": item.get("accrual_period_end") if accrual_ok else None,
        "accrual_balance_account": (item["accrual_balance_account"] if item.get("accrual_balance_account") is not None else DEFAULT_DEFERRED_REVENUE_ACCOUNT)
        if accrual_ok and item.get("accrual_period_start") and item.get("accrual_period_end")
        else None,
        "dimensions": item.get("dimensions") or {},
      }
    )

  warnings = (
    []
    if not_vat_registered or is_delivery_note or not resolved.explain_from_customer
    else explain_vat_treatment(customer, [row["vat_rate"] for row in item_rows if row["line_type"] != "text"])
  )
  return BuildResult(ok=True, invoice_fields=invoice_fields, items=item_rows, warnings=warnings)
