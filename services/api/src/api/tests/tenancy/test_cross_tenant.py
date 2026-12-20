"""The generic cross-tenant test (PLAN 4.2 Tests): what Accounted's RLS guaranteed, asserted for every scoped table.

- Every model with a company_id column is CompanyScoped, and inside a company scope each one's ORM SELECT, UPDATE and
  DELETE carries the `<table>.company_id = <scope>` predicate (the company-membership policies, user_company_ids()).
- Real rows: a member of company A sees and changes only A's rows; a user naming a company they are not a member of
  sees nothing; `unscoped` lifts the scope and needs a reason.
- Routes: a member of company A acting by id on company B's rows gets a 4xx and B's row is unchanged. The table below
  holds tenancy's id-path routes; later modules add theirs (CROSS_TENANT_ROUTES) so the case covers them too.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent import service as agent_service
from api.companies.scoping import active_scope, company_scope, unscoped
from api.models.base import CompanyScoped, Model
from api.models.tenancy import CompanyInvitation, CompanyMember, CompanySettings
from api.models.user import User
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_document, insert_user, seed_company
from api.tests.ledger import owner_fakes as ledger_owner_fakes
from api.tests.tenancy.conftest import make_company
from sqlalchemy import delete, event, literal, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SCOPED_MAPPERS = sorted(
  (m for m in Model.registry.mappers if issubclass(m.class_, CompanyScoped) and m.local_table is not None),
  key=lambda m: m.class_.__name__,
)


async def test_every_model_with_a_company_id_column_is_company_scoped() -> None:
  missing = [
    m.class_.__name__
    for m in Model.registry.mappers
    if "company_id" in m.columns and not issubclass(m.class_, CompanyScoped) and m.class_.__tablename__ != "companies"
  ]
  assert missing == []
  assert len(SCOPED_MAPPERS) > 100


# A predicate that matches no row but that SQLAlchemy does not fold away (`false() AND x` renders as just `false`).
_NEVER = literal(1) == literal(0)


class _SqlSpy:
  def __init__(self) -> None:
    self.statements: list[str] = []

  def __call__(self, conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
    self.statements.append(statement)


async def test_every_scoped_models_select_update_and_delete_carry_the_company_predicate(session: AsyncSession) -> None:
  s = await seed_company(session)
  connection = await session.connection()
  spy = _SqlSpy()
  event.listen(connection.sync_connection.engine, "before_cursor_execute", spy)  # type: ignore[union-attr]
  unscoped_tables: list[str] = []
  try:
    async with company_scope(session, s.user_id, s.company_id):
      for mapper in SCOPED_MAPPERS:
        cls: Any = mapper.class_
        table = mapper.local_table.name  # type: ignore[union-attr]
        for statement in (
          select(cls).limit(0),
          update(cls).where(_NEVER).values(company_id=cls.company_id).execution_options(synchronize_session=False),
          delete(cls).where(_NEVER).execution_options(synchronize_session=False),
        ):
          spy.statements.clear()
          try:
            async with session.begin_nested():
              await session.execute(statement)
          except DBAPIError:
            pass  # A statement-level trigger may refuse it; the SQL sent is what is checked.
          sent = " ".join(spy.statements)
          if f"{table}.company_id = " not in sent:
            unscoped_tables.append(f"{statement.__class__.__name__} {table}")
  finally:
    event.remove(connection.sync_connection.engine, "before_cursor_execute", spy)  # type: ignore[union-attr]
  assert unscoped_tables == []


async def _two_companies(session: AsyncSession) -> tuple[Any, Any]:
  a = await seed_company(session)
  b = await seed_company(session)
  for s in (a, b):
    await session.execute(
      text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c) ON CONFLICT DO NOTHING"), {"u": s.user_id, "c": s.company_id}
    )
    await session.execute(
      text("""
        INSERT INTO company_invitations (company_id, email, role, token_hash, invited_by, status, expires_at)
        VALUES (:c, 'x@example.com', 'viewer', :h, :u, 'pending', now() + interval '7 days')
      """),
      {"c": s.company_id, "u": s.user_id, "h": f"h-{uuid4()}"},
    )
  return a, b


async def test_a_member_reads_only_their_own_companys_rows(session: AsyncSession) -> None:
  a, b = await _two_companies(session)
  async with company_scope(session, a.user_id, a.company_id):
    for model in (CompanyMember, CompanySettings, CompanyInvitation):
      companies = set((await session.execute(select(model.company_id))).scalars().all())
      assert companies == {a.company_id}, model.__name__
      # Naming the other company explicitly does not get past the scope either.
      assert (await session.execute(select(model.company_id).where(model.company_id == b.company_id))).all() == []


async def test_a_member_cannot_update_or_delete_another_companys_rows(session: AsyncSession) -> None:
  a, b = await _two_companies(session)
  async with company_scope(session, a.user_id, a.company_id):
    updated = await session.execute(
      update(CompanyInvitation).where(CompanyInvitation.company_id == b.company_id).values(status="revoked").execution_options(synchronize_session=False)
    )
    deleted = await session.execute(delete(CompanyInvitation).where(CompanyInvitation.company_id == b.company_id).execution_options(synchronize_session=False))
    assert (updated.rowcount, deleted.rowcount) == (0, 0)  # type: ignore[attr-defined]
  status = (await session.execute(text("SELECT status FROM company_invitations WHERE company_id = :c"), {"c": b.company_id})).scalar_one()
  assert status == "pending"


async def test_naming_a_company_without_membership_shows_nothing(session: AsyncSession) -> None:
  _, b = await _two_companies(session)
  outsider = await insert_user(session)
  async with company_scope(session, outsider, b.company_id):
    assert (await session.execute(select(CompanySettings.company_id))).all() == []
    assert (await session.execute(select(CompanyMember.company_id).where(CompanyMember.company_id == b.company_id))).all() == []


async def test_an_archived_company_is_outside_the_members_scope(session: AsyncSession) -> None:
  a, _ = await _two_companies(session)
  await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": a.company_id})
  async with company_scope(session, a.user_id, a.company_id):
    assert (await session.execute(select(CompanySettings.company_id))).all() == []


async def test_unscoped_lifts_the_scope_and_needs_a_reason(session: AsyncSession) -> None:
  a, b = await _two_companies(session)
  async with company_scope(session, a.user_id, a.company_id):
    async with unscoped(reason="test: cross-company read"):
      assert active_scope(session) is None
      seen = set((await session.execute(select(CompanySettings.company_id))).scalars().all())
      assert {a.company_id, b.company_id} <= seen
    assert active_scope(session) is not None
    with pytest.raises(ValueError, match="reason"):
      async with unscoped(reason=" "):
        pass
  assert active_scope(session) is None


async def test_the_scope_and_database_context_are_restored_after_the_block(session: AsyncSession) -> None:
  a, b = await _two_companies(session)
  async with company_scope(session, a.user_id, a.company_id):
    async with company_scope(session, b.user_id, b.company_id):
      assert set((await session.execute(select(CompanySettings.company_id))).scalars().all()) == {b.company_id}
    assert set((await session.execute(select(CompanySettings.company_id))).scalars().all()) == {a.company_id}
    assert (await session.execute(text("SELECT app.current_user_id()"))).scalar_one() == a.user_id
  assert active_scope(session) is None


# ── Routes ────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CrossTenantRoute:
  """One id-path route: `seed` makes company B's row and returns (path id, a SQL read of the row's state);
  the state must be the same after a member of company A called the route. A path with more than one parameter
  gets them from `seed` as a dict of names to values."""

  method: str
  path: str
  seed: Callable[[AsyncSession, UUID, UUID], Awaitable[tuple[UUID | dict[str, Any], str]]]
  body: dict[str, Any] | None = None
  # Routes that only ever write the caller's own company's rows answer as Accounted did (200) for another company's
  # id; B's row is still unchanged. Every other route refuses with a 4xx.
  succeeds_on_own_company: bool = False
  # The exact refusal, where the route answers another company's row as a missing one (PLAN 4.2: 404).
  status: int | None = None


async def _member_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[UUID, str]:
  member = await insert_user(session)
  await insert_company_member(session, company_id, member, "member")
  row_id = (await session.execute(text("SELECT id FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": member})).scalar_one()
  return row_id, f"SELECT role FROM company_members WHERE id = '{row_id}'"


async def _invite_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[UUID, str]:
  invite_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO company_invitations (id, company_id, email, role, token_hash, invited_by, status, expires_at)
      VALUES (:id, :c, 'client@example.com', 'viewer', 'hash-b', :u, 'pending', now() + interval '7 days')
    """),
    {"id": invite_id, "c": company_id, "u": owner},
  )
  return invite_id, f"SELECT status || token_hash || expires_at::text FROM company_invitations WHERE id = '{invite_id}'"


