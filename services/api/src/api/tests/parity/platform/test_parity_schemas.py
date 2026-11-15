"""lib/api/schemas.ts against Node (fixtures from docs/port/tools/parity/record_platform_schemas.py, zod 4.4.3):
String#trim, the payment-link https check and Zod's url check (WHATWG URL parsing), the key order of every object
schema, the owner-module constants the schemas are typed on, and safeParse of ~4000 request bodies (success, the
parsed data as JSON text, and every issue's code, path and message, in order)."""

import importlib
import pkgutil
from typing import Any

import api.common.api_schemas as api_schemas
from api.common.api_schemas.invoices import _is_https_url
from api.common.js_json import js_stringify, json_parse
from api.common.port_stub import PortStub
from api.common.zod import js_trim, safe_parse, url, zod_output
from pydantic import BaseModel

_MODULES = [importlib.import_module(f"api.common.api_schemas.{m.name}") for m in pkgutil.iter_modules(api_schemas.__path__)]

# Bodies whose validation reaches another module's PortStub (a transform or refinement of a body that passes its
# fields). Each one parses exactly once its owner ports the stub; the bound only ever goes down.
_STUB_BLOCKED_MAX = 62


def _schema(name: str) -> Any:
  for module in _MODULES:
    if hasattr(module, name):
      return getattr(module, name)
  raise KeyError(name)


def _zod_issues(name: str, body: str) -> dict[str, Any]:
  result = safe_parse(_schema(name), json_parse(body))
  if result.success:
    return {"success": True, "data": js_stringify(zod_output(result.data)), "issues": []}
  assert result.error is not None
  issues = [{"code": i.code, "path": list(i.path), "message": i.message} for i in result.error.issues]
  return {"success": False, "data": None, "issues": issues}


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
  assert len(shapes) == 190
  wrong = {}
  for name, keys in shapes.items():
    model = _schema(name)
    assert isinstance(model, type) and issubclass(model, BaseModel), name
    ported = [info.alias or field for field, info in model.model_fields.items()]
    if ported != keys:
      wrong[name] = (keys, ported)
  assert not wrong


def test_owner_constants_match_the_ts(parity_fixture) -> None:
  from api.companies import service as companies
  from api.customers import service as customers
  from api.dimensions import service as dimensions
  from api.invoices import service as invoices
  from api.vat import service as vat

  expected = parity_fixture("platform/owner_constants.expected.json.gz").cases[0].result
  ported = {
    "ENTITY_TYPES": list(companies.ENTITY_TYPES),
    "ACCOUNT_VAT_TREATMENTS": list(vat.ACCOUNT_VAT_TREATMENTS),
    "ACCOUNT_VAT_BOXES": list(vat.ACCOUNT_VAT_BOXES),
    "COUNTRY_CONSISTENCY_MESSAGES": vat.COUNTRY_CONSISTENCY_MESSAGES,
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
  }
  # DIMENSION_RULE_POLICY is compared as entries: its key order feeds API_VOUCHER_SOURCE_TYPES' message.
  assert ported == expected


def test_safe_parse_matches_zod_issue_for_issue(parity_fixture) -> None:
  fixture = parity_fixture("platform/schema_issues.expected.json.gz")
  assert len(fixture.cases) == 4_033
  mismatches = []
  blocked = 0
  for i, case in enumerate(fixture.cases):
    name, body = case.args
    try:
      ported = _zod_issues(name, body)
    except PortStub:
      blocked += 1
      continue
    if ported != case.result:
      mismatches.append((i, name, body[:200], case.result, ported))
  assert not mismatches[:5], f"{len(mismatches)} bodies differ"
  assert blocked <= _STUB_BLOCKED_MAX
