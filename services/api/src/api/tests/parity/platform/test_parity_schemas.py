"""lib/api/schemas.ts against Node (fixtures from docs/port/tools/parity/record_platform_schemas.py, zod 4.6.7):
String#trim, the payment-link https check and Zod's url check (WHATWG URL parsing), the key order of every object
schema, the owner-module constants the schemas are typed on, and safeParse of ~15000 request bodies (success, the
parsed data as JSON text, and every issue's code, path and message, in order)."""

import importlib
import pkgutil
import re
from decimal import Decimal
from typing import Any

import api.common.api_schemas as api_schemas
import pytest
from api.common.api_schemas.invoices import _is_https_url
from api.common.js_json import js_stringify, json_parse
from api.common.port_stub import PortStub
from api.common.zod import js_trim, safe_parse, url, zod_output
from api.money import from_double, to_double
from api.tests.port_manifest import behind_pin, pending_repin
from pydantic import BaseModel

# The fixtures were recorded at the previous pin (b0b481b9d); tenancy.delta.07 brought ENTITY_TYPES, CompanyRole and
# UpdateSettingsSchema to the f55bc8614 pin. platform re-records them at its delta (FOLLOWUPS).
STALE_PIN = "platform fixtures recorded at b0b481b9d; tenancy is at the f55bc8614 pin until platform re-records them"

_MODULES = [importlib.import_module(f"api.common.api_schemas.{m.name}") for m in pkgutil.iter_modules(api_schemas.__path__)]

# Bodies whose validation reaches another module's PortStub (a transform or refinement of a body that passes its
# fields). Each one parses exactly once its owner ports the stub; the bound only ever goes down.
_STUB_BLOCKED_MAX = 31
_STUB_PARTIAL_MAX = 0
# Bodies Zod accepts that the port parsed too (not stub-blocked), and the schemas among them: the success path
# pinned in Python. Both bounds only ever go up.
_NEAR_VALID_SUCCESSES_MIN = 3_470
_NEAR_VALID_SUCCESS_SCHEMAS_MIN = 224
_NEAR_VALID_STUB_BLOCKED_MAX = 873
_NEAR_VALID_STUB_PARTIAL_MAX = 6


# Owner values the f55bc8614 pin extended whose owner port is still at b0b481b9d. Each entry: the delta row that brings
# the owner to the pin, where the recorded result shows the difference ("message" or "data"), the pin's rendering and
# the port's, and the values a body sends that only the pin accepts. While that row is open (pending_repin), the
# recorded result is compared with the pin's rendering replaced by the port's, and a body sending one of those values
# is counted as behind the owner instead of compared; once the owner's delta closes, every body is compared as
# recorded (DECISIONS platform.delta.03).
def _options(values: tuple[str, ...]) -> str:
  return "|".join(f'"{value}"' for value in values)


_ENTITY_TYPES_PIN = ("enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening", "bostadsrattsforening")
_VAT_OVERRIDES_PIN = ("standard", "export", "reverse_charge", "reverse_charge_domestic", "outside_scope")
_OWNER_LAG: tuple[tuple[str, str, str, str, tuple[str, ...]], ...] = (
  # ENTITY_TYPES (tenancy.delta.07)
  ("src/lib/company/entity-type.ts", "message", _options(_ENTITY_TYPES_PIN), _options(_ENTITY_TYPES_PIN[:-1]), ("bostadsrattsforening",)),
  # INVOICE_VAT_TREATMENT_OVERRIDES (invoicing.delta.15)
  ("src/lib/invoices/invoice-vat-override.ts", "message", _options(_VAT_OVERRIDES_PIN), _options(_VAT_OVERRIDES_PIN[:3]), _VAT_OVERRIDES_PIN[3:]),
  # DIMENSION_RULE_POLICY's enforced types in the API voucher doors' source_type message (ledger.delta.01)
  ("src/lib/bookkeeping/dimension-rule-policy.ts", "message", "webshop_order, pos_daily_sales, ", "webshop_order, ", ("pos_daily_sales",)),
  # SalaryCalculationPolicySchema's new defaulted key (salary's delta of calculation-policy.ts)
  ("src/lib/salary/calculation-policy.ts", "data", ',"vacation_day_value":"daily_divisor"', "", ("vacation_day_value",)),
)


