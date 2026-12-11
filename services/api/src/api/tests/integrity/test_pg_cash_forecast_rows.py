"""Port of tests/pg/cash-forecast-rows.pg.test.ts: the forecast rows of the liquidity forecast (migration
20261031121500_cash_forecast_rows.sql, accounted#136).

Members read their companies' rows, a writing member of the active company writes them, nobody deletes one (a row
is cancelled by status), an outside key is unique per company, and a row never points at another company's invoice,
bank row or dimension value (the kept cash_forecast_rows_same_company trigger).

Accounted's RLS, in Fortknox (PLAN 4.1 step 4, 4.2):
- the SELECT policy is the CompanyScoped hook (api.companies.scoping.company_scope);
- the INSERT/UPDATE policies (the active company, a writing member): no trigger carries them on this table, so the
  write that does carries them, the upsert_cash_forecast_rows port (api.reports.forecast_rows, a stub until
  reports.api.11). The viewer / other-company case and the two batch upsert cases are needs_stub.
Dropped under PLAN 4.1 step 4: the 'never deletes a row' half of the delete case (no DELETE grant for authenticated
or service_role; no roles or grants in Fortknox, and no delete path for the table exists). Its 'hidden from other
companies' half runs.

The service-role and superuser writes are plain statements in the test's session; audit rows read back in write
order (`created_at, xmin`) because each write is a `step()`.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.port_stub import PortStub
from api.companies.scoping import company_scope
from api.models.platform import CashForecastRow
from api.reports.forecast_rows import upsert_cash_forecast_rows
from api.tests.fixtures.pg import (
  Seeded,
  as_user,
  insert_company,
  insert_company_member,
  insert_transaction,
  insert_user,
  refused,
  scalar,
  seed_company,
  set_active_company,
  step,
)
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UPSERT = pytest.mark.needs_stub("api.reports.forecast_rows.upsert_cash_forecast_rows")

INSERT = """INSERT INTO cash_forecast_rows
  (company_id, expected_date, amount, direction, category, source, external_source, external_id)
  VALUES (:c, '2026-11-20', :amount, :direction, 'revenue', 'api', :source, :ext) RETURNING id"""


async def seed(session: AsyncSession) -> Seeded:
  seeded = await seed_company(session)
  await set_active_company(session, seeded.user_id, seeded.company_id)
  return seeded


async def insert_row(session: AsyncSession, company_id: UUID, amount: int, direction: str, source: str | None = None, ext: str | None = None) -> UUID:
  async with session.begin_nested():
    return (await session.execute(text(INSERT), {"c": company_id, "amount": amount, "direction": direction, "source": source, "ext": ext})).scalar_one()


async def insert_invoice(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, total, currency, document_type, status, creation_complete)
      VALUES (:id, :u, :c, :customer, :number, '2026-11-02', '2026-12-02', 1250, 'SEK', 'invoice', 'draft', true)
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "customer": customer_id, "number": f"F-{str(invoice_id)[:8]}"},
  )
  return invoice_id


@asynccontextmanager
async def write_refused(session: AsyncSession) -> AsyncIterator[None]:
  """The write is refused by the port, not by its stub."""
  with pytest.raises(Exception) as raised:
    async with session.begin_nested():
      yield
  assert not isinstance(raised.value, PortStub)


def batch(amount: int) -> list[dict[str, Any]]:
  return [
    {"external_source": "boom", "external_id": "b-1", "expected_date": "2026-11-20", "amount": amount, "direction": "in", "category": "revenue"},
    {
      "external_source": "boom",
      "external_id": "b-2",
      "expected_date": "2026-11-21",
      "amount": amount,
      "direction": "in",
      "category": "revenue",
      "confidence": "firm",
    },
  ]


def shown(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  keys = ("external_id", "amount", "source", "confidence", "created_by")
  return sorted(({k: r[k] for k in keys} for r in rows), key=lambda r: r["external_id"])


class TestCashForecastRows:
  async def test_lets_a_writing_member_of_the_active_company_add_and_change_a_row_and_read_it_back(self, session: AsyncSession) -> None:
    s = await seed(session)
    async with as_user(session, s.user_id, s.company_id):
      row_id = await insert_row(session, s.company_id, 25000, "in", "boom", "booking-1")
      await session.execute(text("UPDATE cash_forecast_rows SET amount = 26000, status = 'cancelled' WHERE id = :id"), {"id": row_id})
    async with company_scope(session, s.user_id, s.company_id):
      read = (
        await session.execute(
          select(CashForecastRow.amount, CashForecastRow.status, CashForecastRow.currency, CashForecastRow.confidence).where(CashForecastRow.id == row_id)
        )
      ).one()
    assert (read.amount, str(read.status), read.currency, str(read.confidence)) == (Decimal("26000.00"), "cancelled", "SEK", "likely")

  @UPSERT
  async def test_refuses_a_viewer_and_a_company_that_is_not_the_active_one(self, session: AsyncSession) -> None:
    s = await seed(session)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    await set_active_company(session, viewer, s.company_id)
    async with as_user(session, viewer, s.company_id):
      async with write_refused(session):
        await upsert_cash_forecast_rows(session, s.company_id, "manual", viewer, batch(100))
    other = await insert_company(session, s.user_id)
    await insert_company_member(session, other, s.user_id, "owner")
    async with as_user(session, s.user_id, s.company_id):
      async with write_refused(session):
        await upsert_cash_forecast_rows(session, other, "manual", s.user_id, batch(100))
    assert await scalar(session, "SELECT count(*) FROM cash_forecast_rows WHERE company_id IN (:a, :b)", a=s.company_id, b=other) == 0

  async def test_hides_a_row_from_other_companies(self, session: AsyncSession) -> None:
    s = await seed(session)
    row_id = await insert_row(session, s.company_id, 500, "out")
    stranger = await seed(session)
    async with company_scope(session, stranger.user_id, stranger.company_id):
      assert list((await session.execute(select(CashForecastRow.id).where(CashForecastRow.id == row_id))).scalars()) == []
    async with company_scope(session, s.user_id, s.company_id):
      assert list((await session.execute(select(CashForecastRow.id).where(CashForecastRow.id == row_id))).scalars()) == [row_id]

  async def test_lets_the_service_role_upsert_on_the_outside_key_and_keeps_rows_without_a_key_apart(self, session: AsyncSession) -> None:
    s = await seed(session)
    upsert = text("""
      INSERT INTO cash_forecast_rows (company_id, expected_date, amount, direction, category, source, external_source, external_id)
      VALUES (:c, '2026-11-20', :amount, 'in', 'revenue', 'pms', 'boom', 'booking-7')
      ON CONFLICT (company_id, external_source, external_id) DO UPDATE SET amount = EXCLUDED.amount
      RETURNING id, amount
    """)
    first = (await session.execute(upsert, {"c": s.company_id, "amount": 1000})).one()
    second = (await session.execute(upsert, {"c": s.company_id, "amount": 1200})).one()
    assert second.id == first.id
    assert second.amount == Decimal("1200.00")
    # Two typed-in rows (no key) never collide.
    await insert_row(session, s.company_id, 10, "out")
    await insert_row(session, s.company_id, 10, "out")
    assert await scalar(session, "SELECT count(*) FROM cash_forecast_rows WHERE company_id = :c", c=s.company_id) == 3

  async def test_refuses_a_zero_amount_a_half_outside_key_another_currency_and_two_invoices_at_once(self, session: AsyncSession) -> None:
    s = await seed(session)
    async with refused(session, "check constraint"):
      await insert_row(session, s.company_id, 0, "in")
    async with refused(session, "cash_forecast_rows_external_pair"):
      await insert_row(session, s.company_id, 10, "in", "boom")
    async with refused(session, "check constraint"):
      await session.execute(
        text("""INSERT INTO cash_forecast_rows (company_id, expected_date, amount, direction, category, source, currency)
                VALUES (:c, '2026-11-20', 10, 'in', 'other', 'manual', 'EUR')"""),
        {"c": s.company_id},
      )
    invoice_id = await insert_invoice(session, s.company_id, s.user_id)
    async with refused(session, "cash_forecast_rows_one_invoice|another company"):
      await session.execute(
        text("""INSERT INTO cash_forecast_rows (company_id, expected_date, amount, direction, category, source, invoice_id, supplier_invoice_id)
                VALUES (:c, '2026-11-20', 10, 'in', 'other', 'manual', :i, :si)"""),
        {"c": s.company_id, "i": invoice_id, "si": uuid4()},
      )

  async def test_refuses_an_invoice_or_a_bank_row_of_another_company_also_for_the_service_role(self, session: AsyncSession) -> None:
    s = await seed(session)
    other = await seed(session)
    foreign_invoice = await insert_invoice(session, other.company_id, other.user_id)
    foreign_tx = await insert_transaction(session, other.company_id, other.user_id)
    own_invoice = await insert_invoice(session, s.company_id, s.user_id)
    with_invoice = text("""INSERT INTO cash_forecast_rows (company_id, expected_date, amount, direction, category, source, invoice_id)
      VALUES (:c, '2026-11-20', 10, 'in', 'revenue', 'api', :i) RETURNING id""")
    async with refused(session, "belongs to another company"):
      await session.execute(with_invoice, {"c": s.company_id, "i": foreign_invoice})
    row_id = (await session.execute(with_invoice, {"c": s.company_id, "i": own_invoice})).scalar_one()
    async with refused(session, "belongs to another company"):
      await session.execute(
        text("UPDATE cash_forecast_rows SET status = 'realised', matched_transaction_id = :t WHERE id = :id"), {"id": row_id, "t": foreign_tx}
      )
    # A matched bank row only on a realised row.
    own_tx = await insert_transaction(session, s.company_id, s.user_id)
    async with refused(session, "cash_forecast_rows_matched_only_realised"):
      await session.execute(text("UPDATE cash_forecast_rows SET matched_transaction_id = :t WHERE id = :id"), {"id": row_id, "t": own_tx})

  async def test_lets_one_bank_transaction_realise_one_forecast_row_only_also_for_the_service_role(self, session: AsyncSession) -> None:
    s = await seed(session)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=1000)
    rows = list(
      (
        await session.execute(
          text("""INSERT INTO cash_forecast_rows (company_id, expected_date, amount, direction, category, source)
                  VALUES (:c, '2026-11-20', 1000, 'in', 'revenue', 'manual'), (:c, '2026-11-21', 1000, 'in', 'revenue', 'manual')
                  RETURNING id"""),
          {"c": s.company_id},
        )
      ).scalars()
    )
    realise = text("UPDATE cash_forecast_rows SET status = 'realised', matched_transaction_id = :t WHERE id = :id")
    await session.execute(realise, {"id": rows[0], "t": tx})
    async with refused(session, "uq_cash_forecast_rows_matched_transaction"):
      await session.execute(realise, {"id": rows[1], "t": tx})
    realised = list((await session.execute(text("SELECT id FROM cash_forecast_rows WHERE matched_transaction_id = :t"), {"t": tx})).scalars())
    assert realised == [rows[0]]
    # Rows without a match never collide.
    assert await scalar(session, "SELECT count(*) FROM cash_forecast_rows WHERE company_id = :c AND matched_transaction_id IS NULL", c=s.company_id) == 1

  async def test_writes_the_audit_log_and_keeps_the_row_when_its_draft_invoice_is_deleted(self, session: AsyncSession) -> None:
    s = await seed(session)
    invoice_id = await insert_invoice(session, s.company_id, s.user_id)
    async with session.begin_nested():
      row_id = (
        await session.execute(
          text("""INSERT INTO cash_forecast_rows (company_id, expected_date, amount, direction, category, source, invoice_id)
                  VALUES (:c, '2026-11-20', 1250, 'in', 'revenue', 'manual', :i) RETURNING id"""),
          {"c": s.company_id, "i": invoice_id},
        )
      ).scalar_one()
    await step(session, text("DELETE FROM invoices WHERE id = :i"), {"i": invoice_id})
    after = (await session.execute(text("SELECT invoice_id, status FROM cash_forecast_rows WHERE id = :id"), {"id": row_id})).one()
    assert (after.invoice_id, after.status) == (None, "open")
    audit = (
      await session.execute(
        text("""SELECT action, company_id FROM audit_log WHERE table_name = 'cash_forecast_rows' AND record_id = :id
                ORDER BY created_at, xmin::text::bigint"""),
        {"id": row_id},
      )
    ).all()
    assert [r.action for r in audit] == ["INSERT", "UPDATE"]
    assert audit[0].company_id == s.company_id

  @UPSERT
  async def test_upserts_a_batch_by_the_outside_key_in_one_statement_and_leaves_a_row_that_is_no_longer_open_alone(self, session: AsyncSession) -> None:
    s = await seed(session)
    first = await upsert_cash_forecast_rows(session, s.company_id, "pms", s.user_id, batch(100))
    assert shown(first) == [
      {"external_id": "b-1", "amount": Decimal("100.00"), "source": "pms", "confidence": "likely", "created_by": s.user_id},
      {"external_id": "b-2", "amount": Decimal("100.00"), "source": "pms", "confidence": "firm", "created_by": s.user_id},
    ]
    await session.execute(text("UPDATE cash_forecast_rows SET status = 'cancelled' WHERE company_id = :c AND external_id = 'b-2'"), {"c": s.company_id})

    other = await insert_user(session)
    second = await upsert_cash_forecast_rows(session, s.company_id, "api", other, batch(250))
    # b-1 updated with the source and author of its first write; b-2 cancelled and not answered.
    assert shown(second) == [{"external_id": "b-1", "amount": Decimal("250.00"), "source": "pms", "confidence": "likely", "created_by": s.user_id}]
    cancelled = (
      await session.execute(text("SELECT amount, status FROM cash_forecast_rows WHERE company_id = :c AND external_id = 'b-2'"), {"c": s.company_id})
    ).one()
    assert (cancelled.amount, cancelled.status) == (Decimal("100.00"), "cancelled")

  @UPSERT
  async def test_runs_the_batch_upsert_for_a_browser_session_the_writer_is_the_session_a_viewer_is_refused(self, session: AsyncSession) -> None:
    s = await seed(session)
    other = await insert_user(session)
    async with as_user(session, s.user_id, s.company_id):
      own = await upsert_cash_forecast_rows(session, s.company_id, "manual", other, batch(10))
    assert [r["created_by"] for r in own] == [s.user_id, s.user_id]

    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")
    await set_active_company(session, viewer, s.company_id)
    async with as_user(session, viewer, s.company_id):
      async with write_refused(session):
        await upsert_cash_forecast_rows(session, s.company_id, "manual", viewer, batch(20))
