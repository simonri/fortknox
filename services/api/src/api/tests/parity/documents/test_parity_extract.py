"""Parity pins of documents.api.02 (recorded by docs/port/tools/parity/record_documents.py, extract_main):

- extract/schemas.ts's SCHEMAS table, and what each schema derives (jsonSchemaFor, fieldKinds, primaryFields,
  eager.ts's eagerFields and eagerSchema), through documents_oracle.ts#schemaViews; arkiv's FIELD_PREDICATES, the
  value stub eager.ts reads (RULINGS 1);
- extract.ts's buildExtractSystem for every schema, buildExtractPrompt and selectPages;
- fields.ts's normalizers, the Luhn check and valuesAgree;
- locate.ts's locateQuote, merge.ts's mergeReadings with runChecks, store.ts's auditSample;
- inbox-item-actions.ts's mergeInboxItemFields and UpdateInboxItemFieldsSchema (code, path and message of each issue).

The recorded args come back with Decimal numbers (parse_float=Decimal). A model's answer and a request body reach the
port through json.loads, as floats: the schema parse takes them as floats, as JSON.parse handed Zod a double.
"""

from decimal import Decimal
from typing import Any

from api.arkiv import service as arkiv
from api.common.zod import safe_parse, zod_output
from api.documents.classify.classify import CompanyIdentity
from api.documents.extract.eager import eager_fields, eager_schema
from api.documents.extract.extract import build_extract_prompt, build_extract_system, select_pages
from api.documents.extract.fields import is_valid_org_number, normalize_amount, normalize_date, normalize_org_number, normalize_value, values_agree
from api.documents.extract.locate import locate_quote
from api.documents.extract.merge import merge_readings, run_checks
from api.documents.extract.schemas import SCHEMAS, field_kinds, json_schema_for, primary_fields, schema_for_type
from api.documents.extract.store import audit_sample
from api.documents.inbox_item_actions import UpdateInboxItemFieldsSchema, merge_inbox_item_fields
from api.tests.parity.conftest import parity_diff


def _json_floats(value: Any) -> Any:
  """What json.loads would have made of the recorded value: floats where the recording kept Decimal digits."""
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, list):
    return [_json_floats(v) for v in value]
  if isinstance(value, dict):
    return {k: _json_floats(v) for k, v in value.items()}
  return value


def test_the_schema_table_is_the_ts_value(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("documents/extract_schemas.expected.json.gz")
  assert_parity(lambda: SCHEMAS, fixture)


def test_the_field_predicates_value_stub_is_the_ts_value(parity_fixture, assert_parity) -> None:
  assert_parity(lambda: arkiv.FIELD_PREDICATES, parity_fixture("documents/field_predicates.expected.json.gz"))


def test_what_each_schema_derives_matches_the_ts(parity_fixture) -> None:
  """jsonSchemaFor, fieldKinds and eagerSchema exactly; primaryFields and eagerFields as sets (a JS Set's order is
  its insertion order, which no reader depends on)."""
  fixture = parity_fixture("documents/extract_schema_views.expected.json.gz")
  failures = []
  for case in fixture.cases:
    definition = schema_for_type(case.args[0])
    actual = {
      "schemaType": definition["schemaType"],
      "jsonSchema": json_schema_for(definition),
      "fieldKinds": field_kinds(definition),
      "primary": sorted(primary_fields(definition)),
      "eager": sorted(eager_fields(definition["schemaType"])),
      "eagerSchema": eager_schema(definition),
    }
    expected = {**case.result, "primary": sorted(case.result["primary"]), "eager": sorted(case.result["eager"])}
    failures += [f"{case.args!r}: {d}" for d in parity_diff(actual, expected)]
  assert failures == []


def test_the_extract_system_prompt_matches_the_ts_byte_for_byte(parity_fixture, assert_parity) -> None:
  def system(schema_type: str, company: dict[str, Any]) -> str:
    return build_extract_system(schema_for_type(schema_type), CompanyIdentity(name=company["name"], org_number=company["orgNumber"]))

  assert_parity(system, parity_fixture("documents/extract_system.expected.json.gz"))


def test_the_extract_prompt_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_extract_prompt, parity_fixture("documents/extract_prompt.expected.json.gz"))


def test_select_pages_matches_the_ts(parity_fixture, assert_parity) -> None:
  def pages(items: list[dict[str, Any]], schema_type: str) -> list[dict[str, Any]]:
    return [{"pageNo": p["pageNo"], "text": p["text"]} for p in select_pages(items, schema_for_type(schema_type))]  # type: ignore[arg-type]

  assert_parity(pages, parity_fixture("documents/extract_select_pages.expected.json.gz"))


def test_normalize_amount_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(normalize_amount, parity_fixture("documents/extract_normalize_amount.expected.json.gz"))


def test_normalize_date_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(normalize_date, parity_fixture("documents/extract_normalize_date.expected.json.gz"))


def test_normalize_org_number_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(normalize_org_number, parity_fixture("documents/extract_normalize_org_number.expected.json.gz"))


def test_the_luhn_check_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(is_valid_org_number, parity_fixture("documents/extract_is_valid_org_number.expected.json.gz"))


def test_normalize_value_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(normalize_value, parity_fixture("documents/extract_normalize_value.expected.json.gz"))


def test_values_agree_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(values_agree, parity_fixture("documents/extract_values_agree.expected.json.gz"))


def test_locate_quote_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(locate_quote, parity_fixture("documents/extract_locate_quote.expected.json.gz"))


def test_merge_readings_and_its_checks_match_the_ts(parity_fixture, assert_parity) -> None:
  def merge(schema_type: str, a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    definition = schema_for_type(schema_type)
    out = merge_readings(definition, a, b)
    return {"payload": out.payload, "checks": out.checks, "reviewFields": out.review_fields, "rechecked": run_checks(definition, out.payload)}

  assert_parity(merge, parity_fixture("documents/extract_merge.expected.json.gz"))


def test_audit_sample_matches_the_ts(parity_fixture, assert_parity) -> None:
  def audit(document_id: str, schema_type: str, review_fields: list[str], *one_in: int) -> str | None:
    return audit_sample(document_id, schema_for_type(schema_type), review_fields, *one_in)

  assert_parity(audit, parity_fixture("documents/extract_audit_sample.expected.json.gz"))


def test_merge_inbox_item_fields_matches_the_ts(parity_fixture, assert_parity) -> None:
  assert_parity(merge_inbox_item_fields, parity_fixture("documents/inbox_merge_fields.expected.json.gz"))


def test_the_inbox_fields_schema_parses_as_zod_did(parity_fixture, assert_parity) -> None:
  def parse(body: Any) -> dict[str, Any]:
    out = safe_parse(UpdateInboxItemFieldsSchema, _json_floats(body))
    if out.success:
      return {"success": True, "data": zod_output(out.data)}
    assert out.error is not None
    return {"success": False, "issues": [{"code": i.code, "path": i.path, "message": i.message} for i in out.error.issues]}

  assert_parity(parse, parity_fixture("documents/inbox_fields_parse.expected.json.gz"))
