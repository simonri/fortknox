"""Port of src/lib/api/__tests__/with-route-context-company-resolution.test.ts: what with_route_context answers when
the active company cannot be resolved.

The real resolver (api.companies.active_company.get_active_company_id) runs; only its query (`_resolve`) answers as
the test says, where the TS stubbed the resolver RPC's answer. RESOLVER_FAILURES were the shapes postgrest-js handed
back when the RPC failed in production; here they are the database errors the query raises in their place.
"""

from typing import Any
from uuid import UUID

import pytest
from api.common.route_context import with_route_context
from api.companies import active_company
from api.companies import service as companies_service
from api.tests.platform.test_with_route_context import COMPANY, REQUEST_ID, Collaborators, _ok, collab, make_client  # noqa: F401 (fixtures)
from api.tests.port_manifest import behind_pin
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

ROUTE_CONTEXT_AT_PIN = behind_pin("files", "src/lib/api/with-route-context.ts", "TRANSIENT_ERROR for a failed resolution, the role in the context")
ACTIVE_COMPANY_AT_PIN = behind_pin("files", "src/lib/company/active-company.ts", "the resolver reports the caller's role")

RESOLVER_FAILURES: list[tuple[str, Exception]] = [
  ("a connection that got no answer", OperationalError("SELECT ...", {}, Exception("connection refused"))),
  ("a connection closed under the query", InterfaceError("SELECT ...", {}, Exception("connection is closed"))),
  ("a server that went away mid-query", OperationalError("SELECT ...", {}, Exception("server closed the connection unexpectedly"))),
  ("a database still starting up", DBAPIError("SELECT ...", {}, Exception("the database system is starting up"))),
]


class Resolver:
  def __init__(self) -> None:
    self.calls: list[UUID] = []
    self.answer: Any = None

  async def __call__(self, session: AsyncSession, user_id: UUID, *, gated: bool, grace_days: int) -> Any:
    self.calls.append(user_id)
    if isinstance(self.answer, Exception):
      raise self.answer
    return self.answer


@pytest.fixture
def resolver(collab: Collaborators, monkeypatch: pytest.MonkeyPatch) -> Resolver:  # noqa: F811 (fixture)
  r = Resolver()
  # The real resolver in place of the collaborators' recorder, over a stubbed query.
  monkeypatch.setattr(companies_service, "get_active_company_id", active_company.get_active_company_id)
  monkeypatch.setattr(active_company, "_resolve", r)
  r.answer = active_company.GatedActiveCompany(COMPANY, "sv", False, False)
  return r


class TestResolvingTheActiveCompany:
  @pytest.mark.asyncio
  async def test_answers_401_and_resolves_nothing_for_a_caller_who_is_not_signed_in(self, collab: Collaborators, resolver: Resolver, make_client: Any) -> None:  # noqa: F811
    collab.user = None
    client = make_client("/api/test", with_route_context("test.company")(_ok(collab)))
    res = await client.get("/api/test")
    assert res.status_code == 401
    assert resolver.calls == []
    assert collab.handler_calls == []

  @ROUTE_CONTEXT_AT_PIN
  @ACTIVE_COMPANY_AT_PIN
  @pytest.mark.asyncio
  async def test_runs_the_handler_in_the_company_the_resolver_answered(self, collab: Collaborators, resolver: Resolver, make_client: Any) -> None:  # noqa: F811
    resolver.answer = active_company.GatedActiveCompany(COMPANY, "sv", False, False, role="owner")  # type: ignore[call-arg]
    client = make_client("/api/test", with_route_context("test.company")(_ok(collab)))
    res = await client.get("/api/test")
    assert res.status_code == 200
    [ctx] = collab.handler_calls
    assert (ctx.company_id, ctx.role) == (COMPANY, "owner")

  @pytest.mark.asyncio
  async def test_answers_company_context_missing_400_to_a_user_who_has_no_company(self, collab: Collaborators, resolver: Resolver, make_client: Any) -> None:  # noqa: F811
    resolver.answer = active_company.GatedActiveCompany(None, None, True, False)
    client = make_client("/api/test", with_route_context("test.company")(_ok(collab)))
    res = await client.get("/api/test")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "COMPANY_CONTEXT_MISSING"
    assert collab.handler_calls == []

  @ROUTE_CONTEXT_AT_PIN
  @pytest.mark.asyncio
  @pytest.mark.parametrize(("label", "error"), RESOLVER_FAILURES, ids=[label for label, _ in RESOLVER_FAILURES])
  async def test_answers_transient_error_503_not_valj_ett_foretag_when_the_resolution_fails(
    self,
    collab: Collaborators,  # noqa: F811
    resolver: Resolver,
    make_client: Any,  # noqa: F811
    label: str,
    error: Exception,
  ) -> None:
    resolver.answer = error
    client = make_client("/api/test", with_route_context("test.company")(_ok(collab)))
    res = await client.get("/api/test")
    body = res.json()
    assert res.status_code == 503
    assert body["error"]["code"] == "TRANSIENT_ERROR"
    assert REQUEST_ID.match(body["error"]["requestId"])
    assert body["error"]["requestId"] == res.headers["x-request-id"]
    # No other company is tried in its place: the resolver is asked once and the handler never runs.
    assert len(resolver.calls) == 1
    assert collab.handler_calls == []
