"""src/lib/invoices/build-invoice-write.ts and posting-account.ts (ported early by invoicing.api.01): the shared
invoice write-builder, the validation + computation that is identical whether an invoice (or proforma / delivery note
/ quote) is created (POST /invoices) or a draft is edited in place (PATCH /invoices/{id}):

- per-customer VAT rule gating (permitted rates) + not-VAT-registered zeroing, the per-invoice treatment (#2906)
- the invoice-only skattereduktion and the periodisering (accrual) guards
- subtotal / per-rate VAT / total, öre-exact per line (line_amounts)
- per-line posting-account and article validation against the company's own rows, the article number copied to the line
  and the tjänst/vara account an article derives (article_type_revenue_account)
- the konsumentkreditlag gate (consumer_credit)
- server-side ROT/RUT compute + personnummer encryption (never trust the client)
- mixed-rate detection, currency -> SEK conversion at the taxable event's rate

It does not allocate a number or emit events. `invoice_fields` exclude user_id, company_id, invoice_number and status;
`items` carry no invoice_id. The math runs on the TS's doubles.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.accruals_accounts import (
  is_accrued_income_account,
  past_period_deferral_suggestion,
  period_ends_before_invoice_month,
  suggest_revenue_balance_account,
)
from api.bookkeeping.accruals_compute import invoice_month_only_accrual_rows
from api.bookkeeping.invoice_line_vat_treatment import is_outside_scope_invoice_treatment, is_zero_rated_invoice_treatment, resolve_line_vat_treatment
from api.bookkeeping.result_account_ranges import is_bas_interest_income_account
from api.common.zod import js_trim
from api.companies.accounting_method import SettingsRead, check_accounting_method
from api.currency import riksbanken
from api.currency.currency_utils import sek_of_foreign
from api.customers.protect_personal_number import reveal_stored_customer_personal_number
from api.invoices.article_type_revenue_account import (
  ArticleDerivation,
  accounts_with_booked_sales,
  article_type_candidate_account,
  article_type_history_window,
  derive_article_type_revenue_account,
  usable_article_type_accounts,
)
from api.invoices.consumer_credit import consumer_credit_refusal
from api.invoices.delivery_address import normalize_delivery_address
from api.invoices.line_amounts import compute_line_net, compute_line_vat
from api.invoices.rot_rut_rules import DEDUCTION_INVOICE_ONLY_ERROR, compute_invoice_deduction_total, compute_line_deductions, validate_invoice
from api.invoices.service import INVOICE_POSTING_ACCOUNT_REGEX, is_invoice_line_posting_account
from api.invoices.vat_rules import derive_invoice_vat_header, explain_vat_treatment, outside_scope_line_refusal, resolve_invoice_vat_rules
from api.money import js_math_round, round_ore_double, to_double
from api.salary import service as salary_service
from api.vat import service as vat_service

__all__ = ["INVOICE_POSTING_ACCOUNT_REGEX", "BuildResult", "build_invoice_write_data", "is_balance_sheet_account", "is_zero_vat_only_posting_account"]


def is_balance_sheet_account(account: str) -> bool:
  """posting-account.ts isBalanceSheetAccount: BAS class 1-2."""
  return re.match(r"[12]", account) is not None


def is_zero_vat_only_posting_account(account: str) -> bool:
  """posting-account.ts isZeroVatOnlyPostingAccount: a line on this account must carry 0 % VAT: a balance-sheet account
  (deposit, advance, outlay, loan amortization) or an interest-income one (granting credit is VAT exempt, ML 10 kap.). On
  a VAT-bearing line either would divert the tax base away from a 3xxx account and understate ruta 05."""
  return is_balance_sheet_account(account) or is_bas_interest_income_account(account)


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


async def _read_all(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[Mapping[str, Any]]:
  async with session.begin_nested():
    return list((await session.execute(text(sql), params)).mappings().all())


async def _settings(session: AsyncSession, columns: str, company: str) -> SettingsRead:
  try:
    rows = await _read_all(session, f"SELECT {columns} FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company})
  except DBAPIError as error:
    return SettingsRead(None, error)
  return SettingsRead(rows[0] if rows else None)


async def _accrual_refusal(
  session: AsyncSession, company: str, document_type: str, treatment: str, invoice_date: str, items: list[dict[str, Any]]
) -> BuildResult | None:
  """The periodisering guards: the flows where deferral has no meaning (cash method, reverse charge/export and outside
  scope, whose 0 % lines must reflect the full sale, and non-invoice documents), then each row's period against the
  effective invoice date. The line schema already validated the period's shape."""
  if document_type != "invoice":
    return _fail("INVOICE_CREATE_ACCRUAL_INVALID", {"reason": "document_type", "documentType": document_type})
  if is_zero_rated_invoice_treatment(treatment) or is_outside_scope_invoice_treatment(treatment):
    return _fail("INVOICE_CREATE_ACCRUAL_INVALID", {"reason": "vat_treatment", "vatTreatment": treatment})
  # Fail closed (accounted#58): an unreadable method must not let a kontantmetod company defer revenue it books only at
  # payment.
  method = check_accounting_method(await _settings(session, "accounting_method", company))
  if not method.ok:
    assert method.code is not None
    return _fail(method.code, dict(method.details) if method.details is not None else None)
  if method.accounting_method != "accrual":
    return _fail("INVOICE_CREATE_ACCRUAL_INVALID", {"reason": "accounting_method"})

  # A period lying only in the invoice month credits 29xx and debits it back in that same month. Checked here, where every
  # door's effective invoice date and rows meet.
  periods = [SimpleNamespace(accrual_period_start=item.get("accrual_period_start"), accrual_period_end=item.get("accrual_period_end")) for item in items]
  invoice_month_rows = invoice_month_only_accrual_rows(invoice_date, periods)
  if invoice_month_rows:
    return _fail("INVOICE_CREATE_ACCRUAL_INVOICE_MONTH", {"rows": [index + 1 for index in invoice_month_rows], "invoiceDate": invoice_date})

  # An upplupen intäkt (17xx, #62) is revenue of months before the invoice month. A period that reaches the invoice month
  # is refused, not split: the invoice month's own revenue is no accrual.
  accrued_income_rows = [
    index + 1
    for index, item in enumerate(items)
    if item.get("accrual_period_end")
    and is_accrued_income_account(item.get("accrual_balance_account"))
    and not period_ends_before_invoice_month(item["accrual_period_end"], invoice_date)
  ]
  if accrued_income_rows:
    return _fail("INVOICE_ACCRUED_INCOME_PERIOD_INVALID", {"rows": accrued_income_rows, "invoiceDate": invoice_date})

  # The opposite (accounted#113): a förutbetald intäkt (29xx) of months that ended before the invoice month would book all
  # of them on the invoice date, so it is refused naming the upplupen account. An omitted account gets that account.
  past_deferrals: list[tuple[int, str]] = []
  for index, item in enumerate(items):
    if not item.get("accrual_period_start") or not item.get("accrual_balance_account"):
      continue
    suggested = past_period_deferral_suggestion("revenue", None, item["accrual_balance_account"], item.get("accrual_period_end"), invoice_date)
    if suggested:
      past_deferrals.append((index + 1, suggested))
  if past_deferrals:
    return _fail(
      "INVOICE_DEFERRED_INCOME_PERIOD_PAST",
      {"rows": [row for row, _ in past_deferrals], "invoiceDate": invoice_date, "suggestedAccount": past_deferrals[0][1]},
    )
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
  vat_settings = (await _settings(session, "vat_registered, fiscal_year_start_month", company)).data or {}
  not_vat_registered = vat_settings.get("vat_registered") is False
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

  # No Swedish VAT and no ruta (outside_scope) only for lines that are not a supply: each priced line names its
  # interest-income account.
  if is_outside_scope_invoice_treatment(vat_rules.treatment):
    line_refusal = outside_scope_line_refusal(items)
    if line_refusal:
      return _fail("INVOICE_VAT_TREATMENT_OUTSIDE_SCOPE_LINE", line_refusal)

  # A skattereduktion exists on a faktura only: a quote, a proforma and a delivery note store none of its fields, so a
  # claim on them is refused, never saved without the claim (#3030). Text rows drop the flag on every document type.
  if document_type != "invoice" and any(item.get("line_type") != "text" and item.get("deduction_type") for item in items):
    return _fail(
      "INVOICE_CREATE_ROT_RUT_VALIDATION",
      {"reason": "document_type", "documentType": document_type, "errors": [DEDUCTION_INVOICE_ONLY_ERROR], "warnings": []},
    )

  has_accrual = any(item.get("accrual_period_start") and item.get("accrual_period_end") for item in items)
  if has_accrual:
    refusal = await _accrual_refusal(session, company, document_type, vat_rules.treatment, input_["invoice_date"], items)
    if refusal:
      return refusal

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
      # A class 1-2 or interest-income (PH 246) posting override is only valid on zero-VAT lines.
      if item.get("revenue_account") and is_zero_vat_only_posting_account(item["revenue_account"]) and rate > 0:
        return _fail("INVOICE_CREATE_POSTING_ACCOUNT_VAT_CONFLICT", {"account": item["revenue_account"], "vatRate": rate})
      line_total = compute_line_net(item.get("quantity"), item.get("unit_price"), item.get("discount_percent"))
      vat_amount = round_ore_double(vat_amount + compute_line_vat(line_total, rate))
  total = 0 if document_type == "delivery_note" else round_ore_double(subtotal + vat_amount)

  # Konsumentkreditlag (2026:1011): an invoice to a consumer stays a särskild fakturakredit only without an invoice fee and
  # due within 50 days of delivery. Checked here so every door that writes an invoice answers alike.
  credit_refusal = consumer_credit_refusal(
    customer_type=customer["customer_type"],
    document_type=document_type,
    invoice_date=input_["invoice_date"],
    due_date=input_.get("due_date") or "",
    delivery_date=input_.get("delivery_date"),
    total=total,
    items=items,
  )
  if credit_refusal:
    return _fail(credit_refusal["code"], credit_refusal["details"])

  # Posting-account overrides must be real, active accounts of this company that an invoice line may post to: class 1-3 or
  # interest income.
  override_accounts = list(dict.fromkeys(item["revenue_account"] for item in items if item.get("revenue_account")))
  if override_accounts:
    try:
      active = await _read_all(
        session,
        "SELECT account_number FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND is_active = true AND account_number = ANY(CAST(:a AS text[]))",
        {"c": company, "a": override_accounts},
      )
    except DBAPIError as e:
      return BuildResult(ok=False, db_error=e)
    valid = {row["account_number"] for row in active if is_invoice_line_posting_account(row["account_number"])}
    invalid = [a for a in override_accounts if a not in valid]
    if invalid:
      return _fail("INVOICE_CREATE_REVENUE_ACCOUNT_INVALID", {"invalidAccounts": invalid})

  # Article linkage is a tenancy invariant: the FK proves existence, not ownership. The same read gives each line its
  # article number (crm#1084) and says whether the article derives its account (crm#1661).
  article_numbers: dict[str, str | None] = {}
  article_derivation: dict[str, ArticleDerivation] = {}
  article_ids = list(dict.fromkeys(str(item["article_id"]) for item in items if item.get("line_type") != "text" and item.get("article_id")))
  if article_ids:
    try:
      article_rows = await _read_all(
        session,
        "SELECT CAST(id AS text) AS id, article_number, type, revenue_account FROM articles "
        + "WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
        {"c": company, "ids": article_ids},
      )
    except DBAPIError as e:
      return BuildResult(ok=False, db_error=e)
    for row in article_rows:
      article_numbers[row["id"]] = _trim(row["article_number"]) or None
      article_derivation[row["id"]] = ArticleDerivation(type=row["type"], derives=not row["revenue_account"])
    invalid_articles = [a for a in article_ids if a not in article_numbers]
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

  # "Härleds automatiskt" by article type (crm#1661), following the company's own practice. At most two reads per invoice
  # (the chart, then the history), for exactly the accounts its lines ask for, and none when no line's article derives a
  # type account.
  def type_line(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
      "requested": item.get("revenue_account"),
      "treatment": resolve_line_vat_treatment(item_rate(item), vat_header["vat_treatment"]),
      "article": article_derivation.get(str(item["article_id"])) if item.get("article_id") else None,
    }

  candidates = [article_type_candidate_account(**type_line(item)) for item in items if item.get("line_type") != "text"]
  type_accounts = list(dict.fromkeys(a for a in candidates if a is not None))
  usable_type_accounts: set[str] = set()
  window = article_type_history_window(input_["invoice_date"], vat_settings.get("fiscal_year_start_month"))
  if type_accounts and window:
    try:
      in_chart = usable_article_type_accounts(
        await _read_all(
          session,
          "SELECT account_number, account_name, account_class, default_vat_rate, default_vat_treatment FROM chart_of_accounts "
          + "WHERE company_id = CAST(:c AS uuid) AND is_active = true AND account_number = ANY(CAST(:a AS text[]))",
          {"c": company, "a": type_accounts},
        )
      )
      if in_chart:
        # The posted ledger's per-day sums: a company not built yet reads as no history and keeps the default.
        history = await _read_all(
          session,
          "SELECT account_number, credit FROM ledger_account_days WHERE company_id = CAST(:c AS uuid) AND account_number = ANY(CAST(:a AS text[])) "
          + "AND entry_date BETWEEN CAST(CAST(:from AS text) AS date) AND CAST(CAST(:to AS text) AS date) AND credit > 0",
          {"c": company, "a": sorted(in_chart), **window},
        )
        usable_type_accounts = accounts_with_booked_sales(history)
    except DBAPIError as e:
      return BuildResult(ok=False, db_error=e)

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
          "article_number": None,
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
        # Frozen like revenue_account: renumbering or deleting the article later never changes what this line prints.
        "article_number": article_numbers.get(str(item["article_id"])) if item.get("article_id") else None,
        # An article that derives its account books the company's tjänst/vara account for this rate when it keeps and uses
        # one (crm#1661), else None.
        "revenue_account": derive_article_type_revenue_account(**type_line(item), usable=usable_type_accounts),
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
        # An omitted account takes the form's suggestion: 1790 for months before the invoice month, else 2970.
        "accrual_balance_account": (
          item["accrual_balance_account"]
          if item.get("accrual_balance_account") is not None
          else suggest_revenue_balance_account(item["accrual_period_end"], input_["invoice_date"])
        )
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
