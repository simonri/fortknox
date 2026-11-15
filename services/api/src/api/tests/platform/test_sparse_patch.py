"""Port of src/lib/api/__tests__/sparse-patch.test.ts.

The Zod schemas become ZodModel classes: `.partial()` is a second class whose fields default to OMIT (absent stays
absent, an explicit null is still refused), `.default(x)` a field default.
"""

import json
from typing import Annotated, Any

import pytest
from api.common.sparse_patch import is_patch_document, sparse_patch, sparse_patch_body
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZBool, ZInt, ZNumber, ZodModel, ZString, min_len, parse, zod_issue, zod_output
from pydantic import AfterValidator, Field, model_validator
from starlette.requests import Request


class Meta(ZodModel):
  source: ZString = "manual"


# Mirrors the real hazard shape: a create schema carrying .default() flags, turned into a patch schema with .partial().
class CreateLine(ZodModel):
  description: Annotated[ZString, min_len(1)]
  amount: ZNumber
  quantity: ZNumber = OMIT
  is_taxable: ZBool = True
  is_net_deduction: ZBool = False
  sort_order: ZInt = 0
  account_number: ZString | None = None
  tags: list[ZString] = Field(default_factory=list)
  meta: Meta = Field(default_factory=Meta)


class UpdateLine(ZodModel):
  """CreateLine.partial(): every key optional, the defaults kept."""

  description: Annotated[ZString, min_len(1)] = OMIT
  amount: ZNumber = OMIT
  quantity: ZNumber = OMIT
  is_taxable: ZBool = True
  is_net_deduction: ZBool = False
  sort_order: ZInt = 0
  account_number: ZString | None = None
  tags: list[ZString] = Field(default_factory=list)
  meta: Meta = Field(default_factory=Meta)


def data(result: Any) -> dict[str, Any]:
  assert result.success is True
  return result.data


class TestTheBugThisHelperExistsFor:
  def test_partial_does_not_strip_default_a_one_field_parse_resurrects_every_default(self) -> None:
    assert zod_output(parse(UpdateLine, {"amount": 5500})) == {
      "amount": 5500,
      "is_taxable": True,
      "is_net_deduction": False,
      "sort_order": 0,
      "tags": [],
      "meta": {"source": "manual"},
    }


class TestSparsePatch:
  def test_a_one_field_patch_does_not_resurrect_defaults(self) -> None:
    result = data(sparse_patch(UpdateLine, {"amount": 5500}))
    assert result == {"amount": 5500}
    assert list(result) == ["amount"]

  def test_keeps_a_default_carrying_field_when_the_caller_did_send_it(self) -> None:
    assert data(sparse_patch(UpdateLine, {"is_taxable": False})) == {"is_taxable": False}

  def test_an_explicit_null_survives_as_a_deliberate_clear(self) -> None:
    result = data(sparse_patch(UpdateLine, {"account_number": None}))
    assert result == {"account_number": None}
    assert "account_number" in result

  def test_an_absent_key_is_untouched(self) -> None:
    result = data(sparse_patch(UpdateLine, {"description": "Bonus"}))
    assert "account_number" not in result
    assert "is_taxable" not in result
    assert "sort_order" not in result

  def test_null_and_absent_are_distinguishable_which_is_the_whole_point(self) -> None:
    assert data(sparse_patch(UpdateLine, {"account_number": None})) == {"account_number": None}
    assert data(sparse_patch(UpdateLine, {})) == {}

  def test_drops_a_key_that_carries_no_value(self) -> None:
    # TS: `{ amount: 1, quantity: undefined }`. A Python dict cannot hold "undefined"; the counterpart is a key the
    # caller gave no value, which must not turn into a null that clears the column.
    result = data(sparse_patch(UpdateLine, {"amount": 1}))
    assert result == {"amount": 1}
    assert "quantity" not in result

  def test_drops_unknown_keys_rather_than_passing_them_to_the_caller(self) -> None:
    assert data(sparse_patch(UpdateLine, {"amount": 1, "is_system": True, "company_id": "other"})) == {"amount": 1}

  def test_drops_prototype_polluting_own_properties_from_a_json_body(self) -> None:
    raw = json.loads('{"amount": 1, "__proto__": {"polluted": true}}')
    assert data(sparse_patch(UpdateLine, raw)) == {"amount": 1}
    assert "polluted" not in {}

  class TestNestedObjects:
    def test_an_absent_nested_key_stays_absent(self) -> None:
      assert "meta" not in data(sparse_patch(UpdateLine, {"amount": 1}))

    def test_a_supplied_nested_key_is_replaced_wholesale_inner_defaults_included(self) -> None:
      assert data(sparse_patch(UpdateLine, {"meta": {}})) == {"meta": {"source": "manual"}}

    def test_reports_validation_errors_with_their_full_nested_path(self) -> None:
      result = sparse_patch(UpdateLine, {"meta": {"source": 42}})
      assert result.success is False
      assert result.error is not None
      assert result.error.issues[0].path == ["meta", "source"]

  class TestArrays:
    def test_an_array_value_is_taken_wholesale(self) -> None:
      assert data(sparse_patch(UpdateLine, {"tags": ["a", "b"]})) == {"tags": ["a", "b"]}

    def test_an_explicitly_empty_array_is_a_real_value_not_an_absence(self) -> None:
      result = data(sparse_patch(UpdateLine, {"tags": []}))
      assert result == {"tags": []}
      assert "tags" in result

    def test_an_array_body_is_rejected(self) -> None:
      result = sparse_patch(UpdateLine, [{"amount": 1}])
      assert result.success is False
      assert result.error is not None
      assert "JSON object" in result.error.issues[0].message

  @pytest.mark.parametrize("body", [None, 42, "amount=1"], ids=["null", "a scalar", "a string"])
  def test_rejects_a_non_object_as_a_body(self, body: Any) -> None:
    assert sparse_patch(UpdateLine, body).success is False

  def test_propagates_schema_validation_failures_unchanged(self) -> None:
    result = sparse_patch(UpdateLine, {"amount": "not a number"})
    assert result.success is False
    assert result.error is not None
    assert result.error.issues[0].path == ["amount"]

  def test_throws_when_the_schema_output_is_not_an_object(self) -> None:
    class A(ZodModel):
      a: ZNumber = OMIT

    reshaped = Annotated[A, AfterValidator(lambda _: None)]
    with pytest.raises(TypeError, match="output is an object"):
      sparse_patch(reshaped, {"a": 1})

  def test_works_on_a_model_validator_wrapped_schema(self) -> None:
    class Refined(UpdateLine):
      @model_validator(mode="after")
      def _unlucky(self) -> "Refined":
        if self.amount == 13:
          raise zod_issue("custom", "Olyckstal", path=["amount"])
        return self

    assert data(sparse_patch(Refined, {"amount": 1})) == {"amount": 1}
    bad = sparse_patch(Refined, {"amount": 13})
    assert bad.success is False
    assert bad.error is not None
    assert bad.error.issues[0].path == ["amount"]


