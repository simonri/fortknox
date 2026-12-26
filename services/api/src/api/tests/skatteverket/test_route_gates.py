"""Ports of src/extensions/general/skatteverket/__tests__/capability-gate.test.ts and write-role-gate.test.ts. The write-role list is
derived from the registered routes, so a new mutating /declaration, /agi or /system-connection route without the gate fails here."""

import json
from typing import Any

import pytest
from api.companies.capabilities import CAPABILITY, capability_blocked_response
from api.integrations.types import ApiRouteDefinition
from api.skatteverket import route_support
from api.skatteverket.extension import skatteverket_extension
from api.tests.skatteverket.doors import REDOVISARE, Doors
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

GATED = [
  ("GET", "/authorize"),
  ("POST", "/declaration/validate"),
  ("POST", "/declaration/draft"),
  ("POST", "/declaration/submit"),
  ("PUT", "/declaration/lock"),
  ("POST", "/agi/submit"),
  ("POST", "/agi/send-for-signing"),
  ("POST", "/skattekonto/sync"),
]

ROLE_REFUSAL = "Otillräcklig behörighet för att lämna uppgifter till Skatteverket för det här företaget."
EXEMPT = {"POST /declaration/validate"}
"""Read-only POSTs: they validate at Skatteverket but file nothing."""

ROUTES: list[ApiRouteDefinition] = [
  route
  for route in skatteverket_extension.api_routes or []
  if route.method != "GET" and route.path.startswith(("/declaration/", "/agi/", "/system-connection")) and f"{route.method} {route.path}" not in EXEMPT
]
WRITES = pytest.mark.parametrize("route", [pytest.param(route, id=f"{route.method} {route.path}") for route in ROUTES])
QUERY = {"arbetsgivare": REDOVISARE, "redovisare": REDOVISARE, "period": "202609", "redovisningsperiod": "202609", "inlamningId": "1"}
BODY = {"periodType": "monthly", "year": 2026, "period": 9, "salaryRunId": "00000000-0000-4000-8000-000000000001", "inlamningId": 1}


class TestPaywall:
  @pytest.fixture(autouse=True)
  def asked(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    async def lapsed(_session: Any, _company_id: Any, key: str) -> Response:
      asked.append(key)
      return capability_blocked_response(key)

    monkeypatch.setattr(route_support, "require_capability", lapsed)
    return asked

  @pytest.mark.parametrize(("method", "path"), GATED)
  async def test_answers_403_capability_blocked_when_not_entitled(self, doors: Doors, method: str, path: str) -> None:
    status, body = await doors.call(method, path, None if method == "GET" else {})
    assert status == 403
    assert (body["capability_blocked"], body["capability"]) == (True, CAPABILITY.skatteverket)
    assert doors.skv.calls == []

  @pytest.mark.parametrize(("method", "path"), [("DELETE", "/declaration/lock"), ("POST", "/agi/lasUpp")])
  async def test_unlocking_is_never_paywalled(self, doors: Doors, asked: list[str], method: str, path: str) -> None:
    await doors.call(method, path, query=QUERY)
    assert asked == []


class TestWriteRole:
  async def test_covers_the_filing_routes(self) -> None:
    assert {f"{route.method} {route.path}" for route in ROUTES} >= {
      "POST /declaration/submit",
      "POST /declaration/draft",
      "PUT /declaration/lock",
      "POST /agi/submit",
      "POST /agi/send-for-signing",
      "POST /agi/granskningsunderlag",
      "POST /agi/lasUpp",
    }

  @WRITES
  async def test_refuses_a_viewer_before_reaching_skatteverket(self, doors: Doors, route: ApiRouteDefinition) -> None:
    await doors.set_role("viewer")
    assert await doors.call(route.method, route.path, BODY, QUERY) == (403, {"error": ROLE_REFUSAL})
    assert doors.skv.calls == []

  @WRITES
  async def test_lets_a_member_past_the_role_gate(self, doors: Doors, route: ApiRouteDefinition) -> None:
    await doors.set_role("member")
    response = await doors.response(route.method, route.path, BODY, QUERY)
    assert json.loads(bytes(response.body)).get("error") != ROLE_REFUSAL
