"""Port of src/lib/api/__tests__/with-route-context-package-gate.test.ts: with_route_context's package start gate.

A session route that starts new work in a package (lib/modules/package-doors.ts) answers PACKAGE_OFF while the
company has the package switched off; every other route never asks. The gate (lib/modules/package-gate.ts) is
tenancy's (tenancy.api.07) and with_route_context asks it with lib/api/with-route-context.ts at the pin
(platform.delta.03): every case waits for it (needs_stub). Paths are Fortknox's, without Accounted's /api prefix.
"""

from typing import Any
from uuid import UUID

import pytest
from api.common.route_context import with_route_context
from api.tests.platform.test_with_route_context import COMPANY, Collaborators, _ok, collab, make_client  # noqa: F401 (fixtures)
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.companies.package_gate.package_start_refusal")]


class Gate:
  """A recorder over tenancy's package_start_refusal: None (the package is on) unless a refusal is queued."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.companies import package_gate  # type: ignore[attr-defined]

    self.module = package_gate
    self.calls: list[tuple[Any, UUID, str]] = []
    self.refusal: Any = None

    async def package_start_refusal(session: Any, company_id: UUID, package_id: str) -> Any:
      self.calls.append((session, company_id, package_id))
      refusal, self.refusal = self.refusal, None
      return refusal

    monkeypatch.setattr(package_gate, "package_start_refusal", package_start_refusal)


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> Gate:
  return Gate(monkeypatch)


class TestThePackageStartGate:
  async def test_refuses_a_start_route_with_package_off_in_swedish_with_where_to_switch_it_on_before_the_handler_runs(
    self,
    collab: Collaborators,  # noqa: F811
    make_client: Any,  # noqa: F811
    gate: Gate,
    session: AsyncSession,
  ) -> None:
    gate.refusal = gate.module.package_off_refusal("payroll", "turned_off_by_company")
    route = with_route_context("salary.runs.create", require_write=True)(_ok(collab))
    res = await make_client("/salary/runs", route, "POST").post("/salary/runs")
    body = res.json()
    assert res.status_code == 409
    assert body["error"]["code"] == "PACKAGE_OFF"
    assert body["error"]["message"].endswith("Slå på Lön under Anpassa.")
    assert body["error"]["details"]["package_id"] == "payroll"
    assert body["error"]["details"]["package_name"] == "Lön"
    assert collab.handler_calls == []
    assert gate.calls == [(session, COMPANY, "payroll")]

  async def test_matches_a_start_route_with_an_id_in_its_path_to_its_package(
    self,
    collab: Collaborators,  # noqa: F811
    make_client: Any,  # noqa: F811
    gate: Gate,
    session: AsyncSession,
  ) -> None:
    gate.refusal = gate.module.package_off_refusal("customer-invoices", "off_in_profile")
    path = "/invoices/6f1c2a40-0000-4000-8000-000000000001/convert"
    res = await make_client(path, with_route_context("invoice.convert", require_write=True)(_ok(collab)), "POST").post(path)
    assert res.status_code == 409
    assert gate.calls == [(session, COMPANY, "customer-invoices")]

  async def test_runs_a_start_route_when_its_package_is_on(self, collab: Collaborators, make_client: Any, gate: Gate) -> None:  # noqa: F811
    route = with_route_context("salary.runs.create", require_write=True)(_ok(collab))
    res = await make_client("/salary/runs", route, "POST").post("/salary/runs")
    assert res.status_code == 200
    assert len(collab.handler_calls) == 1

  async def test_never_asks_for_a_route_that_settles_what_is_open_or_a_read(self, collab: Collaborators, make_client: Any, gate: Gate) -> None:  # noqa: F811
    for method, path in [
      ("POST", "/salary/runs/run-1/book"),
      ("POST", "/invoices/inv-1/mark-paid"),
      ("GET", "/salary/runs"),
      ("POST", "/bookkeeping/journal-entries"),
    ]:
      await make_client(path, with_route_context("test")(_ok(collab)), method).request(method, path)
    assert gate.calls == []
    assert len(collab.handler_calls) == 4
