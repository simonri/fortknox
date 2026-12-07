"""Port of src/lib/errors/__tests__/refusal.test.ts: refusals for the doors that report failures by raising (coded,
field and service refusals), and the Swedish reasons rendered from Zod issues."""

import re
from typing import Annotated, Any, Literal

import pytest
from api.common import refusal
from api.common.errors import get_structured_error
from api.common.refusal import FieldIssue, coded_refusal, field_validation_error, service_refusal, zod_error_field_issues, zod_field_issues
from api.common.structured_errors import get_error_entry
from api.common.zod import RefineCtx, ZInt, ZNumber, ZodModel, ZString, gt, gte, lte, max_len, min_len, regex, safe_parse, zod_refine
from api.common.zod import email as email_format
from api.tests.platform.errors_at_pin import at_pin, pin_value


def entry(code: str) -> Any:
  found = get_error_entry(code)
  assert found is not None
  return found


class TestCodedRefusal:
  def test_keeps_the_code_takes_message_en_from_the_raised_text_and_message_sv_from_the_registry(self) -> None:
    s = get_structured_error(coded_refusal("SALARY_RUN_NOT_FOUND", "Salary run not found: no run with id run-x in this company."))
    assert s.code == "SALARY_RUN_NOT_FOUND"
    assert s.message_sv == "Lönekörningen kunde inte hittas."
    assert s.message_en == "Salary run not found: no run with id run-x in this company."
    assert s.retryable is False

  def test_lets_a_hint_from_the_raise_site_win_over_the_registry_remediation(self) -> None:
    s = get_structured_error(
      coded_refusal(
        "SALARY_RUN_NOT_FOUND",
        "No salary run for 2026-02 in this company.",
        {"description": "Create it.", "tool": "gnubok_create_salary_run", "args": {"period_year": 2026, "period_month": 2}},
      )
    )
    assert s.remediation == {"description": "Create it.", "tool": "gnubok_create_salary_run", "args": {"period_year": 2026, "period_month": 2}}


class TestFieldValidationError:
  issues = [FieldIssue(field=f"f{i}", en=f"bad {i}", sv=f"Fel {i}.") for i in range(5)]

  def test_is_a_non_retryable_validation_error_naming_the_fields_in_both_languages(self) -> None:
    s = get_structured_error(field_validation_error("Invalid employee", self.issues[:1]))
    assert (s.code, s.message_en, s.message_sv, s.retryable) == ("VALIDATION_ERROR", "Invalid employee: f0: bad 0", "f0: Fel 0.", False)

  def test_spells_out_three_issues_and_counts_the_rest(self) -> None:
    s = get_structured_error(field_validation_error("Invalid employee", self.issues))
    assert s.message_en == "Invalid employee: f0: bad 0; f1: bad 1; f2: bad 2 (+2 more)"
    assert s.message_sv == "f0: Fel 0. f1: Fel 1. f2: Fel 2. (+2 till)"


@at_pin("badArgument (refusal.ts at the pin)")
class TestBadArgument:
  def test_keeps_the_english_sentence_verbatim_and_names_the_field_in_swedish(self) -> None:
    bad_argument = pin_value(refusal, "bad_argument")
    structured = get_structured_error(bad_argument("invoice_id", "invoice_id is required"))
    assert (structured.code, structured.message_en, structured.message_sv, structured.retryable) == (
      "VALIDATION_ERROR",
      "invoice_id is required",
      "invoice_id: Obligatoriskt fält saknas.",
      False,
    )

  def test_says_a_wrong_value_is_wrong_keeps_a_swedish_sentence_and_takes_an_explicit_reason(self) -> None:
    bad_argument = pin_value(refusal, "bad_argument")
    assert get_structured_error(bad_argument("limit", "limit must be a positive integer")).message_sv == "limit: Ogiltigt värde."
    assert (
      get_structured_error(bad_argument("filters", "Ange minst ett filter: en företagsbred omtaggning måste avgränsas.")).message_sv
      == "filters: Ange minst ett filter: en företagsbred omtaggning måste avgränsas."
    )
    assert (
      get_structured_error(bad_argument("batch_id", "Pass either operation_id or batch_id, not both", "Ange inte båda.")).message_sv
      == "batch_id: Ange inte båda."
    )


class Nested(ZodModel):
  year: ZNumber


class Schema(ZodModel):
  days: Annotated[ZInt, gte(25), lte(40)]
  rate: Annotated[ZNumber, gt(0)]
  name: Annotated[ZString, min_len(1), max_len(5)]
  rows: Annotated[list[ZString], min_len(1)]
  kind: Literal["monthly", "hourly"]
  email: Annotated[ZString, email_format()]
  start: Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$", "Expected YYYY-MM-DD")]
  pnr: Annotated[ZString, regex(r"^\d{12}$", "Personnummer måste vara 12 siffror (ÅÅÅÅMMDDNNNN)")]
  nested: Nested

  @zod_refine
  def _refine(self) -> "Schema":
    ctx = RefineCtx()
    if self.days == 30:
      ctx.add("Trettio dagar är inte tillåtet här", ["days"])
    ctx.done()
    return self