async def _template_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[UUID, str]:
  template_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO booking_template_library (id, company_id, name, description, category, entity_type, lines, is_system, is_active)
      VALUES (:id, :c, 'Hyra', 'B', 'other', 'all',
              '[{"account":"5010","label":"Hyra","side":"debit","type":"business"},{"account":"1930","label":"Bank","side":"credit","type":"settlement"}]'::jsonb,
              false, true)
    """),
    {"id": template_id, "c": company_id},
  )
  hidden = f"(SELECT count(*) FROM booking_template_hidden h WHERE h.template_id = '{template_id}' AND h.company_id = '{company_id}')"
  used = f"(SELECT count(*) FROM booking_template_usage g WHERE g.template_id = '{template_id}' AND g.company_id = '{company_id}')"
  return template_id, f"SELECT name || is_active::text || {hidden}::text || {used}::text FROM booking_template_library WHERE id = '{template_id}'"


async def _company_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[UUID, str]:
  return company_id, f"SELECT coalesce(archived_at::text, 'live') || name FROM companies WHERE id = '{company_id}'"


async def _dimension_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[UUID, str]:
  dimension_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO dimensions (id, company_id, sie_dim_no, name, is_system, resets_annually, is_active, sort_order)
      VALUES (:id, :c, 20, 'Region', false, true, true, 100)
    """),
    {"id": dimension_id, "c": company_id},
  )
  values = f"(SELECT count(*) FROM dimension_values v WHERE v.dimension_id = '{dimension_id}')"
  return dimension_id, f"SELECT name || is_active::text || sort_order::text || {values}::text FROM dimensions WHERE id = '{dimension_id}'"


