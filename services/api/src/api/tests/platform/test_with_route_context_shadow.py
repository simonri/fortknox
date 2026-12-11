"""Port of src/lib/api/__tests__/with-route-context-shadow.test.ts: the permission shadow at the session door.

with_route_context tells the shadow what its gates did, the response is the same with the shadow on and off, and a
disagreement schedules exactly one log write. The shadow (lib/permissions/shadow.ts and shadow-writer.ts) is
tenancy's (api.companies.member_permissions) and the door tells it with lib/api/with-route-context.ts at the pin
(platform.delta.03); the log write (shadow_writer.insert_shadow_row) is replaced, as the TS mocked shadow-writer.ts.
PERMISSIONS_SHADOW=off is the setting of the same name. Paths are Fortknox's, without Accounted's /api prefix; the door
catalog keys them with it.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from api.common.route_context import RouteContext, with_route_context
from api.settings import settings
from api.tests.platform.test_with_route_context import COMPANY, Collaborators, collab, make_client  # noqa: F401 (fixtures)
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

ID = "7f3c2a10-1b2c-4d5e-8f90-123456789abc"


class ShadowRows:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.companies.member_permissions import shadow as permission_shadow
    from api.companies.member_permissions import shadow_writer

    self.rows: list[dict[str, Any]] = []
    self.monkeypatch = monkeypatch

    async def insert_shadow_row(row: dict[str, Any]) -> None:
      self.rows.append(row)

    permission_shadow.reset_permission_shadow_for_tests()
    monkeypatch.setattr(shadow_writer, "insert_shadow_row", insert_shadow_row)


@pytest.fixture
def shadow(monkeypatch: pytest.MonkeyPatch, collab: Collaborators) -> ShadowRows:  # noqa: F811 (fixture)
  collab.role = "member"
  return ShadowRows(monkeypatch)


def snapshot(res: Any) -> dict[str, Any]:
  """Status, headers and body, with the per-request ids (request and trace) and the durations normalised."""

  def strip(value: str) -> str:
    return re.sub(r"dur=\d+", "dur=N", re.sub(r"req_[0-9a-f-]{36}", "req_X", value))

  headers = [(k, strip(v)) for k, v in res.headers.items() if k not in ("x-request-id", "x-trace-id")]
  return {"status": res.status_code, "headers": headers, "body": strip(res.text)}


async def call_twice(shadow: ShadowRows, make_client: Any, make_route: Callable[[], Any], method: str, path: str) -> tuple[dict[str, Any], dict[str, Any]]:  # noqa: F811 (the fixture, passed on)
  shadow.monkeypatch.setattr(settings, "PERMISSIONS_SHADOW", "off", raising=False)
  off = snapshot(await make_client(path, make_route(), method).request(method, path))
  await asyncio.sleep(0)
  assert shadow.rows == []
  shadow.monkeypatch.setattr(settings, "PERMISSIONS_SHADOW", "", raising=False)
  on = snapshot(await make_client(path, make_route(), method).request(method, path))
  await asyncio.sleep(0)
  return off, on


def answering(body: dict[str, Any], status: int = 200) -> Callable[..., Awaitable[Response]]:
  async def handler(request: Request, ctx: RouteContext) -> Response:
    return JSONResponse(body, status_code=status)

  return handler


class TestThePermissionShadow:
  async def test_answers_the_same_and_logs_one_row_when_a_member_passes_a_gate_decide_would_refuse(self, shadow: ShadowRows, make_client: Any) -> None:  # noqa: F811
    off, on = await call_twice(
      shadow, make_client, lambda: with_route_context("settings.update", require_write=True)(answering({"data": {"ok": True}})), "PUT", "/settings"
    )
    assert on == off
    assert on["status"] == 200
    [row] = shadow.rows
    assert {k: row[k] for k in ("door", "method", "principal_kind", "today_outcome", "decide_outcome", "permission", "expected")} == {
      "door": "session:settings.update",
      "method": "PUT",
      "principal_kind": "person",
      "today_outcome": "allow",
      "decide_outcome": "deny",
      "permission": "settings",
      "expected": False,
    }
    assert row["company_id"] == str(COMPANY)

  async def test_logs_nothing_when_the_gates_refusal_is_decides_too_and_answers_the_same(
    self,
    shadow: ShadowRows,
    collab: Collaborators,  # noqa: F811
    make_client: Any,  # noqa: F811
  ) -> None:
    from api.auth import service as auth_service

    collab.role = "viewer"
    collab.write_result = auth_service.WritePermissionResult(ok=False, response=JSONResponse({"error": "viewer"}, status_code=403))
    off, on = await call_twice(
      shadow, make_client, lambda: with_route_context("invoice.create", require_write=True)(answering({"data": {}})), "POST", "/invoices"
    )
    assert on == off
    assert on["status"] == 403
    assert shadow.rows == []

  async def test_marks_the_invoicer_allowlists_refusal_of_an_invoicing_route_as_expected(
    self,
    shadow: ShadowRows,
    collab: Collaborators,  # noqa: F811
    make_client: Any,  # noqa: F811
  ) -> None:
    collab.role = "invoicer"
    path = f"/invoices/{ID}/mark-paid"
    off, on = await call_twice(shadow, make_client, lambda: with_route_context("invoice.mark_paid", require_write=True)(answering({"data": {}})), "POST", path)
    assert on == off
    assert on["status"] == 403
    [row] = shadow.rows
    assert {k: row[k] for k in ("today_outcome", "today_code", "decide_outcome", "expected", "expected_reason")} == {
      "today_outcome": "deny",
      "today_code": "INVOICER_ROUTE_NOT_ALLOWED",
      "decide_outcome": "allow",
      "expected": True,
      "expected_reason": "INVOICER_OUTSIDE_ALLOWLIST",
    }

  async def test_reads_a_handlers_403_as_its_own_check_expected_where_decide_allows(self, shadow: ShadowRows, make_client: Any) -> None:  # noqa: F811
    path = f"/settings/api-keys/{ID}"
    route = lambda: with_route_context("api_keys.revoke", require_write=True)(  # noqa: E731
      answering({"error": {"code": "FORBIDDEN", "message": "colleague key"}}, 403)
    )
    off, on = await call_twice(shadow, make_client, route, "DELETE", path)
    assert on == off
    [row] = shadow.rows
    assert {k: row[k] for k in ("today_code", "expected", "expected_reason")} == {
      "today_code": "HANDLER_FORBIDDEN",
      "expected": True,
      "expected_reason": "HANDLER_CHECK",
    }

  async def test_never_looks_at_a_read(self, shadow: ShadowRows, collab: Collaborators, make_client: Any) -> None:  # noqa: F811
    collab.role = "viewer"
    off, on = await call_twice(shadow, make_client, lambda: with_route_context("settings.get")(answering({"data": {}})), "GET", "/settings")
    assert on == off
    assert shadow.rows == []
