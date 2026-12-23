"""Port of src/lib/api/__tests__/validate.test.ts (validate_body / validate_query of api.common.validate)."""

import json
from typing import Annotated, Any
from urllib.parse import urlencode

import pytest
from api.common.error_messages import get_error_message
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, TypeMessage, ZCoerceInt, ZInt, ZNumber, ZodModel, ZString, gt, gte, lte, max_len, min_len, regex, safe_parse, uuid, zod_output
from api.common.zod import email as email_format
from starlette.datastructures import QueryParams
from starlette.requests import Request


def json_request(body: Any = None, *, raw: bytes | None = None) -> Request:
  payload = raw if raw is not None else json.dumps(body).encode()

  async def receive() -> dict[str, Any]:
    return {"type": "http.request", "body": payload, "more_body": False}

  return Request({"type": "http", "method": "POST", "path": "/api/test", "headers": [(b"content-type", b"application/json")], "query_string": b""}, receive)


def malformed_request() -> Request:
  return json_request(raw=b"not valid json {{{")


def query(params: dict[str, str]) -> QueryParams:
  return QueryParams(urlencode(params))


class TestSchema(ZodModel):
  __test__ = False

  name: Annotated[ZString, min_len(1)]
  age: Annotated[ZInt, gt(0)]
  email: Annotated[ZString, email_format()] = OMIT


class QuerySchema(ZodModel):
  page: Annotated[ZCoerceInt, gt(0)] = 1
  limit: Annotated[ZCoerceInt, gte(1), lte(100)] = 50


async def refused_body(request: Request, schema: Any) -> tuple[int, dict[str, Any]]:
  with pytest.raises(ValidationFailed) as failed:
    await validate_body(request, schema)
  return failed.value.response.status_code, json.loads(bytes(failed.value.response.body))


def refused_query(params: dict[str, str], schema: Any) -> int:
  with pytest.raises(ValidationFailed) as failed:
    validate_query(query(params), schema)
  return failed.value.response.status_code


