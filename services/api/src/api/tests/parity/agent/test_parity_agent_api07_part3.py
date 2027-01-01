"""Parity of agent.api.07 part 3 with Accounted: what the document and expense claim operations say of themselves, the title, preview and
extras of a staged call, what their input accepts, what their answer holds and what a failed outcome is raised as.
docs/port/tools/parity/record_agent_api07_part3.py records the fixtures."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any, get_args, get_origin

import pytest
from api.agent.risk_tiers import PendingOperationType
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.common.error_registry import REGISTRY
from api.common.errors import get_structured_error
from api.common.zod import safe_parse, zod_output
from api.money import from_double
from api.operations.documents import DOCUMENT_OPERATIONS
from api.operations.errors import OperationError, throw_outcome_failure
from api.operations.expense_claims import EXPENSE_CLAIM_OPERATIONS
from api.operations.types import Operation, OperationOutcome
from api.tests.parity.conftest import load_parity, parity_diff
from pydantic import BaseModel, TypeAdapter

ALL = (*DOCUMENT_OPERATIONS, *EXPENSE_CLAIM_OPERATIONS)
OPERATIONS = {operation.id: operation for operation in ALL}


def _cases(name: str) -> list[Any]:
  return load_parity(f"agent/api07_part3_{name}.expected.json.gz").cases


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
  if operation.stage_on_error_codes:
    shape["stageOnErrorCodes"] = list(operation.stage_on_error_codes)
  if mcp is not None:
    shape["mcp"] = {"name": mcp.name, "title": mcp.title, "description": mcp.description, "keywords": list(mcp.keywords)}
    if mcp.stage is not None:
      shape["mcp"]["stage"] = {"pendingType": mcp.stage.pending_type}
    if mcp.visibility == "default":
      shape["mcp"]["visibility"] = "default"
    if mcp.idempotent_hint:
      shape["mcp"]["hints"] = {"idempotent": True}
  return shape


def _in_fortknox(value: Any) -> Any:
  """Accounted's words with the product's name as Fortknox says it."""
  if isinstance(value, dict):
    return {key: _in_fortknox(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_in_fortknox(item) for item in value]
  return value.replace("Accounted", "Fortknox") if isinstance(value, str) else value


def test_the_operations() -> None:
  assert len(OPERATIONS) == len(ALL)
  (case,) = _cases("ids")
  assert sorted(OPERATIONS) == sorted(case.result)


def test_what_each_says_of_itself() -> None:
  for case in _cases("shapes"):
    assert parity_diff(_shape(OPERATIONS[case.args[0]]), _in_fortknox(case.result), case.args[0]) == []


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
    assert mcp.stage.title(*case.args[1:]) == case.result


def test_what_the_approver_sees_of_a_staged_attach() -> None:
  mcp = OPERATIONS["transactions.attach-document"].mcp
  assert mcp is not None
  assert mcp.stage is not None
  assert mcp.stage.preview is not None
  assert mcp.stage.extras is not None
  for case in _cases("staged_attach"):
    staged = {"preview": mcp.stage.preview(*case.args), "extras": mcp.stage.extras(*case.args)}
    assert parity_diff(staged, case.result, str(case.args[1])) == []


def test_what_a_failed_outcome_is_raised_as() -> None:
  for case in _cases("thrown"):
    (failure,) = case.args
    outcome = OperationOutcome(
      ok=False, code=failure["code"], details=failure.get("details"), message_sv=failure.get("messageSv"), remediation=failure.get("remediation")
    )
    with pytest.raises(OperationError) as raised:
      throw_outcome_failure(outcome)
    structured = get_structured_error(raised.value).to_dict()
    assert parity_diff({"message": str(raised.value), "structured": structured}, case.result, failure["code"]) == []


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
  assert len(cases) == 130
  for case in cases:
    operation_id, body = case.args
    assert parity_diff(_answer(OPERATIONS[operation_id].input, body), case.result, f"{operation_id} {str(body)[:200]}") == []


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
