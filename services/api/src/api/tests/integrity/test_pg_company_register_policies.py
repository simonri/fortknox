"""The access policies of company registers whose tables have no running pg test of their own that checks them:
k10_owner_inputs, ku20_specification_numbers, ku31_filings, ku31_specification_numbers, owner_loans,
owner_loan_interest, securities_and_contingencies, share_classes, share_register_events, share_register_settings,
capital_changes, dividends, dividend_distributions, shareholder_contributions, beneficial_owner_assessments,
k3_transitions, budgets and
budget_lines (test_pg_budgets.py's own RLS case waits on reports' upsert_budget_lines), and collection_sweep_hits'
read. These cases close their db_objects policy rows at the platform module gate, as
test_pg_bolaget_registers_access.py did at tenancy's.

- view (USING company_id IN user_company_ids()): the CompanyScoped hook (company_scope) leaves another company's rows
  out of ORM SELECT and UPDATE.
- insert/update/delete (WITH CHECK ... AND caller_can_write_company(company_id), k3_transitions' plain membership
  check): the kept aa_enforce_company_writer_role trigger refuses a viewer's and a stranger's write (42501) in the
  end-user context; a writing member's goes through.
- user_is_company_admin (share_classes, share_register_events, share_register_settings) has no trigger: the writer here is
  an admin, and api.corporate.share_register carries the admin-only half (tests/corporate/test_share_register.py).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import pytest
from api.companies.scoping import company_scope
from api.models.corporate import (
  BeneficialOwnerAssessment,
  Dividend,
  DividendDistribution,
  ShareholderContribution,
  ShareRegisterEvent,
  ShareRegisterSetting,
)
from api.models.platform import (
  Budget,
  BudgetLine,
  CapitalChange,
  CollectionSweepHit,
  K3Transition,
  K10OwnerInput,
  Ku20SpecificationNumber,
  Ku31Filing,
  Ku31SpecificationNumber,
  OwnerLoan,
  OwnerLoanInterest,
  SecuritiesAndContingency,
  ShareClass,
)
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_transaction, insert_user, refused, scalar, seed_company
from api.tests.integrity.test_pg_collection_cases import insert_case, insert_connection, insert_invoice
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Prepare = Callable[[AsyncSession, Seeded], Awaitable[dict[str, Any]]]


async def _party(session: AsyncSession, s: Seeded) -> dict[str, Any]:
  party = await scalar(
    session, "INSERT INTO parties (company_id, user_id, display_name) VALUES (:c, :u, 'Anna Andersson') RETURNING id", c=s.company_id, u=s.user_id
  )
  return {"party": party}


async def _owner_loan(session: AsyncSession, s: Seeded) -> dict[str, Any]:
  ctx = await _party(session, s)
  ctx["loan"] = await scalar(
    session,
    """INSERT INTO owner_loans (company_id, party_id, direction, account, principal, outstanding, start_date)
       VALUES (:c, :p, 'lends', '1685', 10000, 10000, '2026-02-01') RETURNING id""",
    c=s.company_id,
    p=ctx["party"],
  )
  return ctx


_INSERT_DIVIDEND = """INSERT INTO dividends (company_id, decided_on, decided_by, total_amount, record_date, record_date_basis, payment_date)
  VALUES (:c, '2026-05-20', 'arsstamma', 1000, '2026-05-20', 'decision_date', '2026-06-01') RETURNING id"""


async def _dividend(session: AsyncSession, s: Seeded) -> dict[str, Any]:
  ctx = await _party(session, s)
  ctx["dividend"] = await scalar(session, _INSERT_DIVIDEND, c=s.company_id)
  return ctx


async def _k3_year(session: AsyncSession, s: Seeded) -> dict[str, Any]:
  await session.execute(text("UPDATE companies SET accounting_framework = 'k3' WHERE id = :c"), {"c": s.company_id})
  await session.execute(text("UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :fp"), {"fp": s.fiscal_period_id})
  return {}


async def _nothing(session: AsyncSession, s: Seeded) -> dict[str, Any]:
  return {}


async def _budget(session: AsyncSession, s: Seeded) -> dict[str, Any]:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts
        (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, plan_type,
         is_system_account)
      VALUES (:u, :c, '4010', 'Konto 4010', 4, '40', 'expense', 'debit', 'full_bas', false)
      ON CONFLICT (company_id, account_number) DO NOTHING
    """),
    {"u": s.user_id, "c": s.company_id},
  )
  budget = await scalar(
    session,
    "INSERT INTO budgets (company_id, user_id, fiscal_period_id, name) VALUES (:c, :u, :fp, 'Budget 2026') RETURNING id",
    c=s.company_id,
    u=s.user_id,
    fp=s.fiscal_period_id,
  )
  return {"budget": budget}


