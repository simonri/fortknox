"""Port of tests/pg/supplier-invoice-self-billing.pg.test.ts (migration 20261022130000_supplier_invoice_self_billing,
crm#1367): the self-billing series drawn inside the INSERT by assign_self_billing_number (sequential, floored at MAX+1,
never burnt by a failed insert, safe under concurrency, refusing a caller's number), the CHECK that ties the self-billing
fields together, and guard_self_billing_identity (number, agreement and parties fixed; no DELETE once the document is
archived; ordinary invoices untouched).

Both triggers and the CHECKs are kept SQL and run. Accounted's withUserContext is as_user: a member's session has no
narrower database rights here (PLAN 4.1 step 4), so that case pins that the counter moves under a member's session.
The concurrent case needs transactions that really commit, so it runs on a scratch database of its own.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.common.db.postgres import create_async_engine
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_document, insert_user, refused, scalar, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

SNAPSHOT = json.dumps({"v": 1, "seller": {"name": "Exempel Energi AB"}, "buyer": {"name": "Exempelbolaget AB"}})
AGREEMENT = "Flexavtal 2026"


@dataclass(frozen=True)
class Buyer:
  seeded: Seeded
  supplier_id: UUID

  @property
  def company_id(self) -> UUID:
    return self.seeded.company_id


async def seed(session: AsyncSession, *, prefix: str = "SF-", next_number: int = 1) -> Buyer:
  company = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, self_billing_prefix, next_self_billing_number) VALUES (:u, :c, :prefix, :next)
      ON CONFLICT (company_id) DO UPDATE
        SET self_billing_prefix = EXCLUDED.self_billing_prefix, next_self_billing_number = EXCLUDED.next_self_billing_number
    """),
    {"u": company.user_id, "c": company.company_id, "prefix": prefix, "next": next_number},
  )
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name, self_billing_agreement_ref) VALUES (:id, :u, :c, 'Exempel Energi AB', :ref)"),
    {"id": supplier_id, "u": company.user_id, "c": company.company_id, "ref": AGREEMENT},
  )
  return Buyer(company, supplier_id)