async def _dimension_value_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[dict[str, Any], str]:
  dimension_id, _ = await _dimension_row(session, company_id, owner)
  value_id = uuid4()
  await session.execute(
    text("INSERT INTO dimension_values (id, company_id, dimension_id, code, name) VALUES (:id, :c, :d, 'NORR', 'Norr')"),
    {"id": value_id, "c": company_id, "d": dimension_id},
  )
  return {"dimension_id": dimension_id, "value_id": value_id}, f"SELECT name || is_active::text FROM dimension_values WHERE id = '{value_id}'"


async def _dimension_rule_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[dict[str, Any], str]:
  dimension_id, _ = await _dimension_row(session, company_id, owner)
  rule_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO account_dimension_rules (id, company_id, account_number, dimension_id, rule_type)
      VALUES (:id, :c, '5010', :d, 'required')
    """),
    {"id": rule_id, "c": company_id, "d": dimension_id},
  )
  return {"rule_id": rule_id}, f"SELECT rule_type || is_active::text FROM account_dimension_rules WHERE id = '{rule_id}'"


async def _account_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[dict[str, Any], str]:
  # Accounts are addressed by number, which every company's chart shares; company A has no 5010 of its own.
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      VALUES (:u, :c, '5010', 'Lokalhyra', 5, 'expense', 'debit')
    """),
    {"u": owner, "c": company_id},
  )
  return {"number": "5010"}, f"SELECT account_name || is_active::text FROM chart_of_accounts WHERE company_id = '{company_id}' AND account_number = '5010'"


