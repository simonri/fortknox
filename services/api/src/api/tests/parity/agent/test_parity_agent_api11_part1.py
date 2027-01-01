"""Parity of agent.api.11 part 1 with Accounted: what the bank transaction operations say of themselves, the title, the card, the pinned
params and the extras of a staged call, params staged in an older shape, the refusals an agent reads, what each input accepts and what each
answer holds. docs/port/tools/parity/record_agent_api11_part1.py records the fixtures."""

from typing import Any

import pytest
from api.agent.risk_tiers import PendingOperationType
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.common.error_registry import REGISTRY
from api.operations.transactions import TRANSACTION_OPERATIONS
from api.operations.types import OperationStage
from api.tests.parity.agent.test_parity_agent_api09_part1 import _answer, _in_fortknox, _outline, _recorded, _sent, _shape
from api.tests.parity.conftest import load_parity, parity_diff
from pydantic import TypeAdapter

OPERATIONS = {operation.id: operation for operation in TRANSACTION_OPERATIONS}


def _cases(name: str) -> list[Any]:
  return load_parity(f"agent/api11_part1_{name}.expected.json.gz").cases


def _stage(operation_id: str) -> OperationStage:
  mcp = OPERATIONS[operation_id].mcp
  assert mcp is not None
  assert mcp.stage is not None
  return mcp.stage


def test_the_operations() -> None:
  (case,) = _cases("ids")
  assert sorted(OPERATIONS) == sorted(case.result)


def test_what_each_says_of_itself() -> None:
  for case in _cases("shapes"):
    mcp = case.result.get("mcp", {})
    if mcp.get("visibility") == "search":
      # The default, spelled out.
      del mcp["visibility"]
    assert parity_diff(_recorded(_shape(OPERATIONS[case.args[0]])), _in_fortknox(case.result), case.args[0]) == []


@pytest.mark.parametrize("side", ["input", "output"])
def test_the_fields_of_each_input_and_answer(side: str) -> None:
  for case in _cases(f"{side}_fields"):
    assert parity_diff(_outline(getattr(OPERATIONS[case.args[0]], side)), case.result, case.args[0]) == []


def test_the_title_of_a_staged_call() -> None:
  for case in _cases("titles"):
    assert _stage(case.args[0]).title(*case.args[1:]) == case.result, case.args


def test_what_a_staged_call_shows_pins_and_adds() -> None:
  for case in _cases("staged"):
    operation_id, input_, preview = case.args
    stage = _stage(operation_id)
    staged = {
      "preview": stage.preview(input_, preview) if stage.preview else None,
      "params": stage.pin_params(input_, preview) if stage.pin_params else None,
      "extras": stage.extras(input_, preview) if stage.extras else None,
    }
    assert parity_diff(staged, case.result, str(case.args)[:300]) == []


def test_params_staged_in_an_older_shape() -> None:
  for case in _cases("upgraded"):
    upgrade = _stage(case.args[0]).upgrade_params
    assert upgrade is not None
    assert parity_diff(upgrade(case.args[1]), case.result, str(case.args)) == []


def test_the_refusal_an_agent_reads() -> None:
  for case in _cases("refusals"):
    operation_id, failure, *scopes = case.args
    refuse = _stage(operation_id).refusal
    assert refuse is not None
    error: Any = refuse(_sent(failure), {}, scopes[0] if scopes else None)
    told = None if error is None else {"code": error.code, "message": str(error), "remediation": getattr(error, "remediation", None)}
    assert parity_diff(told, _in_fortknox(case.result), str(case.args)[:300]) == []


def test_what_each_input_accepts() -> None:
  cases = _cases("inputs")
  assert len(cases) == 134
  for case in cases:
    operation_id, body = case.args
    assert parity_diff(_answer(OPERATIONS[operation_id].input, body), case.result, f"{operation_id} {str(body)[:200]}") == []


def test_every_tool_is_in_the_scope_catalogue_and_its_pending_type_exists() -> None:
  pending_types = TypeAdapter(PendingOperationType)
  for operation in OPERATIONS.values():
    assert set(operation.error_codes) <= set(REGISTRY)
    if operation.mcp is not None:
      assert TOOL_SCOPE_MAP[operation.mcp.name] == operation.scope
      pending_types.validate_python(_stage(operation.id).pending_type)
