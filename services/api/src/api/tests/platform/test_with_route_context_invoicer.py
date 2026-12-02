"""Port of src/lib/api/__tests__/with-route-context-invoicer.test.ts: the invoicer role at the session door.

The invoicing-only role reaches the routes on its allowlist and nothing else (lib/auth/invoicer-role.ts, auth.api.04),
and a scoped route runs its handler with a company-scoped session (lib/auth/company-scoped-client.ts, auth.api.04).
with_route_context gates on both with lib/api/with-route-context.ts at the pin (platform.delta.03); every case waits
for auth's invoicer role (needs_stub). Paths are Fortknox's, without Accounted's /api prefix.
"""

from typing import Any

import pytest
from api.common.route_context import RouteContext, with_route_context
from api.tests.platform.test_with_route_context import COMPANY, Collaborators, collab, make_client  # noqa: F401 (fixtures)
from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.auth.invoicer_role.invoicer_route_access")]

ID = "7f3c2a10-1b2c-4d5e-8f90-123456789abc"


class Scoped:
  """The company-scoped session the invoicer's scoped routes get: a recorder over auth's factory."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.auth import company_scoped_client  # type: ignore[attr-defined]

    self.calls: list[dict[str, Any]] = []
    self.session = object()

    def create(scope: dict[str, Any], log: Any) -> Any:
      self.calls.append(scope)
      return self.session

    monkeypatch.setattr(company_scoped_client, "create_company_scoped_session", create)


@pytest.fixture
def scoped(monkeypatch: pytest.MonkeyPatch) -> Scoped:
  return Scoped(monkeypatch)


def route_seeing_session(collab: Collaborators, seen: list[Any]) -> Any:  # noqa: F811 (fixture)
  async def handler(request: Request, ctx: RouteContext) -> Response:
    seen.append(ctx.session)
    return JSONResponse({"ok": True})

  return with_route_context("test.invoicer")(handler)


class TestTheInvoicerRole:
  async def test_refuses_a_route_outside_the_allowlist_before_the_handler_runs(self, collab: Collaborators, make_client: Any) -> None:  # noqa: F811
    collab.role = "invoicer"
    seen: list[Any] = []
    for method, path in [
      ("GET", f"/salary/runs/{ID}/underlag/pdf"),
      ("GET", "/transactions"),
      ("GET", "/events"),
      ("POST", f"/invoices/{ID}/mark-paid"),
      ("GET", "/bookkeeping/accounts"),
      ("POST", f"/invoices/{ID}/attachments"),
      ("GET", f"/invoices/{ID}/underlag"),
      ("POST", f"/invoices/{ID}/book"),
      ("GET", f"/documents/{ID}/inline"),
    ]:
      res = await make_client(path, route_seeing_session(collab, seen), method).request(method, path)
      assert res.status_code == 403, path
      assert "INVOICER_ROUTE_NOT_ALLOWED" in res.text, path
    assert seen == []

  async def test_gives_a_scoped_route_the_company_scoped_session(self, collab: Collaborators, make_client: Any, scoped: Scoped) -> None:  # noqa: F811
    collab.role = "invoicer"
    seen: list[Any] = []
    path = f"/invoices/{ID}/send"
    res = await make_client(path, route_seeing_session(collab, seen), "POST").post(path)
    assert res.status_code == 200
    assert [call["company_id"] for call in scoped.calls] == [COMPANY]
    assert seen == [scoped.session]

  async def test_gives_finalize_mark_sent_and_the_archived_pdf_the_company_scoped_session_never_the_bare_service_role(
    self,
    collab: Collaborators,  # noqa: F811
    make_client: Any,  # noqa: F811
    scoped: Scoped,
  ) -> None:
    collab.role = "invoicer"
    for method, path in [("POST", f"/invoices/{ID}/finalize"), ("POST", f"/invoices/{ID}/mark-sent"), ("GET", f"/invoices/{ID}/archived-pdf")]:
      scoped.calls.clear()
      seen: list[Any] = []
      res = await make_client(path, route_seeing_session(collab, seen), method).request(method, path)
      assert res.status_code == 200, path
      assert [call["company_id"] for call in scoped.calls] == [COMPANY], path
      assert seen == [scoped.session], path

  async def test_reads_the_delivery_history_on_the_user_session_where_the_reader_checks_the_membership_itself(
    self,
    collab: Collaborators,  # noqa: F811
    make_client: Any,  # noqa: F811
    scoped: Scoped,
    session: AsyncSession,
  ) -> None:
    collab.role = "invoicer"
    seen: list[Any] = []
    path = f"/invoices/{ID}/deliveries"
    res = await make_client(path, route_seeing_session(collab, seen)).get(path)
    assert res.status_code == 200
    assert scoped.calls == []
    assert seen == [session]

  async def test_keeps_the_user_session_on_a_session_route(self, collab: Collaborators, make_client: Any, scoped: Scoped, session: AsyncSession) -> None:  # noqa: F811
    collab.role = "invoicer"
    seen: list[Any] = []
    res = await make_client("/invoices", route_seeing_session(collab, seen)).get("/invoices")
    assert res.status_code == 200
    assert scoped.calls == []
    assert seen == [session]

  async def test_changes_nothing_for_other_roles_or_a_role_the_resolution_did_not_report(
    self,
    collab: Collaborators,  # noqa: F811
    make_client: Any,  # noqa: F811
    scoped: Scoped,
    session: AsyncSession,
  ) -> None:
    path = f"/salary/runs/{ID}/underlag/pdf"
    for role in ["owner", "member", "viewer", None]:
      collab.role = role
      seen: list[Any] = []
      res = await make_client(path, route_seeing_session(collab, seen)).get(path)
      assert res.status_code == 200, role
      assert seen == [session], role
    assert scoped.calls == []