async def _customer_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[UUID, str]:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": owner, "c": company_id},
  )
  return customer_id, f"SELECT name || coalesce(personal_number, '') FROM customers WHERE id = '{customer_id}'"


async def _supplier_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[UUID, str]:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name, supplier_type) VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business')"),
    {"id": supplier_id, "u": owner, "c": company_id},
  )
  return supplier_id, f"SELECT name FROM suppliers WHERE id = '{supplier_id}'"


async def _article_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[UUID, str]:
  article_id = uuid4()
  await session.execute(
    text("INSERT INTO articles (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Konsulttimme')"), {"id": article_id, "u": owner, "c": company_id}
  )
  return article_id, f"SELECT name || active::text FROM articles WHERE id = '{article_id}'"


async def _party_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[UUID, str]:
  # A party with a fact and an identity: the dossier reads all three on the company it belongs to.
  party_id = uuid4()
  await session.execute(
    text("INSERT INTO parties (id, user_id, company_id, display_name, status) VALUES (:id, :u, :c, 'Leverantör AB', 'suggested')"),
    {"id": party_id, "u": owner, "c": company_id},
  )
  await session.execute(
    text("INSERT INTO party_facts (party_id, company_id, user_id, field, value, source) VALUES (:p, :c, :u, 'country', '\"SE\"'::jsonb, 'ledger')"),
    {"p": party_id, "u": owner, "c": company_id},
  )
  await session.execute(
    text("INSERT INTO party_identities (party_id, company_id, user_id, scheme, value, source) VALUES (:p, :c, :u, 'bankgiro', '53170900', 'document')"),
    {"p": party_id, "u": owner, "c": company_id},
  )
  return party_id, f"SELECT display_name || status || (SELECT count(*) FROM party_facts WHERE party_id = '{party_id}') FROM parties WHERE id = '{party_id}'"


async def _document_row(session: AsyncSession, company_id: UUID, owner: UUID) -> tuple[UUID, str]:
  document_id = await insert_document(session, Seeded(owner, company_id, uuid4()), None)
  return document_id, f"SELECT count(*) || coalesce(min(journal_entry_id::text), '') FROM document_attachments WHERE id = '{document_id}'"