def _lagging() -> tuple[tuple[str, str, str, tuple[str, ...]], ...]:
  pending = pending_repin("files")
  return tuple((where, pin, port, sent) for key, where, pin, port, sent in _OWNER_LAG if key in pending)


_LAGGING = _lagging()


def _rebrand(message: str) -> str:
  """User-visible prose says Fortknox (PLAN 1 naming), as the structured-error registry's rebrand() does."""
  message = re.sub(r"\b([Aa])n Accounted(?!://)", r"\1 Fortknox", message)
  return re.sub(r"Accounted(?!://)", "Fortknox", message)


def _expected(result: dict[str, Any]) -> dict[str, Any]:
  """The recorded result as the port must answer it: rebranded, with the lagging owner values' rendering the port's."""
  if result["success"]:
    data = result["data"]
    for where, pin, port, _sent in _LAGGING:
      if where == "data":
        data = data.replace(pin, port)
    return {**result, "data": data}
  issues = []
  for issue in result["issues"]:
    message = _rebrand(issue["message"])
    for where, pin, port, _sent in _LAGGING:
      if where == "message":
        message = message.replace(pin, port)
    issues.append({**issue, "message": message})
  return {**result, "issues": issues}


def _sends_lagging(body: str) -> bool:
  return any(f'"{value}"' in body for _where, _pin, _port, sent in _LAGGING for value in sent)


def _schema(name: str) -> Any:
  for module in _MODULES:
    if hasattr(module, name):
      return getattr(module, name)
  raise KeyError(name)


def _doubles(value: Any) -> Any:
  """The parsed data as Zod's JSON numbers: an amount (a Decimal of the double's shortest digits, ZMoney) is that
  double again, losslessly."""
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, list):
    return [_doubles(v) for v in value]
  if isinstance(value, dict):
    return {k: _doubles(v) for k, v in value.items()}
  return value


def _zod_issues(name: str, body: str) -> tuple[dict[str, Any], tuple[tuple[str, str], ...]]:
  """safe_parse as the oracle records it, and the refinements that stopped early (ZodValidationError.skipped)."""
  result = safe_parse(_schema(name), json_parse(body))
  if result.success:
    return {"success": True, "data": js_stringify(_doubles(zod_output(result.data))), "issues": []}, ()
  assert result.error is not None
  issues = [{"code": i.code, "path": list(i.path), "message": i.message} for i in result.error.issues]
  return {"success": False, "data": None, "issues": issues}, result.error.skipped


def _subsequence(part: list[Any], whole: list[Any]) -> bool:
  it = iter(whole)
  return all(any(item == other for other in it) for item in part)


def _compare(fixture: Any) -> dict[str, Any]:
  """Every recorded body through the port. A body that reaches an unported stub counts as blocked: on a valid
  body the stub raises (`blocked`); on a failed one the refinement that reached it stops early and keeps the issues
  it added (`stub_partial`), which must be Zod's issues in Zod's order with only the stub's share missing. A body
  that differs only by an owner enum behind the pin counts as `owner_behind` (_OWNER_LAG)."""
  mismatches: list[Any] = []
  blocked = stub_partial = successes = owner_behind = 0
  success_schemas: set[str] = set()
  error_skips: list[Any] = []
  for i, case in enumerate(fixture.cases):
    name, body = case.args
    expected = _expected(case.result)
    try:
      ported, skipped = _zod_issues(name, body)
    except PortStub:
      blocked += 1
      continue
    if ported != expected and _sends_lagging(body):
      owner_behind += 1
      continue
    if expected["success"]:
      successes += 1
      success_schemas.add(name)
    error_skips += [(i, name, fn) for reason, fn in skipped if reason == "error"]
    if any(reason == "stub" for reason, _ in skipped) and ported != expected:
      stub_partial += 1
      if not (ported["success"] is False and expected["success"] is False and _subsequence(ported["issues"], expected["issues"])):
        mismatches.append((i, name, body[:200], expected, ported))
      continue
    if ported != expected:
      mismatches.append((i, name, body[:200], expected, ported))
  assert not mismatches[:5], f"{len(mismatches)} bodies differ"
  # A refinement that cannot read a partial object is a Python-only divergence (Zod's refinement ran to the end).
  assert not error_skips[:5]
  return {
    "blocked": blocked,
    "stub_partial": stub_partial,
    "successes": successes,
    "success_schemas": len(success_schemas),
    "owner_behind": owner_behind,
  }