class TestValidateBody:
  @pytest.mark.asyncio
  async def test_returns_success_with_parsed_data_on_valid_input(self) -> None:
    data = await validate_body(json_request({"name": "Alice", "age": 30}), TestSchema)
    assert zod_output(data) == {"name": "Alice", "age": 30}

  @pytest.mark.asyncio
  async def test_returns_success_with_optional_fields(self) -> None:
    data = await validate_body(json_request({"name": "Bob", "age": 25, "email": "bob@test.com"}), TestSchema)
    assert data.email == "bob@test.com"

  @pytest.mark.asyncio
  async def test_returns_failure_response_on_invalid_body(self) -> None:
    status, body = await refused_body(json_request({"name": "", "age": -5}), TestSchema)
    assert status == 400
    # `error` carries the actionable field message (not the old constant 'Validation failed').
    assert body["error"] != "Validation failed"
    assert body["error"].startswith("Valideringsfel: ")
    # A field a person knows by name is named so ('name' is Namn); one without a label keeps its key. The reasons
    # are Swedish.
    assert "Namn: Får inte vara tomt." in body["error"]
    assert "age" in body["error"]
    assert "Too small" not in body["error"]
    assert "expected" not in body["error"]
    assert body["type"] == "validation_error"
    assert isinstance(body["errors"], list)
    assert len(body["errors"]) > 0

  @pytest.mark.asyncio
  async def test_summarizes_at_most_three_issues_and_counts_the_rest(self) -> None:
    class WideSchema(ZodModel):
      a: ZString
      b: ZString
      c: ZString
      d: ZString
      e: ZString

    _, body = await refused_body(json_request({}), WideSchema)
    assert len(body["errors"]) == 5
    assert "(+2 till)" in body["error"]
    assert "d:" not in body["error"]
    assert "e:" not in body["error"]

  @pytest.mark.asyncio
  async def test_surfaces_the_actionable_swedish_sentence_to_a_client_that_reads_only_body_error(self) -> None:
    class SwedishSchema(ZodModel):
      period_start: Annotated[ZString, TypeMessage("Ange periodens startdatum")]

    _, body = await refused_body(json_request({}), SwedishSchema)
    assert body["error"] == "Valideringsfel: Startdatum: Ange periodens startdatum."
    assert body["errors"][0]["message"] == "Ange periodens startdatum"

    # The failing UI path: pages forward `body.error` (a string) into getErrorMessage.
    shown = get_error_message(body["error"], status_code=400)
    assert shown == body["error"]
    assert "Ange periodens startdatum" in shown
    assert shown != "Något gick fel. Försök igen."
    # Clients that forward the whole body keep the errors[] path.
    assert "Ange periodens startdatum" in get_error_message(body, status_code=400)

  @pytest.mark.asyncio
  async def test_names_a_row_field_by_its_row_and_words_query_refusals_in_swedish_too(self) -> None:
    class Row(ZodModel):
      quantity: Annotated[ZNumber, gt(0)]

    class ItemsSchema(ZodModel):
      items: Annotated[list[Row], min_len(1)]

    _, body = await refused_body(json_request({"items": [{"quantity": 1}, {"quantity": 0}]}), ItemsSchema)
    assert body["error"] == "Valideringsfel: Antal (rad 2): Måste vara större än 0."
    # The machine-readable detail keeps the path and Zod's own message.
    assert body["errors"][0]["field"] == "items.1.quantity"
    assert body["errors"][0]["code"] == "too_small"

    class DueQuery(ZodModel):
      due_date: Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$")]

    with pytest.raises(ValidationFailed) as failed:
      validate_query(query({"due_date": "igår"}), DueQuery)
    out = json.loads(bytes(failed.value.response.body))
    assert out["error"] == "Valideringsfel: Förfallodatum: Ogiltigt format."
    assert get_error_message(out, status_code=400) == out["error"]

  @pytest.mark.asyncio
  async def test_keeps_the_machine_readable_discriminator_and_per_field_detail_intact(self) -> None:
    _, body = await refused_body(json_request({"name": "", "age": -5}), TestSchema)
    assert body["type"] == "validation_error"
    for issue in body["errors"]:
      assert isinstance(issue["field"], str)
      assert isinstance(issue["message"], str)
      assert isinstance(issue["code"], str)
    by_field = {e["field"]: e["code"] for e in body["errors"]}
    assert by_field["name"] == "too_small"
    assert by_field["age"] == "too_small"

  @pytest.mark.asyncio
  async def test_returns_field_paths_in_error_details(self) -> None:
    _, body = await refused_body(json_request({"name": "Alice", "age": "not-a-number"}), TestSchema)
    age_error = next(e for e in body["errors"] if e["field"] == "age")
    assert age_error["code"]

  @pytest.mark.asyncio
  async def test_returns_error_for_malformed_json(self) -> None:
    status, body = await refused_body(malformed_request(), TestSchema)
    assert status == 400
    assert body["error"] == "Invalid JSON in request body"
    assert body["type"] == "validation_error"

  @pytest.mark.asyncio
  @pytest.mark.parametrize("raw", [b'{"name": "A", "age": NaN}', b'{"age": Infinity}', b'{"age": -Infinity}', b"NaN"])
  async def test_refuses_the_non_json_number_constants_as_json_parse_does(self, raw: bytes) -> None:
    status, body = await refused_body(json_request(raw=raw), TestSchema)
    assert status == 400
    assert body == {"error": "Invalid JSON in request body", "type": "validation_error"}

  @pytest.mark.asyncio
  async def test_refuses_a_body_nested_deeper_than_the_parser_recurses_with_400_not_500(self) -> None:
    status, body = await refused_body(json_request(raw=b"[" * 100_000 + b"]" * 100_000), TestSchema)
    assert status == 400
    assert body == {"error": "Invalid JSON in request body", "type": "validation_error"}

  @pytest.mark.asyncio
  async def test_reports_all_validation_errors_not_just_the_first(self) -> None:
    _, body = await refused_body(json_request({}), TestSchema)
    assert len(body["errors"]) >= 2

  @pytest.mark.asyncio
  async def test_strips_unknown_fields(self) -> None:
    data = await validate_body(json_request({"name": "Alice", "age": 30, "secret": "hidden"}), TestSchema)
    assert "secret" not in zod_output(data)
    assert not hasattr(data, "secret")

  @pytest.mark.asyncio
  async def test_rejects_invalid_email_format(self) -> None:
    status, _ = await refused_body(json_request({"name": "Alice", "age": 30, "email": "not-email"}), TestSchema)
    assert status == 400


