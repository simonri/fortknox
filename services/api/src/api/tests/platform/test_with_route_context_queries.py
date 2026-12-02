"""Port of src/lib/api/__tests__/with-route-context-queries.test.ts: the database round trips one request costs before
its handler runs, with the real company resolution (api.companies.active_company) and the real write guard
(api.auth.service.require_write_permission). The TS counted the PostgREST calls of a client; here the two reads are
counted where they happen: the resolution's query (`_resolve`) and the guard's company_members role read
(`_select_role`).

A write route used to pay two: the resolution, then a company_members select for the role. The resolver reports the
role, so it pays one; the 403 for a viewer is unchanged. The "database without the role column" cases are the old
cost, which is also what a resolution that reports no role pays: never a failure, just no saving.
"""

from typing import Any
from uuid import UUID

import pytest
from api.auth import service as auth_service
from api.common.route_context import with_route_context
from api.companies import active_company
from api.companies import service as companies_service
from api.tests.platform.test_with_route_context import COMPANY, REQUEST_ID, Collaborators, _ok, collab, make_client  # noqa: F401 (fixtures)
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

ROUTE_CONTEXT_AT_PIN = behind_pin("files", "src/lib/api/with-route-context.ts", "the role the resolver reported spares the guard its read")
ACTIVE_COMPANY_AT_PIN = behind_pin("files", "src/lib/company/active-company.ts", "the resolver reports the caller's role")
REQUIRE_WRITE_AT_PIN = behind_pin("files", "src/lib/auth/require-write.ts", "the viewer's 403 in the FORBIDDEN envelope with ROLE_READ_ONLY")

REAL_REQUIRE_WRITE = auth_service.require_write_permission


def resolved(role: str) -> Any:
  """The resolver row as the migrated database returns it."""
  return active_company.GatedActiveCompany(COMPANY, "sv", False, False, role=role)  # type: ignore[call-arg]


def resolved_without_role() -> Any:
  """The same row from a resolution that reports no role."""
  return active_company.GatedActiveCompany(COMPANY, "sv", False, False)


class Database:
  def __init__(self) -> None:
    self.calls: list[str] = []
    self.row: Any = None
    self.member_role: str | None = None

  async def resolve(self, session: AsyncSession, user_id: UUID, *, gated: bool, grace_days: int) -> Any:
    self.calls.append("rpc:resolve_active_company_gated" if gated else "rpc:resolve_active_company")
    return self.row

  async def select_role(self, session: AsyncSession, company_id: UUID, user_id: UUID) -> str | None:
    self.calls.append("from:company_members")
    return self.member_role


@pytest.fixture
def db(collab: Collaborators, monkeypatch: pytest.MonkeyPatch) -> Database:  # noqa: F811 (fixture)
  d = Database()
  monkeypatch.setattr(companies_service, "get_active_company_id", active_company.get_active_company_id)
  monkeypatch.setattr(auth_service, "require_write_permission", REAL_REQUIRE_WRITE)
  monkeypatch.setattr(active_company, "_resolve", d.resolve)
  monkeypatch.setattr(active_company, "is_multi_user_enforced", lambda: False)
  monkeypatch.setattr(auth_service, "_select_role", d.select_role)
  return d


def write_route(collab: Collaborators) -> Any:  # noqa: F811
  return with_route_context("test.write", require_write=True)(_ok(collab))


class TestDatabaseRoundTripsBeforeTheHandler:
  @ROUTE_CONTEXT_AT_PIN
  @ACTIVE_COMPANY_AT_PIN
  @pytest.mark.asyncio
  async def test_a_write_route_by_a_member_costs_one_query_and_reaches_the_handler(self, collab: Collaborators, db: Database, make_client: Any) -> None:  # noqa: F811
    db.row = resolved("member")
    res = await make_client("/api/test", write_route(collab), "POST").post("/api/test")
    assert res.status_code == 200
    assert len(collab.handler_calls) == 1
    assert db.calls == ["rpc:resolve_active_company"]

  @ROUTE_CONTEXT_AT_PIN
  @ACTIVE_COMPANY_AT_PIN
  @pytest.mark.asyncio
  @pytest.mark.parametrize("role", ["owner", "admin"])
  async def test_a_write_route_by_an_owner_or_admin_costs_one_query(self, collab: Collaborators, db: Database, make_client: Any, role: str) -> None:  # noqa: F811
    db.row = resolved(role)
    res = await make_client("/api/test", write_route(collab), "POST").post("/api/test")
    assert res.status_code == 200
    assert db.calls == ["rpc:resolve_active_company"]

  @ROUTE_CONTEXT_AT_PIN
  @ACTIVE_COMPANY_AT_PIN
  @REQUIRE_WRITE_AT_PIN
  @pytest.mark.asyncio
  async def test_a_write_route_by_a_viewer_is_refused_with_the_same_403_in_one_query(self, collab: Collaborators, db: Database, make_client: Any) -> None:  # noqa: F811
    db.row = resolved("viewer")
    res = await make_client("/api/test", write_route(collab), "POST").post("/api/test")
    assert res.status_code == 403
    error = res.json()["error"]
    assert error["code"] == "FORBIDDEN"
    assert error["message"] == "Du har endast läsbehörighet i detta företag."
    assert error["details"]["code"] == "ROLE_READ_ONLY"
    assert REQUEST_ID.match(res.headers["x-request-id"])
    assert collab.handler_calls == []
    assert db.calls == ["rpc:resolve_active_company"]

  @ROUTE_CONTEXT_AT_PIN
  @ACTIVE_COMPANY_AT_PIN
  @pytest.mark.asyncio
  async def test_the_seat_gated_resolver_reports_the_role_the_same_way(
    self,
    collab: Collaborators,  # noqa: F811
    db: Database,
    make_client: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
  ) -> None:
    monkeypatch.setattr(active_company, "is_multi_user_enforced", lambda: True)
    db.row = resolved("viewer")
    res = await make_client("/api/test", write_route(collab), "POST").post("/api/test")
    assert res.status_code == 403
    assert db.calls == ["rpc:resolve_active_company_gated"]

  @pytest.mark.asyncio
  async def test_without_the_role_a_member_still_writes_after_a_company_members_read(self, collab: Collaborators, db: Database, make_client: Any) -> None:  # noqa: F811
    db.row = resolved_without_role()
    db.member_role = "member"
    res = await make_client("/api/test", write_route(collab), "POST").post("/api/test")
    assert res.status_code == 200
    assert db.calls == ["rpc:resolve_active_company", "from:company_members"]

  @pytest.mark.asyncio
  async def test_without_the_role_a_viewer_is_still_refused_with_403_after_a_company_members_read(
    self,
    collab: Collaborators,  # noqa: F811
    db: Database,
    make_client: Any,  # noqa: F811
  ) -> None:
    db.row = resolved_without_role()
    db.member_role = "viewer"
    res = await make_client("/api/test", write_route(collab), "POST").post("/api/test")
    assert res.status_code == 403
    assert db.calls == ["rpc:resolve_active_company", "from:company_members"]

  @ACTIVE_COMPANY_AT_PIN
  @pytest.mark.asyncio
  async def test_a_read_route_costs_one_query_as_before(self, collab: Collaborators, db: Database, make_client: Any) -> None:  # noqa: F811
    db.row = resolved("viewer")
    res = await make_client("/api/test", with_route_context("test.read")(_ok(collab))).get("/api/test")
    assert res.status_code == 200
    assert db.calls == ["rpc:resolve_active_company"]