async def insert(session: AsyncSession, buyer: Buyer, *, user_id: UUID | None = None, **columns: Any) -> dict[str, Any]:
  """A self-billing invoice; `number`, `ref` and `snapshot` replace what it carries."""
  values = {"self_billed": True, "number": None, "ref": AGREEMENT, "snapshot": SNAPSHOT, **columns}
  row = await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, subtotal, vat_amount, total,
         remaining_amount, status, is_self_billed, self_billing_agreement_ref, self_billing_snapshot)
      VALUES (:id, :u, :c, :s, floor(random() * 1000000)::int, :number, '2026-09-30', '2026-10-30', 1000, 250, 1250, 1250, 'registered',
              :self_billed, :ref, CAST(:snapshot AS jsonb))
      RETURNING id, supplier_invoice_number, self_billing_number
    """),
    {"id": uuid4(), "u": user_id or buyer.seeded.user_id, "c": buyer.company_id, "s": buyer.supplier_id, **values},
  )
  return dict(row.mappings().one())


async def insert_ordinary(session: AsyncSession, buyer: Buyer, number: str) -> dict[str, Any]:
  return await insert(session, buyer, self_billed=False, number=number, ref=None, snapshot=None)


def numbers(row: dict[str, Any]) -> tuple[str | None, int | None]:
  return row["supplier_invoice_number"], row["self_billing_number"]


async def next_number(session: AsyncSession, buyer: Buyer) -> int:
  return await scalar(session, "SELECT next_self_billing_number FROM company_settings WHERE company_id = :c", c=buyer.company_id)


async def update(session: AsyncSession, invoice_id: UUID, assignments: str, **params: Any) -> None:
  await session.execute(text(f"UPDATE supplier_invoices SET {assignments} WHERE id = :id"), {"id": invoice_id, **params})


async def delete(session: AsyncSession, invoice_id: UUID) -> int:
  deleted = await session.execute(text("DELETE FROM supplier_invoices WHERE id = :id RETURNING id"), {"id": invoice_id})
  return len(deleted.all())


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "supplier_invoice_self_billing") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_supplier_invoice_self_billing", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


class TestAssignSelfBillingNumber:
  async def test_numbers_self_billing_invoices_in_the_company_series(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    assert numbers(await insert(session, buyer)) == ("SF-001", 1)
    assert numbers(await insert(session, buyer)) == ("SF-002", 2)
    assert await next_number(session, buyer) == 3

  async def test_uses_the_prefix_and_keeps_every_digit_past_999(self, session: AsyncSession) -> None:
    buyer = await seed(session, prefix="EX-SF-", next_number=1234)
    assert numbers(await insert(session, buyer)) == ("EX-SF-1234", 1234)

  async def test_never_reuses_a_number_a_counter_set_below_the_highest_issued_is_floored_at_max_plus_1(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    await insert(session, buyer)
    await insert(session, buyer)
    await session.execute(text("UPDATE company_settings SET next_self_billing_number = 1 WHERE company_id = :c"), {"c": buyer.company_id})
    assert (await insert(session, buyer))["self_billing_number"] == 3

  async def test_continues_from_a_counter_set_ahead_of_the_series(self, session: AsyncSession) -> None:
    buyer = await seed(session, next_number=50)
    assert numbers(await insert(session, buyer)) == ("SF-050", 50)

  async def test_burns_no_number_when_the_insert_fails(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    # No snapshot: the CHECK refuses the row after the trigger drew a number.
    async with refused(session) as refusal:
      await insert(session, buyer, snapshot=None)
    assert refusal.constraint == "supplier_invoices_self_billing_fields"
    assert await next_number(session, buyer) == 1
    assert (await insert(session, buyer))["self_billing_number"] == 1

  async def test_refuses_a_number_the_caller_supplies(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    async with refused(session, "SI_SELF_BILL_NUMBER_ASSIGNED"):
      await insert(session, buyer, number="SF-999")

  async def test_gives_two_concurrent_inserts_distinct_numbers(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine) as setup:
      buyer = await seed(setup)
      await setup.commit()

    async with AsyncSession(scratch_engine) as a, AsyncSession(scratch_engine) as b:
      await b.execute(text("SET LOCAL statement_timeout = '10s'"))
      first = await insert(a, buyer)
      queued = asyncio.create_task(insert(b, buyer))
      done, _ = await asyncio.wait({queued}, timeout=0.3)
      assert not done, "the second insert did not queue on the settings row"
      await a.commit()
      second = await queued
      await b.commit()
    assert (first["self_billing_number"], second["self_billing_number"]) == (1, 2)

  async def test_a_members_session_issues_one_the_counter_moves_under_the_trigger(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    member = await insert_user(session)
    await insert_company_member(session, buyer.company_id, member, role="member")
    async with as_user(session, member, buyer.company_id):
      assert (await insert(session, buyer, user_id=member))["self_billing_number"] == 1
    assert await next_number(session, buyer) == 2

  async def test_leaves_ordinary_supplier_invoices_alone(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    assert numbers(await insert_ordinary(session, buyer, "LF-1")) == ("LF-1", None)
    assert await next_number(session, buyer) == 1


class TestSelfBillingFields:
  async def test_refuses_a_self_billing_invoice_without_an_agreement_and_an_agreement_on_an_ordinary_one(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    for columns in ({"ref": None}, {"ref": "  "}, {"self_billed": False, "number": "LF-1", "snapshot": None}):
      async with refused(session) as refusal:
        await insert(session, buyer, **columns)
      assert refusal.constraint == "supplier_invoices_self_billing_fields", columns

  async def test_refuses_a_prefix_ending_in_a_digit(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    async with refused(session) as refusal:
      await session.execute(text("UPDATE company_settings SET self_billing_prefix = 'SF1' WHERE company_id = :c"), {"c": buyer.company_id})
    assert refusal.constraint == "company_settings_self_billing_prefix_check"


class TestGuardSelfBillingIdentity:
  async def test_keeps_the_number_the_agreement_and_the_parties_of_an_issued_invoice(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    invoice_id = (await insert(session, buyer))["id"]
    for assignment in ("supplier_invoice_number = 'SF-099'", "self_billing_agreement_ref = 'Annat'", "self_billing_snapshot = '{}'"):
      async with refused(session, "SI_SELF_BILL_IMMUTABLE"):
        await update(session, invoice_id, assignment)

  async def test_lets_the_lifecycle_move_status_payments_and_the_document_link(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    invoice_id = (await insert(session, buyer))["id"]
    document_id = await insert_document(session, buyer.seeded, None)
    await update(session, invoice_id, "status = 'paid', paid_amount = 1250, remaining_amount = 0, document_id = :d", d=document_id)
    row = (await session.execute(text("SELECT status, document_id FROM supplier_invoices WHERE id = :id"), {"id": invoice_id})).one()
    assert tuple(row) == ("paid", document_id)

  async def test_refuses_turning_an_ordinary_invoice_into_a_self_billing_one(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    ordinary = await insert_ordinary(session, buyer, "LF-2")
    async with refused(session, "SI_SELF_BILL_IMMUTABLE"):
      await update(
        session,
        ordinary["id"],
        "is_self_billed = true, self_billing_number = 1, self_billing_agreement_ref = 'A', self_billing_snapshot = CAST(:s AS jsonb)",
        s=SNAPSHOT,
      )

  async def test_allows_a_delete_before_the_document_exists_never_after(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    unarchived = await insert(session, buyer)
    assert await delete(session, unarchived["id"]) == 1

    archived = await insert(session, buyer)
    await update(session, archived["id"], "document_id = :d", d=await insert_document(session, buyer.seeded, None))
    async with refused(session, "SI_SELF_BILL_IMMUTABLE"):
      await delete(session, archived["id"])

  async def test_leaves_edits_of_an_ordinary_invoice_alone(self, session: AsyncSession) -> None:
    buyer = await seed(session)
    ordinary = await insert_ordinary(session, buyer, "LF-3")
    await update(session, ordinary["id"], "supplier_invoice_number = 'LF-3B'")
    assert await delete(session, ordinary["id"]) == 1
