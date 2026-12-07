"""The ported RLS helpers and tenancy's python_service RPCs (module gate, tenancy):

- api.companies.permissions agrees with the SQL helpers that kept triggers still call (user_company_ids,
  user_is_company_admin, caller_can_write_company, user_is_team_admin) for every role, a stranger and an archived
  company, the invoicer refused by both shared checks (tenancy.delta.08), and user_team_ids (dropped from SQL)
  matches its definition: created teams UNION member teams.
- ensure_user_team, list_company_accounts, record_company_fact and revert_company_fact behave as their SQL did.
- The scope's write guard refuses an ORM flush of another company's CompanyScoped row (the WITH CHECK half).
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
from api.companies import permissions
from api.companies.accounts import list_company_accounts
from api.companies.facts import CompanyFactNotFound, FactAssertion, record_company_fact, revert_company_fact
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.platform import ShiftPremiumRule
from api.teams.service import NotAuthenticated, ensure_user_team
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROLES = ["owner", "admin", "member", "viewer", "invoicer", None]


async def _sql(session: AsyncSession, user_id: UUID, sql: str, **params: object) -> object:
  async with as_user(session, user_id):
    return (await session.execute(text(sql), params)).scalar_one()


@pytest.mark.parametrize("role", ROLES)
async def test_the_company_predicates_agree_with_the_kept_sql_helpers(session: AsyncSession, role: str | None) -> None:
  owner = await insert_user(session)
  company_id = await insert_company(session, owner)
  await insert_company_member(session, company_id, owner, "owner")
  user_id = owner if role == "owner" else await insert_user(session)
  if role not in ("owner", None):
    await insert_company_member(session, company_id, user_id, role)

  sql_member = await _sql(session, user_id, "SELECT :c IN (SELECT public.user_company_ids())", c=company_id)
  sql_admin = await _sql(session, user_id, "SELECT public.user_is_company_admin(:c)", c=company_id)
  sql_write = await _sql(session, user_id, "SELECT public.caller_can_write_company(:c)", c=company_id)

  # An invoicer is no member to the shared checks (20261027130000): the role reads only what invoicing grants it.
  assert await permissions.is_company_member(session, company_id, user_id) is sql_member is (role not in (None, "invoicer"))
  assert (company_id in await permissions.user_company_ids(session, user_id)) is sql_member
  assert await permissions.user_is_company_admin(session, company_id, user_id) is sql_admin is (role in ("owner", "admin"))
  assert await permissions.caller_can_write_company(session, company_id, user_id) is sql_write is (role in ("owner", "admin", "member"))
  # Without an explicit user, the transaction's caller is the one asked about.
  async with as_user(session, user_id):
    assert await permissions.user_is_company_admin(session, company_id) is sql_admin


async def test_an_archived_company_is_no_longer_among_the_members_companies(session: AsyncSession) -> None:
  s = await seed_company(session)
  await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": s.company_id})
  assert await permissions.is_company_member(session, s.company_id, s.user_id) is False
  assert s.company_id not in await permissions.user_company_ids(session, s.user_id)
  assert await _sql(session, s.user_id, "SELECT :c IN (SELECT public.user_company_ids())", c=s.company_id) is False
  # caller_can_write_company has no archived filter (the migration-reset triggers keep their own message).
  assert await permissions.caller_can_write_company(session, s.company_id, s.user_id) is True
  assert await permissions.caller_can_write_company(session, None, s.user_id) is False


async def _team(session: AsyncSession, created_by: UUID) -> UUID:
  return (await session.execute(text("INSERT INTO teams (name, created_by, kind) VALUES ('Byrån', :u, 'byra') RETURNING id"), {"u": created_by})).scalar_one()


@pytest.mark.parametrize("role", ["owner", "admin", "member", "creator", None])
async def test_the_team_predicates(session: AsyncSession, role: str | None) -> None:
  founder = await insert_user(session)
  user_id = founder if role == "creator" else await insert_user(session)
  team_id = await _team(session, founder)
  if role in ("owner", "admin", "member"):
    await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, :r)"), {"t": team_id, "u": user_id, "r": role})

  sql_admin = await _sql(session, user_id, "SELECT public.user_is_team_admin(:t)", t=team_id)
  assert await permissions.user_is_team_admin(session, team_id, user_id) is sql_admin is (role in ("owner", "admin", "creator"))
  assert (team_id in await permissions.user_team_ids(session, user_id)) is (role is not None)


# ── ensure_user_team ──────────────────────────────────────────────────────────────────────────────────────────


async def test_ensure_user_team_creates_the_personal_team_once(session: AsyncSession) -> None:
  user_id = await insert_user(session)
  first = await ensure_user_team(session, user_id)
  assert await ensure_user_team(session, user_id) == first
  team = (await session.execute(text("SELECT name, kind, created_by FROM teams WHERE id = :t"), {"t": first})).one()
  assert tuple(team) == ("Personal", "personal", user_id)
  role = (await session.execute(text("SELECT role FROM team_members WHERE team_id = :t AND user_id = :u"), {"t": first, "u": user_id})).scalar_one()
  assert role == "owner"


async def test_ensure_user_team_never_returns_a_byra_team(session: AsyncSession) -> None:
  user_id = await insert_user(session)
  byra = await _team(session, user_id)
  await session.execute(text("INSERT INTO team_members (team_id, user_id, role) VALUES (:t, :u, 'owner')"), {"t": byra, "u": user_id})
  assert await ensure_user_team(session, user_id) != byra


async def test_ensure_user_team_refuses_without_a_user(session: AsyncSession) -> None:
  with pytest.raises(NotAuthenticated, match="Not authenticated"):
    await ensure_user_team(session, None)


# ── list_company_accounts ─────────────────────────────────────────────────────────────────────────────────────


async def test_list_company_accounts_filters_and_orders_like_the_rpc(session: AsyncSession) -> None:
  s = await seed_company(session)
  other = await seed_company(session)
  for company, number, cls, active in ((s, "3001", 3, True), (s, "1930", 1, True), (s, "1910", 1, False), (other, "1510", 1, True)):
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
        VALUES (:u, :c, :n, 'Konto', :cls, 'asset', 'debit', :a)
      """),
      {"u": company.user_id, "c": company.company_id, "n": number, "cls": cls, "a": active},
    )
  mine = [a["account_number"] for a in await list_company_accounts(session, s.company_id) if a["account_number"] in ("3001", "1930", "1910")]
  assert mine == ["1930", "3001"]
  everything = [a["account_number"] for a in await list_company_accounts(session, s.company_id, active_only=False, account_class=1)]
  assert "1910" in everything and "1930" in everything and "3001" not in everything and "1510" not in everything
  assert await list_company_accounts(session, uuid4()) == []