VALID: dict[str, Any] = {
  "days": 25,
  "rate": 1,
  "name": "Anna",
  "rows": ["a"],
  "kind": "monthly",
  "email": "a@b.se",
  "start": "2026-01-01",
  "pnr": "190001010000",
  "nested": {"year": 2026},
}


def with_(**changes: Any) -> dict[str, Any]:
  """{...valid, ...changes}; a change to MISSING drops the key (JS `undefined`)."""
  out = {**VALID, **changes}
  return {k: v for k, v in out.items() if v is not MISSING}


MISSING: Any = object()


def reasons(data: dict[str, Any]) -> dict[str, str]:
  parsed = safe_parse(Schema, data)
  assert not parsed.success, "expected a failure"
  assert parsed.error is not None
  return {issue.field: issue.sv for issue in zod_field_issues(parsed.error, data)}


class TestZodFieldIssues:
  def test_renders_bounds_in_swedish(self) -> None:
    assert reasons(with_(days=20, rate=0, name="Annabel", rows=[])) == {
      "days": "Måste vara minst 25.",
      "rate": "Måste vara större än 0.",
      "name": "Högst 5 tecken.",
      "rows": "Minst en rad.",
    }
    assert reasons(with_(days=41, name="")) == {"days": "Får vara högst 40.", "name": "Får inte vara tomt."}

  def test_tells_a_missing_field_from_a_wrong_type_and_from_null(self) -> None:
    got = reasons(with_(days=MISSING, rate="x", name=None, nested={}))
    assert {k: got[k] for k in ("days", "rate", "name", "nested.year")} == {
      "days": "Obligatoriskt fält saknas.",
      "rate": "Fel typ: ska vara ett tal.",
      "name": "Fältet kan inte tömmas (null är inte tillåtet).",
      "nested.year": "Obligatoriskt fält saknas.",
    }
    assert reasons(with_(days=25.5))["days"] == "Fel typ: ska vara ett heltal."

  def test_renders_enum_email_and_the_shared_iso_date_message_and_keeps_the_schemas_own_swedish(self) -> None:
    got = reasons(with_(kind="weekly", email="nope", start="01/01/2026", pnr="123"))
    assert {k: got[k] for k in ("kind", "email", "start", "pnr")} == {
      "kind": "Måste vara ett av: monthly, hourly.",
      "email": "Ogiltig e-postadress.",
      "start": "Ogiltigt datumformat (YYYY-MM-DD)",
      "pnr": "Personnummer måste vara 12 siffror (ÅÅÅÅMMDDNNNN)",
    }
    assert reasons(with_(days=30))["days"] == "Trettio dagar är inte tillåtet här"

  def test_keeps_zods_own_english_for_message_en(self) -> None:
    data = with_(days=20)
    parsed = safe_parse(Schema, data)
    assert parsed.error is not None
    first = zod_field_issues(parsed.error, data)[0]
    assert first.field == "days"
    assert re.search(r">=25", first.en)

  def test_without_the_input_gives_the_same_reasons_read_from_what_zod_says_it_received(self) -> None:
    data = with_(days=MISSING, rate="x", name=None, nested={}, kind="weekly")
    parsed = safe_parse(Schema, data)
    assert parsed.error is not None
    assert zod_error_field_issues(parsed.error) == zod_field_issues(parsed.error, data)


class TestServiceRefusal:
  def test_keeps_a_service_code_and_names_the_run_status_it_saw(self) -> None:
    s = get_structured_error(service_refusal("Cannot update payslip line", {"code": "SALARY_RUN_LINE_NOT_DRAFT", "details": {"current_status": "booked"}}))
    assert s.code == "SALARY_RUN_LINE_NOT_DRAFT"
    assert s.message_en == f"Cannot update payslip line: SALARY_RUN_LINE_NOT_DRAFT. {entry('SALARY_RUN_LINE_NOT_DRAFT').message_en} Current status: booked."
    assert s.message_sv == entry("SALARY_RUN_LINE_NOT_DRAFT").message_sv
    assert s.retryable is False

  def test_turns_a_validation_error_on_a_named_field_into_a_field_refusal(self) -> None:
    s = get_structured_error(
      service_refusal(
        "Cannot update payslip line",
        {"code": "VALIDATION_ERROR", "details": {"field": "vacation_category", "message": "Semesterkategori gäller bara semesterrader."}},
      )
    )
    assert s.code == "VALIDATION_ERROR"
    assert s.message_en == "Cannot update payslip line: vacation_category: Semesterkategori gäller bara semesterrader."
    assert s.message_sv == "vacation_category: Semesterkategori gäller bara semesterrader."

  def test_carries_the_database_message_so_a_timeout_behind_internal_error_stays_retryable(self) -> None:
    s = get_structured_error(
      service_refusal("Cannot update payslip line", {"code": "INTERNAL_ERROR", "details": {"message": "canceling statement due to statement timeout"}})
    )
    assert s.code == "INTERNAL_ERROR"
    assert s.retryable is True


@pytest.fixture(autouse=True)
def _schema_is_valid_as_a_whole() -> None:
  assert safe_parse(Schema, VALID).success
