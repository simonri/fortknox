"""Parity of agent.api.11 part 2 with Accounted: what the VAT filing record and momsredovisning operations say of themselves, the title, the
pinned params and the extras of a staged call, what each input accepts and what each answer holds; what the params of a staged
create_invoice accept and the words of a builder refusal. docs/port/tools/parity/record_agent_api11_part2.py records the fixtures."""

from typing import Any

import pytest
from api.agent.pending.build_staged_invoice import CreateInvoiceParamsSchema, describe_invoice_build_refusal
from api.agent.risk_tiers import PendingOperationType
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.common.error_registry import REGISTRY
from api.operations.types import OperationStage
from api.operations.vat_filings import VAT_FILING_OPERATIONS
from api.operations.vat_settlement import VAT_SETTLEMENT_OPERATIONS
from api.tests.parity.agent.test_parity_agent_api09_part1 import _answer, _in_fortknox, _outline, _recorded, _sent, _shape
from api.tests.parity.conftest import load_parity, parity_diff
from pydantic import TypeAdapter

OPERATIONS = {operation.id: operation for operation in (*VAT_FILING_OPERATIONS, *VAT_SETTLEMENT_OPERATIONS)}


def _cases(name: str) -> list[Any]:
  return load_parity(f"agent/api11_part2_{name}.expected.json.gz").cases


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
    assert parity_diff(_recorded(_shape(OPERATIONS[case.args[0]])), _in_fortknox(case.result), case.args[0]) == []


@pytest.mark.parametrize("side", ["input", "output"])
def test_the_fields_of_each_input_and_answer(side: str) -> None:
  for case in _cases(f"{side}_fields"):
    assert parity_diff(_outline(getattr(OPERATIONS[case.args[0]], side)), case.result, case.args[0]) == []


def test_the_title_of_a_staged_call() -> None:
  for case in _cases("titles"):
    operation_id, input_ = case.args
    assert _stage(operation_id).title(input_) == case.result, case.args


def test_what_a_staged_call_pins_and_adds() -> None:
  for case in _cases("staged"):
    operation_id, input_, preview = case.args
    stage = _stage(operation_id)
    staged = {
      "preview": stage.preview(input_, preview) if stage.preview else None,
      "params": stage.pin_params(input_, preview) if stage.pin_params else None,
      "extras": stage.extras(input_, preview) if stage.extras else None,
    }
    assert parity_diff(staged, case.result, str(case.args)[:300]) == []


def test_what_each_input_accepts() -> None:
  cases = _cases("inputs")
  assert len(cases) == 202
  for case in cases:
    operation_id, body = case.args
    assert parity_diff(_answer(OPERATIONS[operation_id].input, body), case.result, f"{operation_id} {str(body)[:200]}") == []


def test_what_the_params_of_a_staged_invoice_accept() -> None:
  cases = _cases("invoice_params")
  assert len(cases) == 60
  for case in cases:
    assert parity_diff(_answer(CreateInvoiceParamsSchema, case.args[0]), case.result, str(case.args[0])[:400]) == []


def test_the_words_of_a_builder_refusal() -> None:
  for case in _cases("refusal_texts"):
    assert describe_invoice_build_refusal(*_sent(case.args)) == _in_fortknox(case.result), case.args


def test_every_tool_is_in_the_scope_catalogue_and_its_pending_type_exists() -> None:
  pending_types = TypeAdapter(PendingOperationType)
  for operation in OPERATIONS.values():
    assert set(operation.error_codes) <= set(REGISTRY)
    assert operation.mcp is not None
    assert TOOL_SCOPE_MAP[operation.mcp.name] == operation.scope
    assert (operation.mcp.stage is None) == (operation.kind == "read")
    if operation.mcp.stage is not None:
      pending_types.validate_python(operation.mcp.stage.pending_type)