class TestIsPatchDocument:
  @pytest.mark.parametrize(("value", "expected"), [({}, True), ({"a": 1}, True), ([], False), (None, False), (1, False), ("x", False)])
  def test_is_a_plain_json_object(self, value: Any, expected: bool) -> None:
    # TS also checks `undefined -> false`; None covers both here.
    assert is_patch_document(value) is expected


def patch_request(body: Any) -> Request:
  payload = json.dumps(body).encode()

  async def receive() -> dict[str, Any]:
    return {"type": "http.request", "body": payload, "more_body": False}

  return Request({"type": "http", "method": "PATCH", "path": "/api/thing/1", "headers": [(b"content-type", b"application/json")], "query_string": b""}, receive)


async def patch(body: Any) -> dict[str, Any]:
  return await validate_body(patch_request(body), sparse_patch_body(UpdateLine))


async def refused(body: Any, schema: Any = None) -> tuple[int, dict[str, Any]]:
  with pytest.raises(ValidationFailed) as failed:
    await validate_body(patch_request(body), schema or sparse_patch_body(UpdateLine))
  return failed.value.response.status_code, json.loads(bytes(failed.value.response.body))


class TestSparsePatchBodyWithValidateBody:
  @pytest.mark.asyncio
  async def test_yields_only_the_sent_keys_through_the_validate_body_pipeline(self) -> None:
    assert await patch({"amount": 5500}) == {"amount": 5500}

  @pytest.mark.asyncio
  async def test_keeps_an_explicit_null_through_the_validate_body_pipeline(self) -> None:
    assert await patch({"account_number": None}) == {"account_number": None}

  @pytest.mark.asyncio
  async def test_returns_a_400_with_the_original_field_path_on_a_schema_failure(self) -> None:
    status, body = await refused({"amount": "x"})
    assert status == 400
    assert body["errors"][0]["field"] == "amount"

  @pytest.mark.asyncio
  async def test_keeps_the_original_issue_code_not_a_flattened_custom(self) -> None:
    _, body = await refused({"amount": "x"})
    assert body["errors"][0]["code"] == "invalid_type"
    assert body["errors"][0]["code"] != "custom"

  @pytest.mark.asyncio
  async def test_forwards_every_issue_each_with_its_own_nested_path_and_code(self) -> None:
    _, body = await refused({"meta": {"source": 1}, "description": ""})
    pairs = {(e["field"], e["code"]) for e in body["errors"]}
    assert ("meta.source", "invalid_type") in pairs
    assert ("description", "too_small") in pairs

  @pytest.mark.asyncio
  async def test_produces_the_same_issues_a_plain_validate_body_would(self) -> None:
    assert await refused({"amount": "x"}, UpdateLine) == await refused({"amount": "x"})

  @pytest.mark.asyncio
  async def test_returns_a_400_when_the_body_is_not_a_json_object(self) -> None:
    status, _ = await refused([1, 2])
    assert status == 400

  @pytest.mark.asyncio
  async def test_an_empty_body_parses_to_an_empty_patch_not_to_a_pile_of_defaults(self) -> None:
    assert await patch({}) == {}