# ── record / revert company_fact ──────────────────────────────────────────────────────────────────────────────


def _fact(company_id: UUID, subject: UUID, value: object, **kw: object) -> FactAssertion:
  base: dict = {
    "company_id": company_id,
    "subject_kind": "company",
    "subject_id": subject,
    "predicate": "fiscal_year_end",
    "value": value,
    "value_text": str(value),
    "single_valued": True,
    "source_kind": "registry",
  }
  return FactAssertion(**{**base, **kw})


async def _row(session: AsyncSession, fact_id: UUID) -> object:
  return (
    await session.execute(
      text("SELECT rank, sys_to, supersedes_id, sources, rationale, deprecation_reason, value FROM company_facts WHERE id = :i"), {"i": fact_id}
    )
  ).one()


async def test_recording_the_same_reading_twice_adds_evidence_once_per_page(session: AsyncSession) -> None:
  s = await seed_company(session)
  doc = str(uuid4())
  first = await record_company_fact(session, _fact(s.company_id, s.company_id, "12-31", evidence={"document_id": doc, "page": 1}))
  again = await record_company_fact(session, _fact(s.company_id, s.company_id, "12-31", evidence={"document_id": doc, "page": 1}))
  page2 = await record_company_fact(session, _fact(s.company_id, s.company_id, "12-31", evidence={"document_id": doc, "page": 2}))
  assert first == again == page2
  assert (await _row(session, first)).sources == [{"document_id": doc, "page": 1}, {"document_id": doc, "page": 2}]


async def test_a_new_single_valued_reading_supersedes_the_overlapping_one(session: AsyncSession) -> None:
  s = await seed_company(session)
  old = await record_company_fact(session, _fact(s.company_id, s.company_id, "12-31", valid_from=date(2024, 1, 1)))
  new = await record_company_fact(session, _fact(s.company_id, s.company_id, "06-30", valid_from=date(2025, 1, 1)))
  assert new != old
  assert (await _row(session, old)).sys_to is not None
  new_row = await _row(session, new)
  assert (new_row.supersedes_id, new_row.sources, new_row.sys_to) == (old, [], None)


async def test_a_multi_valued_reading_closes_nothing(session: AsyncSession) -> None:
  s = await seed_company(session)
  a = await record_company_fact(session, _fact(s.company_id, s.company_id, "a", single_valued=False, predicate="trade_name"))
  b = await record_company_fact(session, _fact(s.company_id, s.company_id, "b", single_valued=False, predicate="trade_name"))
  assert (await _row(session, a)).sys_to is None
  assert (await _row(session, b)).supersedes_id is None


async def test_reverting_reinstates_the_superseded_fact(session: AsyncSession) -> None:
  s = await seed_company(session)
  old = await record_company_fact(session, _fact(s.company_id, s.company_id, "12-31"))
  new = await record_company_fact(session, _fact(s.company_id, s.company_id, "06-30"))
  reinstated = await revert_company_fact(session, new, "  fel  ")
  assert reinstated is not None
  reverted = await _row(session, new)
  assert (reverted.rank, reverted.deprecation_reason) == ("deprecated", "fel")
  row = await _row(session, reinstated)
  assert (row.value, row.supersedes_id, row.rationale, row.sys_to) == ("12-31", new, "reinstated: fel", None)
  assert old != reinstated
  # A second revert of a deprecated fact is a no-op.
  assert await revert_company_fact(session, new, None) is None


async def test_reverting_without_a_superseded_fact_and_with_a_blank_reason(session: AsyncSession) -> None:
  s = await seed_company(session)
  only = await record_company_fact(session, _fact(s.company_id, s.company_id, "12-31"))
  assert await revert_company_fact(session, only, " ") is None
  assert (await _row(session, only)).deprecation_reason == "reverted"
  with pytest.raises(CompanyFactNotFound):
    await revert_company_fact(session, uuid4(), "x")


# ── the scope's write guard ───────────────────────────────────────────────────────────────────────────────────


async def test_an_orm_insert_for_another_company_is_refused_inside_the_scope(session: AsyncSession) -> None:
  a = await seed_company(session)
  b = await seed_company(session)
  async with company_scope(session, a.user_id, a.company_id):
    session.add(ShiftPremiumRule(company_id=b.company_id, name="Natt"))
    with pytest.raises(CrossTenantWriteError):
      await session.flush()
    session.expunge_all()
