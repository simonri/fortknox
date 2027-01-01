"""Parity of agent.api.07 part 1 with Accounted: what the årsredovisning and cash account operations say of themselves, the title and
params of a staged call, what their input accepts and what their answer holds. docs/port/tools/parity/record_agent_api07_part1.py
records the fixtures."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any, get_args, get_origin

import pytest
from api.agent.risk_tiers import PendingOperationType
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.common.error_registry import REGISTRY
from api.common.zod import safe_parse, zod_output
from api.money import from_double
from api.operations.arsredovisning import ARSREDOVISNING_OPERATIONS
from api.operations.cash_accounts import CASH_ACCOUNT_OPERATIONS
from api.operations.types import Operation
from api.tests.parity.conftest import load_parity, parity_diff
from pydantic import BaseModel, TypeAdapter

ALL = (*ARSREDOVISNING_OPERATIONS, *CASH_ACCOUNT_OPERATIONS)
OPERATIONS = {operation.id: operation for operation in ALL}


def _cases(name: str) -> list[Any]:
  return load_parity(f"agent/api07_part1_{name}.expected.json.gz").cases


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
    "errorCodes": list(operation.error_codes),
    "http": {"method": http.method, "path": http.path, **({"pathParams": http.path_params} if http.path_params else {})},
  }
  if operation.volatile_preview_keys:
    shape["volatilePreviewKeys"] = list(operation.volatile_preview_keys)
  if mcp is not None:
    shape["mcp"] = {"name": mcp.name, "title": mcp.title, "description": mcp.description, "keywords": list(mcp.keywords)}
    if mcp.stage is not None:
      shape["mcp"]["stage"] = {"pendingType": mcp.stage.pending_type}
    assert mcp.visibility == "search"
  return shape


def _in_fortknox(value: Any) -> Any:
  """Accounted's words as Fortknox says them: the product's name, and signing without a plan to sell (RULINGS 17)."""
  if isinstance(value, dict):
    return {key: _in_fortknox(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_in_fortknox(item) for item in value]
  if isinstance(value, str):
    return value.replace("in Accounted", "in Fortknox").replace(
      "signing is part of the paid plan and the trial; the company has neither.", "the company does not have signing."
    )
  return value


def test_the_operations() -> None:
  assert len(OPERATIONS) == len(ALL)
  (case,) = _cases("ids")
  assert sorted(OPERATIONS) == sorted(case.result)


def test_what_each_says_of_itself() -> None:
  for case in _cases("shapes"):
    expected = _in_fortknox(case.result)
    # 'search' is the default, which Accounted spells out on one of them.
    expected.get("mcp", {}).pop("visibility", None)
    assert parity_diff(_shape(OPERATIONS[case.args[0]]), expected, case.args[0]) == []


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


def test_a_staged_version_pins_the_content_the_approver_saw() -> None:
  for case in _cases("pinned"):
    operation_id, input_, preview = case.args
    mcp = OPERATIONS[operation_id].mcp
    assert mcp is not None
    assert mcp.stage is not None
    assert mcp.stage.pin_params is not None
    assert mcp.stage.pin_params(input_, preview) == case.result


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


def test_what_each_input_accepts() -> None:
  cases = _cases("inputs")
  assert len(cases) > 120
  for case in cases:
    operation_id, body = case.args
    parsed = safe_parse(OPERATIONS[operation_id].input, _sent(body))
    if parsed.error is not None:
      answer: Any = {"issues": [{"code": issue.code, "path": issue.path, "message": issue.message} for issue in parsed.error.issues]}
    else:
      answer = {"data": _recorded(zod_output(parsed.data))}
    assert parity_diff(answer, case.result, f"{operation_id} {str(body)[:200]}") == []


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
