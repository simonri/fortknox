"""Port of src/app/api/v1/portfolio/overview/__tests__/route.test.ts (12).

The v1 door around the handler (withApiV1: API-key auth, the companies:read scope check, the envelopes) is the
public_api module's and still a stub, so every case that goes through GET /api/v1/portfolio/overview is needs_stub:
the three auth cases (with_api_v1) and the envelope assertions of the 400 and 200 cases (v1_validation_error, ok).
They request the route with real api_keys rows (sha256 of the key, as hashApiKey stored it), so they run unchanged
once public_api mounts the route. Until then the handler's own steps run as the TS exercised them through the route:
query validation (parse_portfolio_query; the v1 envelope renders each issue's path as `field`), the scope resolver
and overview calls (monkeypatched, as the TS mocked them) and the snake_case serialization of the data. One extra
case runs the scope and the overview for real.
"""

import hashlib
import re
import secrets
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.zod import ZodValidationError
from api.deadlines import service as deadlines
from api.models.user import User
from api.teams import portfolio
from api.teams.portfolio import (
  ParsedPortfolioQuery,
  PortfolioOverview,
  PortfolioOverviewFilters,
  ResolvedCompanyScope,
  ScopedCompany,
  exclude_companies,
  normalize_company_id,
  parse_portfolio_query,
  portfolio_overview_data,
  select_explicit_companies,
  split_ids,
)
from api.tests.tenancy.conftest import fake_while_stubbed, make_company, new_team
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

USER_ID = "0d1d0000-0000-4000-8000-000000000003"
COMPANY_A = "8fd5b1f4-0000-4000-8000-000000000001"
COMPANY_B = "8fd5b1f4-0000-4000-8000-000000000002"
COMPANY_C = "8fd5b1f4-0000-4000-8000-000000000003"
TEAM_ID = "2a7a9e8c-4c2e-4a68-9a1a-4f0f6f3f2a10"

V1_STUB = pytest.mark.needs_stub("api.public_v1.service.with_api_v1")
V1_VALIDATION_STUB = pytest.mark.needs_stub("api.public_v1.service.v1_validation_error")
V1_OK_STUB = pytest.mark.needs_stub("api.public_v1.service.ok")
ROUTE = "/api/v1/portfolio/overview"

SCOPE = ResolvedCompanyScope(
  companies=[ScopedCompany(COMPANY_A, "Acme AB", "556677-8899", "aktiebolag", "member", TEAM_ID)],
  truncated=True,
  remaining_company_ids=[COMPANY_C],
  unresolved=[COMPANY_B],
  dormant=[],
  team={"id": TEAM_ID, "name": "Siffra"},
)

DEADLINE = {"title": "Momsdeklaration", "dueDate": "2026-09-12", "taxDeadlineType": "moms_quarterly", "urgency": "overdue"}

OVERVIEW = PortfolioOverview(
  team={"id": TEAM_ID, "name": "Siffra"},
  summary={"companies": 1, "matched": 1, "unbooked_total": 11, "inbox_total": 3, "overdue": 1, "action_needed": 0},
  companies=[
    {
      "companyId": COMPANY_A,
      "name": "Acme AB",
      "orgNumber": "556677-8899",
      "clientNumber": "1042",
      "entityType": "aktiebolag",
      "role": "member",
      "teamId": TEAM_ID,
      "unbookedCount": 11,
      "inboxCount": 3,
      "nextDeadline": DEADLINE,
      "lastBookedDate": "2026-08-28",
      "deadlines": [DEADLINE],
    }
  ],
)


class Calls:
  def __init__(self) -> None:
    self.scope: list[tuple[Any, dict[str, Any]]] = []
    self.overview: list[tuple[Any, PortfolioOverviewFilters]] = []
    self.scope_result: ResolvedCompanyScope = SCOPE
    self.overview_result: PortfolioOverview = OVERVIEW


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
  recorded = Calls()

  async def resolve(session: Any, user_id: Any, **kwargs: Any) -> ResolvedCompanyScope:
    recorded.scope.append((user_id, kwargs))
    return recorded.scope_result

  async def fetch(session: Any, scope: ResolvedCompanyScope, filters: PortfolioOverviewFilters) -> PortfolioOverview:
    recorded.overview.append((scope, filters))
    return recorded.overview_result

  monkeypatch.setattr(portfolio, "resolve_company_scope", resolve)
  monkeypatch.setattr(portfolio, "fetch_portfolio_overview", fetch)
  return recorded


