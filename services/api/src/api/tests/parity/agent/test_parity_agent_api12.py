"""Parity of inbox-items.set-purchase-category (ported early by agent.api.12) with Accounted: what it says of itself, the title and pinned params
of a staged call, and what its input accepts; with the binding cases of src/lib/operations/__tests__/inbox-purchase-category.test.ts.
docs/port/tools/parity/record_agent_api12.py records the fixtures."""

from typing import Any

from api.agent.risk_tiers import OPERATION_RISK_TIERS
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.common.zod import safe_parse, zod_output
from api.operations.inbox_purchase_category import INBOX_ITEMS_SET_PURCHASE_CATEGORY as OPERATION
from api.operations.inbox_purchase_category import pin_matched_supplier
from api.operations.registry import operation_for_pending_type
from api.tests.parity.conftest import load_parity, parity_diff


def _cases(name: str) -> list[Any]:
  return load_parity(f"agent/api12_{name}.expected.json.gz").cases


def test_what_it_says_of_itself() -> None:
  (case,) = _cases("shape")
  docs, http, mcp = OPERATION.docs, OPERATION.http, OPERATION.mcp
  assert http is not None
  assert mcp is not None
  assert mcp.stage is not None
  shape = {
    "id": OPERATION.id,
    "kind": OPERATION.kind,
    "scope": OPERATION.scope,
    "risk": OPERATION.risk,
    "reversible": OPERATION.reversible,
    "docs": {
      "summary": docs.summary,
      "description": docs.description,
      "useWhen": docs.use_when,
      "doNotUseFor": docs.do_not_use_for,
      "pitfalls": list(docs.pitfalls),
      "example": docs.example,
    },
    "errorCodes": list(OPERATION.error_codes),
    "http": {"method": http.method, "path": http.path, "pathParams": http.path_params},
    "mcp": {
      "name": mcp.name,
      "title": mcp.title,
      "description": mcp.description,
      "keywords": list(mcp.keywords),
      "hints": {"idempotent": mcp.idempotent_hint},
      "stage": {"pendingType": mcp.stage.pending_type},
    },
  }
  assert parity_diff(shape, case.result) == []
  # Search-only, and the approval finds it by its pending type.
  assert (mcp.visibility, len(mcp.description or "") <= 280) == ("search", True)
  assert operation_for_pending_type("set_inbox_purchase_category") is OPERATION
  assert (OPERATION_RISK_TIERS["set_inbox_purchase_category"], TOOL_SCOPE_MAP[mcp.name]) == ("low", "documents:write")


def test_the_fields_of_its_input() -> None:
  (case,) = _cases("input_fields")
  assert {name: field.description for name, field in OPERATION.input.model_fields.items()} == case.result


def test_the_title_and_the_pinned_params_of_a_staged_call() -> None:
  assert OPERATION.mcp is not None
  stage = OPERATION.mcp.stage
  assert stage is not None
  assert stage.pin_params is pin_matched_supplier
  for case in _cases("staged"):
    input_, preview = case.args
    params = pin_matched_supplier(input_, preview)
    assert parity_diff({"title": stage.title(input_, preview), "params": params}, case.result, str(case.args)) == []
    assert safe_parse(OPERATION.input, params).success


def test_what_its_input_accepts() -> None:
  for case in _cases("inputs"):
    (body,) = case.args
    parsed = safe_parse(OPERATION.input, body)
    answer = (
      {"issues": [{"code": issue.code, "path": issue.path, "message": issue.message} for issue in parsed.error.issues]}
      if parsed.error is not None
      else {"data": zod_output(parsed.data)}
    )
    assert parity_diff(answer, case.result, str(body)) == []
