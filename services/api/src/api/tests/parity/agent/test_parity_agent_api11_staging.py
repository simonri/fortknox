"""Parity of the pure parts of staging with Accounted (ported by agent.api.11 part 1 with the v1 stage mode): risk tiers, the unattended
ceiling's prices, the preview token, a proposal's task state, number and v1 view, and the staging refusals.
docs/port/tools/parity/record_agent_api11_staging.py records the fixtures."""

from dataclasses import asdict, replace
from typing import Any

import pytest
from api.agent import preview_token as tokens
from api.agent import risk_tiers
from api.agent.pending import task_state, view
from api.agent.pending.operation_number import operation_number_field
from api.agent.pending.staging_pii_guard import assert_no_plaintext_personnummer
from api.agent.pending.transaction_claims import transaction_already_staged_refusal
from api.agent.pending.unattended_limit import exceeds_unattended_limit
from api.operations.transactions import TRANSACTIONS_DELETE
from api.tests.parity.agent.test_parity_agent_api09_part1 import _in_fortknox
from api.tests.parity.conftest import ParityCase, load_parity, parity_diff


def _cases(name: str) -> list[ParityCase]:
  return load_parity(f"agent/api11_staging_{name}.expected.json.gz").cases


def test_the_tables() -> None:
  (case,) = _cases("tables")
  ours = {
    "tiers": dict(risk_tiers.OPERATION_RISK_TIERS),
    "types": list(risk_tiers.PENDING_OPERATION_TYPES),
    "webOnly": sorted(risk_tiers.WEB_ONLY_APPROVAL_TYPES),
    "statuses": list(view.PENDING_OPERATION_STATUSES),
    "taskStates": list(task_state.PENDING_OPERATION_TASK_STATES),
    "terminal": sorted(task_state.TERMINAL_TASK_STATES),
    "viewColumns": view.PENDING_OPERATION_VIEW_COLUMNS,
    "viewExample": view.PENDING_OPERATION_VIEW_EXAMPLE,
    "viewFields": {name: field.description for name, field in view.PendingOperationView.model_fields.items()},
    "tokenHeader": tokens.PREVIEW_TOKEN_HEADER,
    "malformedToken": tokens.MALFORMED_PREVIEW_TOKEN_MESSAGE,
  }
  assert parity_diff(ours, _in_fortknox(case.result)) == []
  view.PendingOperationView.model_validate(view.PENDING_OPERATION_VIEW_EXAMPLE)


def test_what_an_approval_needs() -> None:
  for case in _cases("approvals"):
    type_, params = case.args
    ours = {
      "risk": risk_tiers.get_risk_level(type_, params),
      "web": risk_tiers.requires_web_approval(type_, params),
      "refusal": risk_tiers.web_only_refusal_code(type_),
    }
    assert ours == case.result, case.args


def test_the_unattended_ceiling() -> None:
  for case in _cases("ceilings"):
    actor_type, limit, operation_type, preview = case.args
    verdict = exceeds_unattended_limit(actor_type=actor_type, limit=limit, operation_type=operation_type, preview_data=preview)
    assert parity_diff(asdict(verdict), case.result, str(case.args)) == []


def test_the_preview_token() -> None:
  for case in _cases("tokens"):
    id_, volatile, company_id, input_, preview = case.args
    op = replace(TRANSACTIONS_DELETE, id=id_, volatile_preview_keys=volatile or ())
    assert tokens.operation_preview_token(op, company_id, input_, preview) == case.result, case.args
  for case in _cases("token_shapes"):
    assert tokens.is_preview_token(case.args[0]) is case.result, case.args


def test_a_proposal_as_v1_shows_it() -> None:
  for case in _cases("views"):
    (row,) = case.args
    ours = {"view": view.to_pending_operation_view(row), "taskState": task_state.pending_operation_task_state(row), "number": operation_number_field(row)}
    assert parity_diff(ours, case.result, str(row)) == []


def test_no_plaintext_personnummer_is_staged() -> None:
  def told(payload: dict[str, Any]) -> str | None:
    try:
      assert_no_plaintext_personnummer(payload, "params")
    except ValueError as error:
      return str(error)
    return None

  for case in _cases("personnummer"):
    assert told(case.args[0]) == case.result, case.args


@pytest.mark.parametrize("case", _cases("claimed"))
def test_a_bank_row_already_in_a_proposal(case: ParityCase) -> None:
  error: Any = transaction_already_staged_refusal(case.args[0])
  ours = {"message": str(error), "code": error.code, "remediation": error.remediation, "details": error.details}
  assert parity_diff(ours, _in_fortknox(case.result)) == []
