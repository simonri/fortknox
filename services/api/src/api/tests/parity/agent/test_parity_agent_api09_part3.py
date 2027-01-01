"""Parity of agent.api.09 part 3 with Accounted: what the salary run lifecycle and payment file operations say of themselves, the title of a
staged call, what their input accepts and what their answer holds. docs/port/tools/parity/record_agent_api09_part3.py records the fixtures."""

from typing import Any

import pytest
from api.agent.risk_tiers import PendingOperationType
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.common.error_registry import REGISTRY
from api.operations.salary_payment_files import SALARY_PAYMENT_FILE_OPERATIONS
from api.operations.salary_run_lifecycle import SALARY_RUN_LIFECYCLE_OPERATIONS
from api.tests.parity.agent.test_parity_agent_api09_part1 import _answer, _outline, _recorded, _shape
from api.tests.parity.conftest import load_parity, parity_diff
from pydantic import TypeAdapter

OPERATIONS = {operation.id: operation for operation in (*SALARY_RUN_LIFECYCLE_OPERATIONS, *SALARY_PAYMENT_FILE_OPERATIONS)}

# What RULINGS 17 leaves out: Accounted sells Kivra payslips beyond what a month includes.
USAGE_CUT = (
  ", and, for Kivra, which is priced per payslip, past what the month includes until the company has asked for more and it is open "
  + "(409 USAGE_LIMIT_REACHED, or USAGE_SUBSCRIPTION_REQUIRED without a subscription)"
)


def _cases(name: str) -> list[Any]:
  return load_parity(f"agent/api09_part3_{name}.expected.json.gz").cases


def _without_the_price(shape: dict[str, Any]) -> dict[str, Any]:
  pitfalls = [pitfall.replace(USAGE_CUT, "") for pitfall in shape["docs"]["pitfalls"]]
  return {**shape, "docs": {**shape["docs"], "pitfalls": pitfalls}}


def test_the_operations() -> None:
  (case,) = _cases("ids")
  assert sorted(OPERATIONS) == sorted(case.result)


def test_what_each_says_of_itself() -> None:
  for case in _cases("shapes"):
    assert parity_diff(_recorded(_shape(OPERATIONS[case.args[0]])), _without_the_price(case.result), case.args[0]) == []


@pytest.mark.parametrize("side", ["input", "output"])
def test_the_fields_of_each_input_and_answer(side: str) -> None:
  for case in _cases(f"{side}_fields"):
    assert parity_diff(_outline(getattr(OPERATIONS[case.args[0]], side)), case.result, case.args[0]) == []


def test_the_title_of_a_staged_call() -> None:
  for case in _cases("titles"):
    mcp = OPERATIONS[case.args[0]].mcp
    assert mcp is not None
    assert mcp.stage is not None
    assert mcp.stage.title(*case.args[1:]) == case.result, case.args


def test_what_each_input_accepts() -> None:
  cases = _cases("inputs")
  assert len(cases) == 57
  for case in cases:
    operation_id, body = case.args
    assert parity_diff(_answer(OPERATIONS[operation_id].input, body), case.result, f"{operation_id} {str(body)[:200]}") == []


def test_every_tool_is_in_the_scope_catalogue_and_its_pending_type_exists() -> None:
  pending_types = TypeAdapter(PendingOperationType)
  for operation in OPERATIONS.values():
    assert set(operation.error_codes) <= set(REGISTRY)
    assert operation.mcp is not None
    assert TOOL_SCOPE_MAP[operation.mcp.name] == operation.scope
    assert (operation.mcp.stage is None) == (operation.kind == "read")
    if operation.mcp.stage is not None:
      pending_types.validate_python(operation.mcp.stage.pending_type)