@dataclass(frozen=True, slots=True)
class Register:
  table: str
  model: Any
  prepare: Prepare
  insert: str
  change: str | None
  writer: str = "member"


REGISTERS: list[Register] = [
  Register(
    "k10_owner_inputs",
    K10OwnerInput,
    _party,
    "INSERT INTO k10_owner_inputs (company_id, party_id, income_year) VALUES (:c, :party, 2026) RETURNING id",
    "note = 'ändrad'",
  ),
  Register(
    "ku20_specification_numbers",
    Ku20SpecificationNumber,
    _party,
    "INSERT INTO ku20_specification_numbers (company_id, income_year, party_id, specification_number) VALUES (:c, 2026, :party, 1) RETURNING id",
    None,
  ),
  Register(
    "ku31_filings",
    Ku31Filing,
    _nothing,
    "INSERT INTO ku31_filings (company_id, income_year, famansforetag) VALUES (:c, 2026, true) RETURNING id",
    "contact_name = 'Anna'",
  ),
  Register(
    "ku31_specification_numbers",
    Ku31SpecificationNumber,
    _party,
    "INSERT INTO ku31_specification_numbers (company_id, income_year, party_id, specification_number) VALUES (:c, 2026, :party, 1) RETURNING id",
    None,
  ),
  Register(
    "owner_loans",
    OwnerLoan,
    _party,
    """INSERT INTO owner_loans (company_id, party_id, direction, account, principal, outstanding, start_date)
       VALUES (:c, :party, 'borrows', '2393', 5000, 5000, '2026-03-01') RETURNING id""",
    "exception_note = 'ändrad'",
  ),
  Register(
    "owner_loan_interest",
    OwnerLoanInterest,
    _owner_loan,
    "INSERT INTO owner_loan_interest (company_id, owner_loan_id, income_year, interest_amount) VALUES (:c, :loan, 2026, 100) RETURNING id",
    "note = 'ändrad'",
  ),
  Register(
    "securities_and_contingencies",
    SecuritiesAndContingency,
    _nothing,
    """INSERT INTO securities_and_contingencies (company_id, user_id, kind, description, amount)
       VALUES (:c, :u, 'borgen', 'Borgen för dotterbolagets lån', 100000) RETURNING id""",
    "notes = 'ändrad'",
  ),
  Register(
    "share_classes",
    ShareClass,
    _nothing,
    "INSERT INTO share_classes (company_id, code) VALUES (:c, 'A') RETURNING id",
    "name = 'Stamaktier'",
    writer="admin",
  ),
  Register(
    "share_register_events",
    ShareRegisterEvent,
    _nothing,
    "INSERT INTO share_register_events (company_id, event_date, kind, note) VALUES (:c, '2021-01-01', 'anteckning', 'x') RETURNING id",
    None,
    writer="admin",
  ),
  Register(
    "share_register_settings",
    ShareRegisterSetting,
    _nothing,
    "INSERT INTO share_register_settings (company_id) VALUES (:c) RETURNING id",
    "is_avstamningsbolag = true",
    writer="admin",
  ),
  Register(
    "capital_changes",
    CapitalChange,
    _nothing,
    """INSERT INTO capital_changes (company_id, kind, decided_on, decided_by, share_count, share_capital_amount, purpose, target_account)
       VALUES (:c, 'minskning', '2026-06-01', 'extra_stamma', 10, 250, 'fri_fond', '2091') RETURNING id""",
    "decided_on = '2026-06-02'",
  ),
  Register("dividends", Dividend, _nothing, _INSERT_DIVIDEND, "note = 'ändrad'"),
  Register(
    "dividend_distributions",
    DividendDistribution,
    _dividend,
    """INSERT INTO dividend_distributions (company_id, dividend_id, party_id, share_count, amount)
       VALUES (:c, :dividend, :party, 500, 1000) RETURNING id""",
    "share_count = 501",
  ),
  Register(
    "shareholder_contributions",
    ShareholderContribution,
    _party,
    """INSERT INTO shareholder_contributions (company_id, party_id, kind, promised_on, amount, conditional)
       VALUES (:c, :party, 'contribution', '2026-03-01', 50000, true) RETURNING id""",
    "note = 'ändrad'",
  ),
  Register(
    "beneficial_owner_assessments",
    BeneficialOwnerAssessment,
    _nothing,
    """INSERT INTO beneficial_owner_assessments (company_id, assessed_on, basis, conclusion)
       VALUES (:c, '2026-03-01', 'Aktieboken', 'no_beneficial_owner') RETURNING id""",
    None,
  ),
  Register(
    "budgets",
    Budget,
    _nothing,
    "INSERT INTO budgets (company_id, user_id, fiscal_period_id, name) VALUES (:c, :u, :fp, 'Prognos') RETURNING id",
    "name = 'Prognos 2'",
  ),
  Register(
    "budget_lines",
    BudgetLine,
    _budget,
    "INSERT INTO budget_lines (budget_id, company_id, account_number, month, amount) VALUES (:budget, :c, '4010', '2026-02-01', 200) RETURNING id",
    "amount = 300",
  ),
  Register(
    "k3_transitions",
    K3Transition,
    _k3_year,
    "INSERT INTO k3_transitions (company_id, fiscal_period_id) VALUES (:c, :fp) RETURNING id",
    "changed_principles = 'ändrad'",
  ),
]


