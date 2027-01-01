"""Parity of agent.api.06 with Accounted: what the kontoplan operations say of themselves, the title a staged call gets and what
their input accepts, and the accounting tasks. docs/port/tools/parity/record_agent_api06.py records the fixtures."""

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

import pytest
from api.agent.accounting_tasks import ACCOUNTING_TASK_INSTRUCTIONS, ACCOUNTING_TASKS, MAX_HANDOFF_RECORDS
from api.agent.risk_tiers import PendingOperationType
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.common.zod import safe_parse, zod_output
from api.money import from_double
from api.operations.accounts import ACCOUNT_OPERATIONS
from api.operations.types import Operation
from api.tests.parity.conftest import load_parity, parity_diff
from pydantic import TypeAdapter

OPERATIONS = {operation.id: operation for operation in ACCOUNT_OPERATIONS}


def _result(name: str) -> Any:
  (case,) = load_parity(f"agent/{name}.expected.json.gz").cases
  return case.result


def _shape(operation: Operation) -> dict[str, Any]:
  """The operation as Accounted writes it, without its schemas and functions."""
  docs, http, mcp = operation.docs, operation.http, operation.mcp
  assert http is not None
  assert mcp is not None
  assert mcp.stage is not None
  optional: Mapping[str, Any] = {"errorCodes": list(operation.error_codes)}
  return {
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
    "mcp": {
      "name": mcp.name,
      "title": mcp.title,
      "description": mcp.description,
      **({"visibility": mcp.visibility} if mcp.visibility == "default" else {}),
      "keywords": list(mcp.keywords),
      "stage": {"pendingType": mcp.stage.pending_type},
    },
    **{key: value for key, value in optional.items() if value},
  }


def test_the_operations_in_order() -> None:
  # Object.values of a module lists its exports by name.
  assert sorted(OPERATIONS) == sorted(_result("operation_ids"))


def test_what_each_says_of_itself() -> None:
  for case in load_parity("agent/operation_shapes.expected.json.gz").cases:
    assert parity_diff(_shape(OPERATIONS[case.args[0]]), case.result, case.args[0]) == []


def test_the_fields_of_each_input() -> None:
  for case in load_parity("agent/operation_input_fields.expected.json.gz").cases:
    fields = OPERATIONS[case.args[0]].input.model_fields
    assert {name: field.description for name, field in fields.items()} == case.result, case.args[0]


def test_the_title_of_a_staged_call() -> None:
  for case in load_parity("agent/operation_titles.expected.json.gz").cases:
    mcp = OPERATIONS[case.args[0]].mcp
    assert mcp is not None
    assert mcp.stage is not None
    assert mcp.stage.title(case.args[1]) == case.result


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
  """The inputs' rates are floats, which the service stores as Decimal."""
  return _numbers(value, lambda item: from_double(item) if isinstance(item, float) else item)


def test_what_each_input_accepts() -> None:
  cases = load_parity("agent/operation_inputs.expected.json.gz").cases
  assert len(cases) > 100
  for case in cases:
    operation_id, body = case.args
    parsed = safe_parse(OPERATIONS[operation_id].input, _sent(body))
    if parsed.error is not None:
      answer: Any = {"issues": [{"code": issue.code, "path": issue.path, "message": issue.message} for issue in parsed.error.issues]}
    else:
      answer = {"data": _recorded(zod_output(parsed.data))}
    assert parity_diff(answer, case.result, f"{operation_id} {str(body)[:100]}") == []


def test_every_tool_is_in_the_scope_catalogue_and_its_pending_type_exists() -> None:
  pending_types = TypeAdapter(PendingOperationType)
  for operation in ACCOUNT_OPERATIONS:
    assert operation.mcp is not None
    assert operation.mcp.stage is not None
    assert TOOL_SCOPE_MAP[operation.mcp.name] == operation.scope
    pending_types.validate_python(operation.mcp.stage.pending_type)


@pytest.mark.parametrize(
  ("operation_id", "field"),
  [(op, field) for op in ("accounts.create", "accounts.update") for field in ("default_vat_rate", "default_vat_treatment", "vat_box")],
)
def test_an_option_list_serializes_as_a_compact_enum(operation_id: str, field: str) -> None:
  schema = OPERATIONS[operation_id].input.model_json_schema()["properties"][field]
  schema = {**schema, **OPERATIONS[operation_id].input.model_json_schema().get("$defs", {}).get(schema.get("$ref", "").rsplit("/", 1)[-1], {})}
  assert None in schema["enum"]
  assert "anyOf" not in schema


def test_the_accounting_tasks() -> None:
  expected = _result("accounting_tasks")
  assert expected["tasks"] == ACCOUNTING_TASKS
  assert [line.replace("Use Accounted tools", "Use Fortknox tools") for line in expected["instructions"]] == list(ACCOUNTING_TASK_INSTRUCTIONS)
  assert expected["max"] == MAX_HANDOFF_RECORDS
