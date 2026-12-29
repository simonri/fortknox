"""Port of tests/pg/commitments-and-holdings.pg.test.ts: migration 20261029230000_commitments_and_holdings.sql (Bolaget W5).

Manual agreements beside the derived ones (nullable source_document_id with the per-document uniqueness kept, the origin CHECK, the
expanded kind CHECK, member writes on manual rows only, the writer role, the audit of manual rows), the expected payments of a manual
agreement, the securities_and_contingencies and company_group_links registers (tenancy, writer role, CHECKs, same-company references),
and the asset identification columns.

RLS for a session is the CompanyScoped hook (company_scope, PLAN 4.2) and the kept enforce_company_writer_role (42501). That a member
writes manual agreements only is held by api.corporate.commitments. A member's refused DELETE of an agreement or a security was a missing
policy or grant (PLAN 4.1 step 4): no service of the module deletes either."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.corporate.commitments.agreements import update_agreement
from api.corporate.commitments.repository import insert_manual_agreement
from api.models.arkiv import Agreement
from api.models.platform import SecuritiesAndContingency
from api.models.tenancy import CompanyGroupLink
from api.tests.corporate.conftest import rollout as rollout
from api.tests.fixtures.pg import Seeded, as_user, insert_document, refused, scalar, seed_company
from api.tests.integrity.share_register_rows import member_of, operation, refuses
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MANUAL = "INSERT INTO agreements (company_id, kind, title, origin) VALUES (:c, 'rental', 'X', 'manual') RETURNING id"
DERIVED = "INSERT INTO agreements (company_id, kind, title, source_document_id) VALUES (:c, 'rental', 'Läst', :doc) RETURNING id"


@pytest_asyncio.fixture
async def a(session: AsyncSession) -> Seeded:
  return await seed_company(session)


@pytest_asyncio.fixture
async def b(session: AsyncSession) -> Seeded:
  return await seed_company(session)


@pytest_asyncio.fixture
async def viewer(session: AsyncSession, a: Seeded) -> UUID:
  return await member_of(session, a, "viewer")


async def run(session: AsyncSession, sql: str, **params: Any) -> int:
  return (await session.execute(text(sql), params)).rowcount  # type: ignore[attr-defined, no-any-return]


async def manual_agreement(session: AsyncSession, company: Seeded, kind: str = "rental") -> UUID:
  return await scalar(
    session,
    """INSERT INTO agreements (company_id, kind, title, origin, amount, period, starts_on)
       VALUES (:c, :kind, 'Manuellt avtal', 'manual', 1000, 'monthly', '2026-01-01') RETURNING id""",
    c=company.company_id,
    kind=kind,
  )


async def derived_agreement(session: AsyncSession, company: Seeded) -> UUID:
  return await scalar(session, DERIVED, c=company.company_id, doc=await insert_document(session, company, None))


async def insert_row(session: AsyncSession, table: str, company: Seeded, row: dict[str, Any]) -> UUID:
  values = {"company_id": company.company_id, "user_id": company.user_id, **row}
  sql = f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join(f':{column}' for column in values)}) RETURNING id"
  return await scalar(session, sql, **values)


async def security(session: AsyncSession, company: Seeded, **fields: Any) -> UUID:
  row = {"kind": "foretagsinteckning", "description": "Företagsinteckning", "amount": 500000, **fields}
  return await insert_row(session, "securities_and_contingencies", company, row)


async def group_link(session: AsyncSession, company: Seeded, **fields: Any) -> UUID:
  return await insert_row(session, "company_group_links", company, {"relation": "parent", "counterparty_name": "Ägarbolaget AB", **fields})


async def seen(session: AsyncSession, model: Any, row_id: UUID, user_id: UUID, company: Seeded) -> bool:
  async with company_scope(session, user_id, company.company_id):
    return await session.scalar(select(model.id).where(model.id == row_id)) is not None


class TestManualAgreements:
  async def test_takes_any_number_of_manual_rows_without_a_document_and_keeps_one_derived_agreement_per_document(
    self, session: AsyncSession, a: Seeded
  ) -> None:
    await manual_agreement(session, a)
    await manual_agreement(session, a)
    doc = await insert_document(session, a, None)
    await run(session, DERIVED, c=a.company_id, doc=doc)
    await refuses(session, DERIVED, "agreements_source_document_id_key", c=a.company_id, doc=doc)

  async def test_ties_origin_to_the_source_document_derived_needs_one_manual_has_none(self, session: AsyncSession, a: Seeded) -> None:
    doc = await insert_document(session, a, None)
    await refuses(
      session, "INSERT INTO agreements (company_id, kind, title) VALUES (:c, 'rental', 'Utan dokument')", "agreements_origin_source_check", c=a.company_id
    )
    await refuses(
      session,
      "INSERT INTO agreements (company_id, kind, title, origin, source_document_id) VALUES (:c, 'rental', 'X', 'manual', :doc)",
      "agreements_origin_source_check",
      c=a.company_id,
      doc=doc,
    )
    await refuses(
      session, "INSERT INTO agreements (company_id, kind, title, origin) VALUES (:c, 'rental', 'X', 'imported')", "agreements_origin_check", c=a.company_id
    )

  async def test_accepts_the_new_kinds_next_to_the_old_ones_and_refuses_an_unknown_one(self, session: AsyncSession, a: Seeded) -> None:
    for kind in ("permit", "ip_right", "domain", "guarantee", "rental", "customer", "other"):
      assert await manual_agreement(session, a, kind)
    async with refused(session, "agreements_kind_check"):
      await manual_agreement(session, a, "marriage")

  async def test_lets_a_writing_member_register_and_change_a_manual_agreement_never_a_derived_one(self, session: AsyncSession, a: Seeded) -> None:
    member = await member_of(session, a, "member")
    ctx = operation(session, a, member)
    derived = await derived_agreement(session, a)
    async with company_scope(session, member, a.company_id):
      created = await insert_manual_agreement(session, a.company_id, member, {"kind": "domain", "title": "exempel.se"})
      # What a member registers is manual, whoever's document exists.
      own = "SELECT origin, source_document_id, created_by FROM agreements WHERE id = :id"
      assert tuple((await session.execute(text(own), {"id": created["id"]})).one()) == ("manual", None, member)
      assert await run(session, "UPDATE agreements SET ends_on = '2027-05-01' WHERE id = :id", id=created["id"]) == 1
      assert (await update_agreement(ctx, str(derived), {"amount": 1}, dry_run=False)).code == "AGREEMENT_DERIVED"
    assert await scalar(session, "SELECT amount FROM agreements WHERE id = :id", id=derived) is None

  async def test_keeps_a_viewer_and_another_company_out(self, session: AsyncSession, a: Seeded, b: Seeded, viewer: UUID) -> None:
    agreement = await manual_agreement(session, a)
    async with as_user(session, viewer, a.company_id):
      await refuses(session, MANUAL, sqlstate="42501", c=a.company_id)
      await refuses(session, "UPDATE agreements SET title = 'Y' WHERE id = :id", sqlstate="42501", id=agreement)
    assert not await seen(session, Agreement, agreement, b.user_id, b)
    async with as_user(session, b.user_id, b.company_id):
      await refuses(session, MANUAL, "row-level security", c=a.company_id)

  async def test_logs_who_registered_or_changed_a_manual_agreement_and_leaves_derived_rows_out_of_the_log(self, session: AsyncSession, a: Seeded) -> None:
    async def logged(record_id: UUID) -> list[str]:
      rows = await session.scalars(text("SELECT action FROM audit_log WHERE table_name = 'agreements' AND record_id = :id"), {"id": record_id})
      return list(rows)

    assert await logged(await manual_agreement(session, a)) == ["INSERT"]
    assert await logged(await derived_agreement(session, a)) == []


class TestObligationsOfAManualAgreement:
  async def test_are_written_by_a_writing_member_not_by_a_viewer(self, session: AsyncSession, a: Seeded, viewer: UUID) -> None:
    agreement = await manual_agreement(session, a)
    insert = "INSERT INTO agreement_obligations (company_id, agreement_id, kind, due_on, amount) VALUES (:c, :a, 'payment', :due, 1000)"
    async with as_user(session, await member_of(session, a, "member"), a.company_id):
      await run(session, insert, c=a.company_id, a=agreement, due=date(2026, 2, 1))
      assert await run(session, "DELETE FROM agreement_obligations WHERE agreement_id = :a AND due_on = '2026-02-01'", a=agreement) == 1
    async with as_user(session, viewer, a.company_id):
      await refuses(session, insert, sqlstate="42501", c=a.company_id, a=agreement, due=date(2026, 3, 1))


class TestSecuritiesAndContingencies:
  async def test_refuses_an_unknown_kind_a_negative_amount_and_an_end_before_the_start(self, session: AsyncSession, a: Seeded) -> None:
    refusals: tuple[dict[str, Any], ...] = ({"kind": "pant"}, {"amount": -1}, {"valid_from": date(2026, 2, 1), "valid_to": date(2026, 1, 1)})
    for fields in refusals:
      async with refused(session) as refusal:
        await security(session, a, **fields)
      assert refusal.sqlstate == "23514", fields
    assert await security(session, a, kind="borgen", for_group_company=True)

  async def test_links_only_the_companys_own_loan_agreement(self, session: AsyncSession, a: Seeded, b: Seeded) -> None:
    assert await security(session, a, agreement_id=await manual_agreement(session, a, "loan"))
    other = await manual_agreement(session, b, "loan")
    async with refused(session) as refusal:
      await security(session, a, agreement_id=other)
    assert refusal.sqlstate == "23503"

  async def test_isolates_companies_and_lets_a_viewer_read_but_not_write(self, session: AsyncSession, a: Seeded, b: Seeded, viewer: UUID) -> None:
    row_id = await security(session, a)
    assert await seen(session, SecuritiesAndContingency, row_id, a.user_id, a)
    assert await seen(session, SecuritiesAndContingency, row_id, viewer, a)
    assert not await seen(session, SecuritiesAndContingency, row_id, b.user_id, b)
    async with as_user(session, viewer, a.company_id):
      async with refused(session) as refusal:
        await security(session, a, kind="borgen", description="X", amount=1)
    assert refusal.sqlstate == "42501"
    # Ended (valid_to), never removed.
    async with as_user(session, a.user_id, a.company_id):
      assert await run(session, "UPDATE securities_and_contingencies SET valid_to = '2026-12-31' WHERE id = :id", id=row_id) == 1


class TestCompanyGroupLinks:
  async def test_refuses_an_unknown_relation_a_percent_above_100_an_account_outside_13xx_and_a_link_to_itself(self, session: AsyncSession, a: Seeded) -> None:
    refusals: tuple[dict[str, Any], ...] = (
      {"relation": "sister"},
      {"ownership_percent": 101},
      {"bas_account": "1930"},
      {"linked_company_id": a.company_id},
    )
    for fields in refusals:
      async with refused(session) as refusal:
        await group_link(session, a, **fields)
      assert refusal.sqlstate == "23514", fields
    assert await group_link(session, a, relation="subsidiary", bas_account="1311", ownership_percent=100, voting_percent=100)

  async def test_isolates_companies_and_keeps_a_viewer_read_only(self, session: AsyncSession, a: Seeded, b: Seeded, viewer: UUID) -> None:
    row_id = await group_link(session, a)
    assert not await seen(session, CompanyGroupLink, row_id, b.user_id, b)
    change = "UPDATE company_group_links SET ownership_percent = 50 WHERE id = :id"
    async with as_user(session, viewer, a.company_id):
      await refuses(session, change, sqlstate="42501", id=row_id)
    async with as_user(session, a.user_id, a.company_id):
      assert await run(session, change, id=row_id) == 1


class TestAssetIdentification:
  async def test_refuses_a_negative_taxeringsvarde_and_lets_a_deleted_car_benefit_go_without_the_asset(self, session: AsyncSession, a: Seeded) -> None:
    employee = await insert_row(
      session,
      "employees",
      a,
      {
        "first_name": "Test",
        "last_name": "Testsson",
        "personnummer": "enc-payload",
        "personnummer_last4": "0000",
        "employment_start": date(2026, 1, 1),
      },
    )
    benefit = await insert_row(
      session,
      "employee_benefits",
      a,
      {"employee_id": employee, "benefit_type": "car", "description": "Bilförmån", "monthly_value": 3200, "valid_from": date(2026, 1, 1)},
    )
    asset = await insert_row(
      session,
      "assets",
      a,
      {
        "name": "Volvo",
        "category": "vehicle",
        "acquisition_date": date(2026, 1, 1),
        "acquisition_cost": 400000,
        "useful_life_months": 60,
        "bas_asset_account": "1240",
        "bas_accumulated_account": "1249",
        "bas_expense_account": "7834",
        "registration_number": "ABC123",
        "employee_benefit_id": benefit,
      },
    )
    await refuses(session, "UPDATE assets SET taxeringsvarde = -1 WHERE id = :id", sqlstate="23514", id=asset)
    await run(session, "DELETE FROM employee_benefits WHERE id = :id", id=benefit)
    row = await session.execute(text("SELECT registration_number, employee_benefit_id FROM assets WHERE id = :id"), {"id": asset})
    assert tuple(row.one()) == ("ABC123", None)