def _zod_url_ok(value: str) -> bool:
  try:
    url().func(value)
  except Exception:
    return False
  return True


def test_js_trim_matches_string_trim(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/js_trim.expected.json.gz")
  assert len(fixture.cases) == 63_495
  assert_parity(js_trim, fixture)


def test_payment_link_https_check_matches_new_url(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/https_url.expected.json.gz")
  assert len(fixture.cases) == 6_124
  assert_parity(_is_https_url, fixture)


def test_zod_url_check_matches_node(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/zod_url.expected.json.gz")
  assert len(fixture.cases) == 6_124
  assert_parity(_zod_url_ok, fixture)


def test_every_object_schema_keeps_the_ts_key_order(parity_fixture) -> None:
  shapes = parity_fixture("platform/schema_shapes.expected.json.gz").cases[0].result
  assert len(shapes) == 235
  wrong = {}
  for name, keys in shapes.items():
    model = _schema(name)
    assert isinstance(model, type) and issubclass(model, BaseModel), name
    ported = [info.alias or field for field, info in model.model_fields.items()]
    if ported != keys:
      wrong[name] = (keys, ported)
  assert not wrong


def _owner_constants() -> dict[str, Any]:
  """The owner values the schemas build on, as the oracle's ownerConstants() lists them."""
  from api.agent import pending_operation_limits as pending_operations
  from api.bookkeeping import customer_receivable_lines, overpayment, payment_fee, payout_fee_lines, supplier_debt_lines
  from api.bookkeeping import voucher_line_vat_code as vat_code
  from api.bookkeeping import voucher_plausibility as plausibility
  from api.cash_accounts import card_ledger, nordea, swedbank
  from api.common import shared_types
  from api.companies import service as companies
  from api.customers import service as customers
  from api.dimensions import service as dimensions
  from api.documents import remove_items
  from api.expenses import expense_claim_vat, mileage_counter_accounts
  from api.invoices import line_quantity, pdf_parts, send_order
  from api.invoices import service as invoices
  from api.money import ORE_ROUNDING_ACCOUNT
  from api.reconciliation import limits
  from api.reports import behandlingshistorik_types, vat_declaration_checks
  from api.salary import employee_update_rules, extra_tax, fora_markup, recurring_lines
  from api.sie import article_import_types
  from api.supplier_invoices import purchase_categories
  from api.vat import service as vat

  return {
    "ENTITY_TYPES": list(companies.ENTITY_TYPES),
    "ACCOUNT_VAT_TREATMENTS": list(vat.ACCOUNT_VAT_TREATMENTS),
    "ACCOUNT_VAT_BOXES": list(vat.ACCOUNT_VAT_BOXES),
    "COUNTRY_CONSISTENCY_MESSAGES": vat.COUNTRY_CONSISTENCY_MESSAGES,
    # Compared as entries: its key order feeds API_VOUCHER_SOURCE_TYPES' message.
    "DIMENSION_RULE_POLICY": [list(entry) for entry in dimensions.DIMENSION_RULE_POLICY.items()],
    "DIMENSION_RULE_TYPES": list(dimensions.DIMENSION_RULE_TYPES),
    "MAX_INVOICE_EMAIL_COPY_RECIPIENTS": invoices.MAX_INVOICE_EMAIL_COPY_RECIPIENTS,
    "INVOICE_POSTING_ACCOUNT_REGEX": invoices.INVOICE_POSTING_ACCOUNT_REGEX,
    "INVOICE_VAT_TREATMENT_OVERRIDES": list(invoices.INVOICE_VAT_TREATMENT_OVERRIDES),
    "DEDUCTION_TYPES": list(invoices.DEDUCTION_TYPES),
    "HUS_DEDUCTION_TYPES": list(invoices.HUS_DEDUCTION_TYPES),
    "ARTICLE_HOUSEWORK_TYPE_VALUES": list(invoices.ARTICLE_HOUSEWORK_TYPE_VALUES),
    "DEDUCTION_LINE_ERRORS": invoices.DEDUCTION_LINE_ERRORS,
    "NON_IBAN_CURRENCIES": list(invoices.NON_IBAN_CURRENCIES),
    "PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE": invoices.PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE,
    "PERSONAL_NUMBER_INPUT_RE": customers.PERSONAL_NUMBER_INPUT_RE,
    "PURCHASE_CATEGORY_CODES": list(purchase_categories.PURCHASE_CATEGORY_CODES),
    "MILEAGE_COUNTER_ACCOUNTS": list(mileage_counter_accounts.MILEAGE_COUNTER_ACCOUNTS),
    "SWEDBANK_CORPORATE_PAY_ID_PATTERN": swedbank.SWEDBANK_CORPORATE_PAY_ID_PATTERN,
    "SWEDBANK_ISO1_AGREEMENT_PATTERN": swedbank.SWEDBANK_ISO1_AGREEMENT_PATTERN,
    "SWEDBANK_SIGNER_ID_PATTERN": swedbank.SWEDBANK_SIGNER_ID_PATTERN,
    "NORDEA_AGREEMENT_ID_PATTERN": nordea.NORDEA_AGREEMENT_ID_PATTERN,
    "NORDEA_SIGNER_ID_PATTERN": nordea.NORDEA_SIGNER_ID_PATTERN,
    "VAT_DECLARATION_CHECK_CODES": list(vat_declaration_checks.VAT_DECLARATION_CHECK_CODES),
    "BEHANDLINGSHISTORIK_CATEGORIES": list(behandlingshistorik_types.BEHANDLINGSHISTORIK_CATEGORIES),
    "PERSON_REJECTION_CATEGORIES": list(pending_operations.PERSON_REJECTION_CATEGORIES),
    "BULK_IDS_MAX": pending_operations.BULK_IDS_MAX,
    "SHARED_ACKNOWLEDGMENT_GROUPS": list(pending_operations.SHARED_ACKNOWLEDGMENT_GROUPS),
    "MAX_INBOX_ITEMS_PER_REMOVAL": remove_items.MAX_INBOX_ITEMS_PER_REMOVAL,
    "CARD_LEDGER_PATTERN": card_ledger.CARD_LEDGER_PATTERN,
    "CARD_LEDGER_RANGE_TEXT": card_ledger.CARD_LEDGER_RANGE_TEXT,
    "CASH_OR_CARD_LEDGER_PATTERN": card_ledger.CASH_OR_CARD_LEDGER_PATTERN,
    "CARD_ISSUERS": list(shared_types.CARD_ISSUERS),
    "CUSTOMER_ADVANCE_ACCOUNT": overpayment.CUSTOMER_ADVANCE_ACCOUNT,
    "PAYMENT_FEE_ACCOUNT": payment_fee.PAYMENT_FEE_ACCOUNT,
    "MAX_PAYOUT_FEES": payout_fee_lines.MAX_PAYOUT_FEES,
    "PAYOUT_FEE_DESCRIPTION_MAX": payout_fee_lines.PAYOUT_FEE_DESCRIPTION_MAX,
    "SUPPLIER_DEBT_DESCRIPTION_MAX": supplier_debt_lines.SUPPLIER_DEBT_DESCRIPTION_MAX,
    "CUSTOMER_RECEIVABLE_DESCRIPTION_MAX": customer_receivable_lines.CUSTOMER_RECEIVABLE_DESCRIPTION_MAX,
    "ORE_ROUNDING_ACCOUNT": ORE_ROUNDING_ACCOUNT,
    "VOUCHER_WARNING_CODES": list(plausibility.VOUCHER_WARNING_CODES),
    "INVOICE_COLOR_PATTERN": pdf_parts.INVOICE_COLOR_PATTERN,
    "INVOICE_FOOTER_TEXT_MAX_LENGTH": pdf_parts.INVOICE_FOOTER_TEXT_MAX_LENGTH,
    "INVOICE_HEADER_TEXT_MAX_LENGTH": pdf_parts.INVOICE_HEADER_TEXT_MAX_LENGTH,
    "FORA_FOK_ID_FORMAT": fora_markup.FORA_FOK_ID_FORMAT,
    "FORA_FOK_ID_PATTERN": fora_markup.FORA_FOK_ID_PATTERN,
    "EXTRA_TAX_AMOUNT_MAX": extra_tax.EXTRA_TAX_AMOUNT_MAX,
    "EXTRA_TAX_AMOUNT_RANGE": extra_tax.EXTRA_TAX_AMOUNT_RANGE,
    "EXTRA_TAX_PERCENTAGE_RANGE": extra_tax.EXTRA_TAX_PERCENTAGE_RANGE,
    "VACATION_DAYS_MINIMUM": employee_update_rules.VACATION_DAYS_MINIMUM,
    "RECURRING_LINE_ITEM_TYPES": list(recurring_lines.RECURRING_LINE_ITEM_TYPES),
    "EXPENSE_CLAIM_REVERSE_CHARGE_KINDS": list(expense_claim_vat.EXPENSE_CLAIM_REVERSE_CHARGE_KINDS),
    "VOUCHER_LINE_VAT_KINDS": list(vat_code.VOUCHER_LINE_VAT_KINDS),
    # The fixture reads numbers as Decimal (the shortest digits of the double).
    "VOUCHER_LINE_VAT_RATES": [from_double(rate) for rate in vat_code.VOUCHER_LINE_VAT_RATES],
    "MAX_BANK_ROW_SPLIT": limits.MAX_BANK_ROW_SPLIT,
    "SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS": list(shared_types.SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS),
    "ARTICLE_MATCH_MAX_ROWS": article_import_types.ARTICLE_MATCH_MAX_ROWS,
    "LINE_QUANTITY_MESSAGES": dict(line_quantity.LINE_QUANTITY_MESSAGES),
    "SEND_ORDER_WAYS": list(send_order.SEND_ORDER_WAYS),
  }


# Owner values whose owner port is still at b0b481b9d (_OWNER_LAG): each is required to match once its delta closes.
_OWNER_CONSTANT_LAG = {
  "ENTITY_TYPES": "src/lib/company/entity-type.ts",
  "DIMENSION_RULE_POLICY": "src/lib/bookkeeping/dimension-rule-policy.ts",
  "INVOICE_VAT_TREATMENT_OVERRIDES": "src/lib/invoices/invoice-vat-override.ts",
}


def test_owner_constants_cover_the_oracle(parity_fixture) -> None:
  expected = parity_fixture("platform/owner_constants.expected.json.gz").cases[0].result
  assert sorted(_owner_constants()) == sorted(expected)


@pytest.mark.parametrize(
  "name",
  [
    pytest.param(name, marks=[behind_pin("files", _OWNER_CONSTANT_LAG[name], f"{name} at the pin")] if name in _OWNER_CONSTANT_LAG else [])
    for name in _owner_constants()
  ],
)
def test_owner_constant_matches_the_ts(name: str, parity_fixture) -> None:
  expected = parity_fixture("platform/owner_constants.expected.json.gz").cases[0].result
  assert _owner_constants()[name] == expected[name]


@pytest.mark.xfail(strict=True, reason=STALE_PIN)
def test_safe_parse_matches_zod_issue_for_issue(parity_fixture) -> None:
  fixture = parity_fixture("platform/schema_issues.expected.json.gz")
  assert len(fixture.cases) == 5_010
  counts = _compare(fixture)
  assert counts["blocked"] <= _STUB_BLOCKED_MAX
  assert counts["stub_partial"] <= _STUB_PARTIAL_MAX


def test_safe_parse_matches_zod_on_near_valid_bodies(parity_fixture) -> None:
  """Bodies one value away from one Zod accepts (nearValid in schemas_oracle.ts): every leaf at the edges of the
  checks (2**53 and past it, 1e21, -1e300, a fraction, '', '  ', 'x x x ', an impossible date, null, absent)."""
  fixture = parity_fixture("platform/schema_near_valid.expected.json.gz")
  assert len(fixture.cases) == 9_594
  counts = _compare(fixture)
  # The success path stays pinned: accepted bodies the port compared, over most schemas (the rest reach a stub).
  assert counts["successes"] >= _NEAR_VALID_SUCCESSES_MIN
  assert counts["success_schemas"] >= _NEAR_VALID_SUCCESS_SCHEMAS_MIN
  assert counts["blocked"] <= _NEAR_VALID_STUB_BLOCKED_MAX
  assert counts["stub_partial"] <= _NEAR_VALID_STUB_PARTIAL_MAX
