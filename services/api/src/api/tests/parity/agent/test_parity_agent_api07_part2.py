"""Parity of agent.api.07 part 2 with Accounted: what the company settings and dimension operations say of themselves, the title of
a staged call, what their input accepts and what their answer holds. docs/port/tools/parity/record_agent_api07_part2.py
records the fixtures."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any, get_args, get_origin

import pytest
from api.agent.pending.schemas.retag_line_dimensions import RetagLineDimensionsParamsSchema
from api.agent.risk_tiers import PendingOperationType
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.common.error_registry import REGISTRY
from api.common.zod import safe_parse, zod_output
from api.companies.entity_type import UnknownEntityTypeError
from api.money import from_double
from api.operations.company_settings import COMPANY_SETTINGS_OPERATIONS, to_settings_resource
from api.operations.dimension_retag import DIMENSION_RETAG_OPERATIONS
from api.operations.dimension_rules import DIMENSION_RULE_OPERATIONS
from api.operations.dimensions import DIMENSION_OPERATIONS
from api.operations.types import Operation
from api.tests.parity.conftest import Throws, load_parity, parity_diff
from pydantic import BaseModel, TypeAdapter

ALL = (*COMPANY_SETTINGS_OPERATIONS, *DIMENSION_RETAG_OPERATIONS, *DIMENSION_RULE_OPERATIONS, *DIMENSION_OPERATIONS)
OPERATIONS = {operation.id: operation for operation in ALL}


def _cases(name: str) -> list[Any]:
  return load_parity(f"agent/api07_part2_{name}.expected.json.gz").cases


def _shape(operation: Operation) -> dict[str, Any]:
  """The operation as Accounted writes it, without its schemas and functions."""
  docs, http, mcp = operation.docs, operation.http, operation.mcp
  assert http is not None
  shape: dict[str, Any] = {
    "id": operation.id,
    "kind": operation.kind,
    "scope": operation.scope,
    "risk": operation.risk,
    "reversible": operation.reversible,
    "docs": {
      "summary": docs.summary,
      "description": docs.description,
      "useWhen": docs.use_when,
      "doNotUseFor": docs.do_not_use_for,
      "pitfalls": list(docs.pitfalls),
      "example": docs.example,
    },
    "http": {"method": http.method, "path": http.path, **({"pathParams": http.path_params} if http.path_params else {})},
  }
  if operation.error_codes:
    shape["errorCodes"] = list(operation.error_codes)
  if mcp is not None:
    shape["mcp"] = {"name": mcp.name, "title": mcp.title, "description": mcp.description, "keywords": list(mcp.keywords)}
    if mcp.stage is not None:
      shape["mcp"]["stage"] = {"pendingType": mcp.stage.pending_type}
    assert mcp.visibility == "search"
  return shape


def test_the_operations() -> None:
  assert len(OPERATIONS) == len(ALL)
  (case,) = _cases("ids")
  assert sorted(OPERATIONS) == sorted(case.result)


def test_what_each_says_of_itself() -> None:
  for case in _cases("shapes"):
    assert parity_diff(_shape(OPERATIONS[case.args[0]]), case.result, case.args[0]) == []


def _object(tp: Any) -> type[BaseModel] | None:
  """The object a field holds, through type aliases, Annotated, lists and None."""
  if isinstance(tp, type) and issubclass(tp, BaseModel):
    return tp
  if hasattr(tp, "__value__"):
    return _object(tp.__value__)
  if get_origin(tp) is dict:
    return None
  return next((found for arg in get_args(tp) if (found := _object(arg))), None)


def _outline(model: type[BaseModel] | None) -> dict[str, Any] | None:
  if model is None:
    return None
  return {name: {"description": field.description, "fields": _outline(_object(field.annotation))} for name, field in model.model_fields.items()}


@pytest.mark.parametrize("side", ["input", "output"])
def test_the_fields_of_each_input_and_answer(side: str) -> None:
  for case in _cases(f"{side}_fields"):
    assert parity_diff(_outline(getattr(OPERATIONS[case.args[0]], side)), case.result, case.args[0]) == []


def test_the_title_of_a_staged_call() -> None:
  for case in _cases("titles"):
    mcp = OPERATIONS[case.args[0]].mcp
    assert mcp is not None
    assert mcp.stage is not None
    assert mcp.stage.title(case.args[1]) == case.result


def test_params_staged_in_the_old_shape_are_lifted_to_the_input() -> None:
  for case in _cases("upgraded"):
    mcp = OPERATIONS[case.args[0]].mcp
    assert mcp is not None
    assert mcp.stage is not None
    assert mcp.stage.upgrade_params is not None
    assert mcp.stage.upgrade_params(case.args[1]) == case.result


def test_the_settings_resource_of_a_stored_row() -> None:
  for case in _cases("resources"):
    if isinstance(case.result, Throws):
      with pytest.raises(UnknownEntityTypeError):
        to_settings_resource("c1", case.args[0])
      continue
    assert parity_diff(to_settings_resource("c1", case.args[0]), case.result, str(case.args[0])) == []


def _numbers(value: Any, convert: Callable[[Any], Any]) -> Any:
  if isinstance(value, dict):
    return {key: _numbers(item, convert) for key, item in value.items()}
  if isinstance(value, list):
    return [_numbers(item, convert) for item in value]
  return convert(value)


def _sent(value: Any) -> Any:
  """The fixture reads numbers as Decimal; a request body holds floats."""
  return _numbers(value, lambda item: float(item) if isinstance(item, Decimal) else item)


def _recorded(value: Any) -> Any:
  return _numbers(value, lambda item: from_double(item) if isinstance(item, float) else item)


def _answer(schema: Any, body: Any) -> Any:
  parsed = safe_parse(schema, _sent(body))
  if parsed.error is not None:
    return {"issues": [{"code": issue.code, "path": issue.path, "message": issue.message} for issue in parsed.error.issues]}
  return {"data": _recorded(zod_output(parsed.data))}


def test_what_each_input_accepts() -> None:
  cases = _cases("inputs")
  assert len(cases) > 180
  for case in cases:
    operation_id, body = case.args
    assert parity_diff(_answer(OPERATIONS[operation_id].input, body), case.result, f"{operation_id} {str(body)[:200]}") == []


def test_what_a_staged_retag_accepts() -> None:
  for case in _cases("staged_retag"):
    assert parity_diff(_answer(RetagLineDimensionsParamsSchema, case.args[0]), case.result, str(case.args[0])[:200]) == []


def test_every_tool_is_in_the_scope_catalogue_and_its_pending_type_exists() -> None:
  pending_types = TypeAdapter(PendingOperationType)
  for operation in ALL:
    assert set(operation.error_codes) <= set(REGISTRY)
    if operation.mcp is None:
      continue
    assert TOOL_SCOPE_MAP[operation.mcp.name] == operation.scope
    assert (operation.mcp.stage is None) == (operation.kind == "read")
    if operation.mcp.stage is not None:
      pending_types.validate_python(operation.mcp.stage.pending_type)