SNAKE_DEADLINE = {"title": "Momsdeklaration", "due_date": "2026-09-12", "tax_deadline_type": "moms_quarterly", "urgency": "overdue"}

SNAKE_DATA = {
  "team": {"id": TEAM_ID, "name": "Siffra"},
  "scope": {"truncated": True, "remaining_company_ids": [COMPANY_C], "unresolved": [COMPANY_B], "dormant": []},
  "summary": {"companies": 1, "matched": 1, "unbooked_total": 11, "inbox_total": 3, "overdue": 1, "action_needed": 0},
  "companies": [
    {
      "company_id": COMPANY_A,
      "name": "Acme AB",
      "org_number": "556677-8899",
      "client_number": "1042",
      "entity_type": "aktiebolag",
      "role": "member",
      "team_id": TEAM_ID,
      "unbooked_count": 11,
      "inbox_count": 3,
      "next_deadline": SNAKE_DEADLINE,
      "last_booked_date": "2026-08-28",
      "deadlines": [SNAKE_DEADLINE],
    }
  ],
}


async def api_key(session: AsyncSession, user: User, scopes: list[str]) -> str:
  """A live API key of the user's (an api_keys row keyed by sha256 of the key, as hashApiKey stored it)."""
  company = await make_company(session, user, name="Nyckel AB")
  key = f"gnubok_sk_{secrets.token_urlsafe(24)}"
  await session.execute(
    text("""
      INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes)
      VALUES (:u, :c, :h, :p, 'Byrå key', CAST(:s AS text[]))
    """),
    {"u": user.id, "c": company, "h": hashlib.sha256(key.encode()).hexdigest(), "p": key[:14], "s": scopes},
  )
  return key


async def get_overview(client: httpx.AsyncClient, key: str | None, query: dict[str, str] | None = None) -> httpx.Response:
  headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
  return await client.get(ROUTE, params=query or {}, headers=headers)


def parsed(query: dict[str, str]) -> ParsedPortfolioQuery:
  result = parse_portfolio_query(query)
  assert isinstance(result, ParsedPortfolioQuery), result
  return result


def issue_fields(query: dict[str, str]) -> list[str]:
  result = parse_portfolio_query(query)
  if isinstance(result, ZodValidationError):
    return [str(i.path[0]) for i in result.issues]
  assert isinstance(result, list), result
  return [str(i["path"][0]) for i in result]