class TestValidateQuery:
  def test_returns_success_with_parsed_query_params(self) -> None:
    data = validate_query(query({"page": "3", "limit": "25"}), QuerySchema)
    assert (data.page, data.limit) == (3, 25)

  def test_applies_defaults_for_missing_params(self) -> None:
    data = validate_query(query({}), QuerySchema)
    assert (data.page, data.limit) == (1, 50)

  def test_coerces_string_values_to_numbers(self) -> None:
    assert isinstance(validate_query(query({"page": "10"}), QuerySchema).page, int)

  def test_returns_failure_for_invalid_query_params(self) -> None:
    assert refused_query({"page": "0", "limit": "200"}, QuerySchema) == 400

  def test_includes_error_details_in_response(self) -> None:
    assert refused_query({"limit": "abc"}, QuerySchema) == 400


class InvoiceItem(ZodModel):
  description: Annotated[ZString, min_len(1)]
  amount: Annotated[ZNumber, gt(0)]


class InvoiceSchema(ZodModel):
  customer_id: Annotated[ZString, uuid()]
  invoice_date: Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$")]
  items: Annotated[list[InvoiceItem], min_len(1)]


class TestValidateBodyWithDomainSchemas:
  @pytest.mark.asyncio
  async def test_validates_a_well_formed_invoice_request(self) -> None:
    body = {"customer_id": "550e8400-e29b-41d4-a716-446655440000", "invoice_date": "2025-03-15", "items": [{"description": "Service", "amount": 1000}]}
    assert await validate_body(json_request(body), InvoiceSchema)

  @pytest.mark.asyncio
  async def test_catches_nested_array_validation_errors(self) -> None:
    body = {"customer_id": "550e8400-e29b-41d4-a716-446655440000", "invoice_date": "2025-03-15", "items": [{"description": "", "amount": -1}]}
    _, out = await refused_body(json_request(body), InvoiceSchema)
    assert len(out["errors"]) >= 2
    assert any("items" in e["field"] for e in out["errors"])


class CappedItem(ZodModel):
  n: Annotated[ZNumber, gt(0)]


class CappedSchema(ZodModel):
  note: Annotated[ZString, max_len(2)] = ""
  rows: Annotated[list[CappedItem], min_len(1), max_len(2)]


class TestZod467Sizes:
  """What changed between Accounted's zod 4.4.3 and 4.6.7; the expected issues are zod 4.6.7's own output."""

  @staticmethod
  def issues(body: dict[str, Any]) -> list[tuple[str, str]]:
    parsed = safe_parse(CappedSchema, body)
    return [] if parsed.error is None else [(i.code, ".".join(map(str, i.path))) for i in parsed.error.issues]

  def test_a_string_is_measured_in_code_points(self) -> None:
    assert self.issues({"note": "😀😀", "rows": [{"n": 1}]}) == []
    assert self.issues({"note": "😀😀😀", "rows": [{"n": 1}]}) == [("too_big", "note")]

  def test_an_array_over_its_bound_reports_only_that(self) -> None:
    assert self.issues({"rows": [{"n": -1}, {"n": "x"}, {"n": 1}]}) == [("too_big", "rows")]

  def test_an_array_within_its_bound_reports_its_items(self) -> None:
    assert self.issues({"rows": [{"n": -1}, {"n": 1}]}) == [("too_small", "rows.0.n")]