async def _insert(session: AsyncSession, register: Register, s: Seeded, ctx: dict[str, Any], user_id: UUID) -> UUID:
  return await scalar(session, register.insert, c=s.company_id, u=user_id, fp=s.fiscal_period_id, **ctx)


@pytest.mark.parametrize("register", REGISTERS, ids=[r.table for r in REGISTERS])
class TestCompanyRegisterPolicies:
  async def test_members_read_the_companys_rows_and_another_company_sees_none(self, session: AsyncSession, register: Register) -> None:
    s = await seed_company(session)
    row_id = await _insert(session, register, s, await register.prepare(session, s), s.user_id)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    other = await seed_company(session)

    async def ids(user_id: UUID, company_id: UUID) -> list[UUID]:
      async with company_scope(session, user_id, company_id):
        return list((await session.execute(select(register.model.id))).scalars())

    assert await ids(s.user_id, s.company_id) == [row_id]
    assert await ids(viewer, s.company_id) == [row_id]
    assert await ids(other.user_id, other.company_id) == []

  async def test_a_writing_member_inserts_and_updates(self, session: AsyncSession, register: Register) -> None:
    s = await seed_company(session)
    ctx = await register.prepare(session, s)
    writer = await insert_user(session)
    await insert_company_member(session, s.company_id, writer, register.writer)
    async with as_user(session, writer, s.company_id):
      row_id = await _insert(session, register, s, ctx, writer)
      if register.change is not None:
        changed = await session.execute(text(f"UPDATE {register.table} SET {register.change} WHERE id = :id"), {"id": row_id})
        assert changed.rowcount == 1  # type: ignore[attr-defined]
    assert await scalar(session, f"SELECT count(*) FROM {register.table} WHERE company_id = :c", c=s.company_id) == 1

  async def test_refuses_a_viewers_insert_and_update(self, session: AsyncSession, register: Register) -> None:
    s = await seed_company(session)
    ctx = await register.prepare(session, s)
    row_id = await _insert(session, register, s, ctx, s.user_id)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    async with as_user(session, viewer, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await _insert(session, register, s, ctx, viewer)
      assert refusal.sqlstate == "42501"
      async with refused(session, "row-level security"):
        await session.execute(text(f"UPDATE {register.table} SET company_id = company_id WHERE id = :id"), {"id": row_id})

  async def test_refuses_a_strangers_insert_and_leaves_another_companys_row_out_of_an_update(self, session: AsyncSession, register: Register) -> None:
    s = await seed_company(session)
    ctx = await register.prepare(session, s)
    row_id = await _insert(session, register, s, ctx, s.user_id)
    other = await seed_company(session)
    async with as_user(session, other.user_id, s.company_id):
      async with refused(session, "row-level security") as refusal:
        await _insert(session, register, s, ctx, other.user_id)
    assert refusal.sqlstate == "42501"
    async with company_scope(session, other.user_id, other.company_id):
      changed = await session.execute(
        update(register.model).where(register.model.id == row_id).values(company_id=register.model.company_id).execution_options(synchronize_session=False)
      )
    assert changed.rowcount == 0  # type: ignore[attr-defined]


async def test_a_member_deletes_a_dividends_distribution_and_a_viewer_does_not(session: AsyncSession) -> None:
  """dividend_distributions' delete policy, the only one of these registers with one of its own to check."""
  s = await seed_company(session)
  ctx = await _dividend(session, s)
  register = next(r for r in REGISTERS if r.table == "dividend_distributions")
  row_id = await _insert(session, register, s, ctx, s.user_id)
  viewer, member = await insert_user(session), await insert_user(session)
  await insert_company_member(session, s.company_id, viewer, "viewer")
  await insert_company_member(session, s.company_id, member, "member")
  delete_row = text("DELETE FROM dividend_distributions WHERE id = :id")
  async with as_user(session, viewer, s.company_id):
    async with refused(session, "row-level security"):
      await session.execute(delete_row, {"id": row_id})
  async with as_user(session, member, s.company_id):
    assert (await session.execute(delete_row, {"id": row_id})).rowcount == 1  # type: ignore[attr-defined]


async def test_members_read_their_own_companys_sweep_hits_only(session: AsyncSession) -> None:
  """collection_sweep_hits_select (USING company_id IN user_company_ids()): rows are written by invoicing's sweep."""
  s = await seed_company(session)
  case = await insert_case(session, s.company_id, await insert_invoice(session, s), await insert_connection(session, s))
  tx = await insert_transaction(session, s.company_id, s.user_id, amount=10000)
  hit = await scalar(
    session,
    """INSERT INTO collection_sweep_hits (company_id, case_id, transaction_id, reason, amount, transaction_date)
       VALUES (:c, :case, :tx, 'reference', 10000, '2026-06-01') RETURNING id""",
    c=s.company_id,
    case=case,
    tx=tx,
  )
  viewer = await insert_user(session)
  await insert_company_member(session, s.company_id, viewer, "viewer")
  other = await seed_company(session)

  async def ids(user_id: UUID, company_id: UUID) -> list[UUID]:
    async with company_scope(session, user_id, company_id):
      return list((await session.execute(select(CollectionSweepHit.id))).scalars())

  assert await ids(s.user_id, s.company_id) == [hit]
  assert await ids(viewer, s.company_id) == [hit]
  assert await ids(other.user_id, other.company_id) == []