class TestPortfolioOverview:
  @V1_STUB
  @pytest.mark.asyncio
  async def test_returns_401_when_the_key_does_not_validate(self, client: httpx.AsyncClient, calls: Calls) -> None:
    res = await get_overview(client, f"gnubok_sk_{secrets.token_urlsafe(24)}")
    assert res.status_code == 401
    assert calls.scope == []

  @V1_STUB
  @pytest.mark.asyncio
  async def test_returns_401_for_a_missing_bearer_token(self, client: httpx.AsyncClient, calls: Calls) -> None:
    res = await get_overview(client, None)
    assert res.status_code == 401
    assert calls.scope == []

  @V1_STUB
  @pytest.mark.asyncio
  async def test_returns_403_without_companies_read(self, client: httpx.AsyncClient, session: AsyncSession, user: User, calls: Calls) -> None:
    key = await api_key(session, user, ["invoices:read"])
    res = await get_overview(client, key)
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "INSUFFICIENT_SCOPE"
    assert calls.scope == []

  @pytest.mark.parametrize("value", ["0", "366", "abc", "7.5"])
  def test_returns_400_for_deadline_within_days(self, value: str) -> None:
    assert issue_fields({"deadline_within_days": value}) == ["deadline_within_days"]

  def test_returns_400_for_an_unknown_deadline_kind_a_negative_min_unbooked_and_a_bad_team_flag(self) -> None:
    for query in ({"deadline_kind": "moms"}, {"min_unbooked": "-1"}, {"team": "yes"}):
      assert issue_fields(query), query

  def test_returns_400_for_a_malformed_company_id_naming_the_field(self) -> None:
    result = parse_portfolio_query({"companies": f"{COMPANY_A},acme"})
    assert isinstance(result, list)
    assert len(result) == 1
    assert result[0]["path"] == ["companies"]
    assert "acme" in result[0]["message"]
    assert issue_fields({"exclude": "nope"}) == ["exclude"]

  def test_trims_ids_as_string_prototype_trim_does(self) -> None:
    """Not a TS case: pins splitIds / scope-utils to String.prototype.trim. JS strips a BOM, so the id is valid;
    it keeps U+001C and U+0085 (str.strip would drop them), so the id stays malformed."""
    assert split_ids(f"\ufeff{COMPANY_A}\ufeff, ,\u00a0") == [COMPANY_A]
    assert parsed({"companies": f"{COMPANY_A}\ufeff"}).selector == [COMPANY_A]
    for junk in ("\x1c", "\x85"):
      assert split_ids(f"{COMPANY_A}{junk}") == [f"{COMPANY_A}{junk}"]
      assert issue_fields({"companies": f"{COMPANY_A}{junk}"}) == ["companies"]
      assert issue_fields({"exclude": f"{junk}{COMPANY_A}"}) == ["exclude"]
    assert normalize_company_id(f"\ufeff{COMPANY_A.upper()}") == COMPANY_A.lower()
    assert normalize_company_id(f"{COMPANY_A}\x1d") is None
    company = SimpleNamespace(company_id=COMPANY_A)
    assert select_explicit_companies([f"\ufeff{COMPANY_A}"], {COMPANY_A.lower(): company}) == ([company], [])
    assert select_explicit_companies([f"{COMPANY_A}\x85"], {COMPANY_A.lower(): company}) == ([], [f"{COMPANY_A}\x85"])
    assert exclude_companies([company], [f"\ufeff{COMPANY_A}"]) == []
    assert exclude_companies([company], [f"{COMPANY_A}\x1e"]) == [company]

  def test_returns_400_when_team_true_is_combined_with_an_explicit_companies_list(self) -> None:
    assert issue_fields({"team": "true", "companies": COMPANY_A}) == ["team"]

  @pytest.mark.asyncio
  async def test_resolves_the_default_scope_with_no_filters_and_serializes_in_snake_case(self, calls: Calls) -> None:
    data = await portfolio_overview_data(None, USER_ID, parsed({}), None)  # type: ignore[arg-type]
    assert calls.scope == [(USER_ID, {"companies": "all"})]
    assert calls.overview == [(SCOPE, PortfolioOverviewFilters())]
    assert data == SNAKE_DATA

  @pytest.mark.asyncio
  async def test_passes_an_explicit_companies_list_exclude_and_every_filter_through(self, calls: Calls) -> None:
    query = {
      "companies": f" {COMPANY_B}, {COMPANY_A},,",
      "exclude": COMPANY_C,
      "deadline_kind": "vat",
      "deadline_within_days": "7",
      "min_unbooked": "5",
      "min_inbox": "1",
    }
    await portfolio_overview_data(None, USER_ID, parsed(query), None)  # type: ignore[arg-type]
    assert calls.scope == [(USER_ID, {"companies": [COMPANY_B, COMPANY_A], "exclude": [COMPANY_C]})]
    assert calls.overview[0][1] == PortfolioOverviewFilters(deadline_kind="vat", deadline_within_days=7, min_unbooked=5, min_inbox=1)

  @pytest.mark.asyncio
  async def test_passes_the_key_company_allowlist_to_the_resolver_as_restrict_to(self, calls: Calls) -> None:
    await portfolio_overview_data(None, USER_ID, parsed({"team": "true"}), [COMPANY_A, COMPANY_B])  # type: ignore[arg-type]
    assert calls.scope == [(USER_ID, {"companies": "team", "restrict_to": [COMPANY_A, COMPANY_B]})]

  @pytest.mark.asyncio
  async def test_team_true_selects_the_byra_team_scope(self, calls: Calls) -> None:
    await portfolio_overview_data(None, USER_ID, parsed({"team": "true"}), None)  # type: ignore[arg-type]
    assert calls.scope == [(USER_ID, {"companies": "team"})]

  @pytest.mark.asyncio
  async def test_serializes_an_empty_scope_with_null_team_and_no_rows(self, calls: Calls) -> None:
    calls.scope_result = ResolvedCompanyScope(companies=[], truncated=False, remaining_company_ids=[], unresolved=[], dormant=[], team=None)
    calls.overview_result = PortfolioOverview(
      team=None, summary={"companies": 0, "matched": 0, "unbooked_total": 0, "inbox_total": 0, "overdue": 0, "action_needed": 0}, companies=[]
    )
    data = await portfolio_overview_data(None, USER_ID, parsed({"team": "true"}), None)  # type: ignore[arg-type]
    assert data["team"] is None
    assert data["companies"] == []
    assert data["scope"] == {"truncated": False, "remaining_company_ids": [], "unresolved": [], "dormant": []}

  @pytest.mark.asyncio
  async def test_reports_companies_paused_by_the_multi_user_seat_gate_in_scope_dormant_never_as_rows(self, calls: Calls) -> None:
    calls.scope_result = ResolvedCompanyScope(
      companies=SCOPE.companies,
      truncated=SCOPE.truncated,
      remaining_company_ids=SCOPE.remaining_company_ids,
      unresolved=SCOPE.unresolved,
      dormant=[COMPANY_B],
      team=SCOPE.team,
    )
    data = await portfolio_overview_data(None, USER_ID, parsed({}), None)  # type: ignore[arg-type]
    assert data["scope"]["dormant"] == [COMPANY_B]
    assert COMPANY_B not in [row["company_id"] for row in data["companies"]]