CROSS_TENANT_ROUTES: list[CrossTenantRoute] = [
  CrossTenantRoute("DELETE", "/company/members/{id}", _member_row),
  CrossTenantRoute("POST", "/company/members/invite/{id}", _invite_row),
  CrossTenantRoute("DELETE", "/company/members/invite/{id}", _invite_row),
  CrossTenantRoute("PUT", "/settings/booking-templates/{id}", _template_row, {"name": "Nytt namn"}),
  CrossTenantRoute("POST", "/settings/booking-templates/{id}/hide", _template_row),
  # Un-hiding deletes the caller company's hide row only; touch records the caller company's own usage.
  CrossTenantRoute("DELETE", "/settings/booking-templates/{id}/hide", _template_row, succeeds_on_own_company=True),
  CrossTenantRoute("POST", "/settings/booking-templates/{id}/touch", _template_row, succeeds_on_own_company=True),
  CrossTenantRoute("POST", "/company/{id}/delete", _company_row, {"confirm_name": "Test AB"}),
  # Ledger: the dimension register and the chart of accounts.
  CrossTenantRoute("PATCH", "/dimensions/{id}", _dimension_row, {"name": "Nytt namn"}, status=404),
  CrossTenantRoute("DELETE", "/dimensions/{id}", _dimension_row, status=404),
  CrossTenantRoute("POST", "/dimensions/{id}/values", _dimension_row, {"code": "SYD", "name": "Syd"}, status=404),
  CrossTenantRoute("PATCH", "/dimensions/{dimension_id}/values/{value_id}", _dimension_value_row, {"name": "Nytt namn"}, status=404),
  CrossTenantRoute("DELETE", "/dimensions/{dimension_id}/values/{value_id}", _dimension_value_row, status=404),
  CrossTenantRoute("PATCH", "/dimensions/rules/{rule_id}", _dimension_rule_row, {"is_active": False}, status=404),
  CrossTenantRoute("DELETE", "/dimensions/rules/{rule_id}", _dimension_rule_row, status=404),
  CrossTenantRoute("PUT", "/bookkeeping/accounts/{number}", _account_row, {"account_name": "Nytt namn"}, status=404),
  CrossTenantRoute("DELETE", "/bookkeeping/accounts/{number}", _account_row, status=404),
  # Parties: the customer, supplier and article registers.
  CrossTenantRoute("GET", "/customers/{id}", _customer_row, status=404),
  CrossTenantRoute("PATCH", "/customers/{id}", _customer_row, {"name": "Nytt namn"}, status=404),
  CrossTenantRoute("DELETE", "/customers/{id}", _customer_row, status=404),
  CrossTenantRoute("GET", "/customers/{id}/personal-number", _customer_row, status=404),
  CrossTenantRoute("GET", "/suppliers/{id}", _supplier_row, status=404),
  # PUT does not tell PGRST116 apart from a failed update: SUPPLIER_UPDATE_FAILED (500), as in Accounted.
  CrossTenantRoute("PUT", "/suppliers/{id}", _supplier_row, {"name": "Nytt namn"}, status=500),
  CrossTenantRoute("DELETE", "/suppliers/{id}", _supplier_row, status=404),
  CrossTenantRoute("GET", "/articles/{id}", _article_row, status=404),
  CrossTenantRoute("PATCH", "/articles/{id}", _article_row, {"active": False}, status=404),
  CrossTenantRoute("DELETE", "/articles/{id}", _article_row, status=404),
  # The party dossier (parties, party_facts, party_identities, party_decisions read on the caller's company).
  CrossTenantRoute("GET", "/documents/{id}", _document_row, status=404),
  CrossTenantRoute("DELETE", "/documents/{id}", _document_row, status=404),
  CrossTenantRoute("POST", "/documents/{id}/link", _document_row, {"journal_entry_id": str(uuid4())}, status=404),
  CrossTenantRoute("GET", "/parties/{id}", _party_row, status=404),
  # /company/{id}/migration-reset (GET, POST) and its /archive call the reset RPC and archive export stubs before
  # anything else; their non-owner refusals are pinned in test_company_routes.py (the eligibility RPC rejecting a
  # non-owner, the archive's non-owner replacement member) and they join this table when those stubs close.
]


@pytest.mark.parametrize("route", CROSS_TENANT_ROUTES, ids=lambda r: f"{r.method} {r.path}")
async def test_a_member_of_another_company_cannot_act_on_its_rows_by_id(
  client: httpx.AsyncClient, session: AsyncSession, user: User, route: CrossTenantRoute, monkeypatch: pytest.MonkeyPatch
) -> None:
  # The ledger routes answer a refusal through agent's sessionFailureResponse; its TS-behavior fake stands in while
  # that is still a stub (replaced only while the body raises PortStub).
  ledger_owner_fakes.fake_if_stubbed(monkeypatch, agent_service, "session_failure_response", ledger_owner_fakes.session_failure_response)
  await make_company(session, user)
  other_owner = await insert_user(session)
  company_b = await insert_company(session, other_owner)
  await insert_company_member(session, company_b, other_owner, "owner")
  row_id, state_sql = await route.seed(session, company_b, other_owner)
  before = (await session.execute(text(state_sql))).scalar_one()

  params = row_id if isinstance(row_id, dict) else {"id": row_id}
  response = await client.request(route.method, route.path.format(**params), json=route.body)

  if route.status is not None:
    assert response.status_code == route.status, response.text
  elif route.succeeds_on_own_company:
    assert response.status_code == 200, response.text
  else:
    assert 400 <= response.status_code < 500, response.text
  assert (await session.execute(text(state_sql))).scalar_one() == before
  # The request's scope ends with the request: the session it ran on is unscoped again.
  assert active_scope(session) is None
