"""Parity of agent.api.09 part 2 with Accounted: what the employee payroll setup operations say of themselves, the title of a staged call,
what their input accepts and what their answer holds; and the registry, which operations it lists in which order and which of them a switch
holds back. docs/port/tools/parity/record_agent_api09_part2.py records the fixtures."""

import pkgutil
from importlib import import_module
from typing import Any

import pytest
from api import operations as operations_package
from api.operations.registry import ALL_OPERATIONS, OPERATIONS, operation_for_pending_type, served_operations
from api.operations.salary_employee_setup import EMPLOYEE_SETUP_OPERATIONS
from api.operations.types import Operation
from api.tests.parity.agent.test_parity_agent_api09_part1 import _answer, _outline, _recorded, _shape
from api.tests.parity.conftest import load_parity, parity_diff

SETUP = {operation.id: operation for operation in EMPLOYEE_SETUP_OPERATIONS}
COMPANY = "7c2b0000-0000-4000-8000-000000000001"
SWITCHES: dict[str, dict[str, str | None]] = {
  "none": {},
  "collections": {"COLLECTIONS_ENABLED": "true"},
  "customer_loss": {"CUSTOMER_LOSS_ENABLED": "true"},
  "counterparty_setoff": {"COUNTERPARTY_SETOFF_ENABLED": "true"},
  "registers": {"BOLAGET_REGISTERS_COMPANY_IDS": COMPANY},
  "bolaget": {"BOLAGET_COMPANY_IDS": COMPANY},
}


def _cases(name: str) -> list[Any]:
  return load_parity(f"agent/api09_part2_{name}.expected.json.gz").cases


def _registry(switch: str) -> dict[str, list[str]]:
  (case,) = _cases(f"registry_{switch}")
  return case.result


def test_the_operations() -> None:
  (case,) = _cases("ids")
  assert sorted(SETUP) == sorted(case.result)


def test_what_each_says_of_itself() -> None:
  for case in _cases("shapes"):
    assert parity_diff(_recorded(_shape(SETUP[case.args[0]])), case.result, case.args[0]) == []


@pytest.mark.parametrize("side", ["input", "output"])
def test_the_fields_of_each_input_and_answer(side: str) -> None:
  for case in _cases(f"{side}_fields"):
    assert parity_diff(_outline(getattr(SETUP[case.args[0]], side)), case.result, case.args[0]) == []


def test_the_title_of_a_staged_call() -> None:
  for case in _cases("titles"):
    mcp = SETUP[case.args[0]].mcp
    assert mcp is not None
    assert mcp.stage is not None
    assert mcp.stage.title(*case.args[1:]) == case.result, case.args


def test_what_each_input_accepts() -> None:
  cases = _cases("inputs")
  assert len(cases) == 211
  for case in cases:
    operation_id, body = case.args
    assert parity_diff(_answer(SETUP[operation_id].input, body), case.result, f"{operation_id} {str(body)[:200]}") == []


def _defined() -> set[str]:
  """Every operation a module of api.operations defines."""
  modules = [import_module(f"api.operations.{module.name}") for module in pkgutil.iter_modules(operations_package.__path__)]
  return {value.id for module in modules for value in vars(module).values() if isinstance(value, Operation)}


def test_the_registry_lists_every_operation_ported_in_accounteds_order() -> None:
  defined = _defined()
  assert [operation.id for operation in ALL_OPERATIONS] == [id_ for id_ in _registry("none")["all"] if id_ in defined]
  assert defined == {operation.id for operation in ALL_OPERATIONS}


@pytest.mark.needs_stub("src/lib/operations/registry.ts:ALL_OPERATIONS")
def test_the_registry_lists_every_operation_of_accounted() -> None:
  """Waits for the last of the operation modules (agent.api.10, .11 and .17 to .23)."""
  assert [operation.id for operation in ALL_OPERATIONS] == _registry("none")["all"]


@pytest.mark.parametrize("switch", SWITCHES)
def test_a_switch_serves_its_own_operations_only(switch: str) -> None:
  defined = _defined()
  assert [operation.id for operation in served_operations(SWITCHES[switch])] == [id_ for id_ in _registry(switch)["served"] if id_ in defined]


def test_an_approved_operation_is_found_by_its_pending_type() -> None:
  assert OPERATIONS == served_operations()
  for operation in ALL_OPERATIONS:
    if operation.mcp is not None and operation.mcp.stage is not None:
      assert operation_for_pending_type(operation.mcp.stage.pending_type) is operation
  assert operation_for_pending_type("create_voucher") is None