@pytest.mark.asyncio
class TestPortfolioOverviewEnvelopes:
  """The v1 envelopes the TS asserted on the route's responses: 400 VALIDATION_ERROR with each issue's path as
  details.issues[].field, and the 200 {data, meta.request_id} envelope. They are public_api's (v1ValidationError, ok)."""

  @V1_VALIDATION_STUB
  @pytest.mark.parametrize("value", ["0", "366", "abc", "7.5"])
  async def test_returns_400_for_deadline_within_days(self, value: str, client: httpx.AsyncClient, session: AsyncSession, user: User, calls: Calls) -> None:
    res = await get_overview(client, await api_key(session, user, ["companies:read"]), {"deadline_within_days": value})
    assert res.status_code == 400
    body = res.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["details"]["issues"][0]["field"] == "deadline_within_days"
    assert calls.scope == []

  @V1_VALIDATION_STUB
  async def test_returns_400_for_an_unknown_deadline_kind_a_negative_min_unbooked_and_a_bad_team_flag(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, calls: Calls
  ) -> None:
    key = await api_key(session, user, ["companies:read"])
    for query in ({"deadline_kind": "moms"}, {"min_unbooked": "-1"}, {"team": "yes"}):
      res = await get_overview(client, key, query)
      assert res.status_code == 400, query

  @V1_VALIDATION_STUB
  async def test_returns_400_for_a_malformed_company_id_naming_the_field(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, calls: Calls
  ) -> None:
    key = await api_key(session, user, ["companies:read"])
    res = await get_overview(client, key, {"companies": f"{COMPANY_A},acme"})
    assert res.status_code == 400
    issues = res.json()["error"]["details"]["issues"]
    assert [issue["field"] for issue in issues] == ["companies"]
    assert set(issues[0]) == {"field", "message"}
    assert "acme" in issues[0]["message"]

    res2 = await get_overview(client, key, {"exclude": "nope"})
    assert res2.status_code == 400
    assert res2.json()["error"]["details"]["issues"][0]["field"] == "exclude"

  @V1_VALIDATION_STUB
  async def test_returns_400_when_team_true_is_combined_with_an_explicit_companies_list(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, calls: Calls
  ) -> None:
    res = await get_overview(client, await api_key(session, user, ["companies:read"]), {"team": "true", "companies": COMPANY_A})
    assert res.status_code == 400
    assert res.json()["error"]["details"]["issues"][0]["field"] == "team"

  @V1_OK_STUB
  async def test_resolves_the_default_scope_and_answers_the_ok_envelope(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, calls: Calls
  ) -> None:
    res = await get_overview(client, await api_key(session, user, ["companies:read"]))
    assert res.status_code == 200
    assert [(str(user_id), kwargs) for user_id, kwargs in calls.scope] == [(str(user.id), {"companies": "all"})]
    body = res.json()
    assert re.match(r"^req_", body["meta"]["request_id"])
    # Typed handle (lib/handles, added by withApiV1) beside the unchanged id; team_id stays a plain UUID.
    assert body["data"] == {**SNAKE_DATA, "team": {"id": TEAM_ID, "handle": "team_2a7a9e8c4c2e4a689a1a4f0f6f3f2a10", "name": "Siffra"}}

  @V1_OK_STUB
  async def test_serializes_an_empty_scope_with_null_team_and_no_rows(self, client: httpx.AsyncClient, session: AsyncSession, user: User, calls: Calls) -> None:
    calls.scope_result = ResolvedCompanyScope(companies=[], truncated=False, remaining_company_ids=[], unresolved=[], dormant=[], team=None)
    calls.overview_result = PortfolioOverview(
      team=None, summary={"companies": 0, "matched": 0, "unbooked_total": 0, "inbox_total": 0, "overdue": 0, "action_needed": 0}, companies=[]
    )
    res = await get_overview(client, await api_key(session, user, ["companies:read"]), {"team": "true"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["team"] is None
    assert data["companies"] == []
    assert data["scope"] == {"truncated": False, "remaining_company_ids": [], "unresolved": [], "dormant": []}


@pytest.mark.asyncio
class TestPortfolioScopeAndOverview:
  """Not a TS case (scope.ts and overview.ts have their own tests in tenancy.api.04): the real resolver and overview
  over database rows, so the SQL is exercised."""

  async def test_scopes_to_memberships_and_filters_by_deadline_kind(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_while_stubbed(monkeypatch, deadlines, "days_until_deadline", lambda d: (date.fromisoformat(d) - date.today()).days, "2026-01-01")
    team_id = await new_team(session, user, kind="byra", name="Siffra")
    acme: UUID = await make_company(session, user, name="Acme AB", team_id=team_id)
    beta: UUID = await make_company(session, user, name="Beta AB", active=False)
    archived: UUID = await make_company(session, user, name="Gamla AB", active=False)
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})
    due = date.today() + timedelta(days=5)
    await session.execute(
      text("""
        INSERT INTO deadlines (company_id, user_id, title, due_date, deadline_type, tax_deadline_type, status, source)
        VALUES (:c, :u, 'Momsdeklaration', :d, 'tax', 'moms_quarterly', 'upcoming', 'system')
      """),
      {"c": acme, "u": user.id, "d": due},
    )

    scope = await portfolio.resolve_company_scope(session, user.id, companies="all")
    assert [c.company_id for c in scope.companies] == [str(acme), str(beta)]
    assert scope.team == {"id": str(team_id), "name": "Siffra"}

    team_scope = await portfolio.resolve_company_scope(session, user.id, companies="team")
    assert [c.company_id for c in team_scope.companies] == [str(acme)]

    explicit = await portfolio.resolve_company_scope(session, user.id, companies=[str(beta), str(archived), "nope"])
    assert [c.company_id for c in explicit.companies] == [str(beta)]
    assert explicit.unresolved == [str(archived), "nope"]

    overview = await portfolio.fetch_portfolio_overview(session, scope, PortfolioOverviewFilters(deadline_kind="vat", deadline_within_days=7))
    assert [row["companyId"] for row in overview.companies] == [str(acme)]
    assert overview.companies[0]["deadlines"][0]["taxDeadlineType"] == "moms_quarterly"
    assert overview.summary["companies"] == 2
    assert overview.summary["matched"] == 1
    assert overview.summary["action_needed"] == 1

  async def test_an_empty_key_allowlist_admits_no_company(self, session: AsyncSession, user: User) -> None:
    acme: UUID = await make_company(session, user, name="Acme AB")
    scope = await portfolio.resolve_company_scope(session, user.id, companies="all", restrict_to=[])
    assert scope.companies == []
    explicit = await portfolio.resolve_company_scope(session, user.id, companies=[str(acme)], restrict_to=[])
    assert explicit.companies == []
    assert explicit.unresolved == [str(acme)]
