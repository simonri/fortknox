"""Parity of agent.api.10 part 2 with Accounted: what the skattekonto file and Skatteverket helper operations say of themselves, what
their input accepts and what their answer holds, and every entry of the session route parity manifest.
docs/port/tools/parity/record_agent_api10_part2.py records the fixtures."""

from typing import Any

import pytest
from api.api_keys.scope_catalog import TOOL_SCOPE_MAP
from api.common.error_registry import REGISTRY
from api.operations.session_route_parity import GAP_CEILING, SESSION_ROUTE_PARITY
from api.operations.skattekonto_file import SKATTEKONTO_FILE_OPERATIONS
from api.operations.skatteverket_helpers import SKATTEVERKET_HELPER_OPERATIONS
from api.tests.parity.agent.test_parity_agent_api09_part1 import _answer, _in_fortknox, _outline, _recorded, _shape
from api.tests.parity.conftest import load_parity, parity_diff

OPERATIONS = {operation.id: operation for operation in (*SKATTEKONTO_FILE_OPERATIONS, *SKATTEVERKET_HELPER_OPERATIONS)}

# RULINGS 17: nothing in Fortknox is paid for.
SOLD = ("The paid Skatteverket capability is required", "The Skatteverket capability is required")

# Accounted's write routes that are no HTTP route in Fortknox.
NO_ROUTE = {
  "Auth0 (PLAN 4.4)": {
    *(f"POST /api/auth/{step}" for step in ("anonymous", "login", "mfa/enroll", "mfa/verify", "oauth", "otp", "sso")),
    *(f"POST /api/auth/mfa/webauthn/{step}" for step in ("challenge", "enroll", "verify")),
    *(f"POST /api/mcp-oauth/{step}" for step in ("authorize", "register", "token")),
  },
  "subscription billing (RULINGS 17)": {
    "POST /api/stripe/webhook",
    *(f"POST /api/billing/{door}" for door in ("checkout", "payment-packs", "portal", "usage/requests")),
  },
  "crons, which are actors (PLAN 4.5)": {
    f"POST /api/{cron}/cron"
    for cron in (
      *("bookkeeping/accruals/post-due", "digital-mailboxes", "invoices/recurring", "payments/orders/status"),
      *("peppol/daily-report", "peppol/inbound", "peppol/outbound/status", "receipt-hunt"),
    )
  },
}


def _cases(name: str) -> list[Any]:
  return load_parity(f"agent/api10_part2_{name}.expected.json.gz").cases


def _unsold(value: Any) -> Any:
  if isinstance(value, dict):
    return {key: _unsold(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_unsold(item) for item in value]
  return value.replace(*SOLD) if isinstance(value, str) else value


def test_the_operations() -> None:
  (case,) = _cases("ids")
  assert sorted(OPERATIONS) == sorted(case.result)


def test_what_each_says_of_itself() -> None:
  for case in _cases("shapes"):
    assert parity_diff(_recorded(_shape(OPERATIONS[case.args[0]])), _unsold(_in_fortknox(case.result)), case.args[0]) == []


@pytest.mark.parametrize("side", ["input", "output"])
def test_the_fields_of_each_input_and_answer(side: str) -> None:
  for case in _cases(f"{side}_fields"):
    assert parity_diff(_outline(getattr(OPERATIONS[case.args[0]], side)), case.result, case.args[0]) == []


def test_what_each_input_accepts() -> None:
  cases = _cases("inputs")
  assert len(cases) == 97
  for case in cases:
    operation_id, body = case.args
    assert parity_diff(_answer(OPERATIONS[operation_id].input, body), case.result, f"{operation_id} {str(body)[:200]}") == []


def test_the_codes_are_registered_and_the_tool_is_in_the_scope_catalogue() -> None:
  tools = {operation.id: operation.mcp.name for operation in OPERATIONS.values() if operation.mcp is not None}
  assert tools == {"skatteverket.agi-validate-huvuduppgift": "gnubok_agi_validate_huvuduppgift"}
  assert TOOL_SCOPE_MAP["gnubok_agi_validate_huvuduppgift"] == "compliance:read"
  for operation in OPERATIONS.values():
    assert set(operation.error_codes) <= set(REGISTRY)


def test_the_session_route_parity_manifest_is_accounteds_without_the_routes_fortknox_does_not_have() -> None:
  (case,) = _cases("route_parity")
  entries = _in_fortknox(case.result["entries"])
  gone = set().union(*NO_ROUTE.values())
  assert gone <= set(entries)
  assert {key: entry for key, entry in entries.items() if key not in gone} == SESSION_ROUTE_PARITY
  # None of the routes left out was a gap.
  assert case.result["gapCeiling"] == GAP_CEILING
