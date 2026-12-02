"""Port of tests/pg/accrual-schedules.pg.test.ts (migration 20260623120000_accrual_schedules): the CHECK constraints
of accrual_schedules and accrual_schedule_installments, the posted-installment immutability trigger, the verifikat
protection of an installment's journal entry, tenant isolation, the delete guards, and the accrual columns on
supplier_invoice_items.

Rows are written as the TS wrote them through the superuser pool: outside any user context, so the writer-role
triggers stay inert. Accounted's RLS isolation case runs inside api.companies.scoping.company_scope, the CompanyScoped
hook that replaces RLS (PLAN 4.2).

'lets owners delete only unposted rows' pinned the integrity half of the two DELETE policies ("delete own-company
accrual_installments": journal_entry_id IS NULL; "delete own-company accrual_schedules": no posted installment). The
tenancy half is the app's (PLAN 4.1 step 4); the integrity half is kept in SQL (PLAN 4.1 step 5) as the BEFORE DELETE
triggers enforce_accrual_installment_delete_guard and enforce_accrual_schedule_delete_guard (revision
0005_accrual_delete_guards). Where RLS filtered the posted row out (rowCount 0), the trigger raises.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies.scoping import company_scope
from api.models.bookkeeping import AccrualSchedule, AccrualScheduleInstallment
from api.tests.fixtures.pg import Seeded, as_user, insert_draft_journal_entry, insert_user, refused, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_UNSET: Any = object()


class Ctx:
  def __init__(self, seeded: Seeded, supplier_id: UUID, supplier_invoice_id: UUID) -> None:
    self.seeded = seeded
    self.user_id = seeded.user_id
    self.company_id = seeded.company_id
    self.supplier_id = supplier_id
    self.supplier_invoice_id = supplier_invoice_id


async def insert_supplier(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Försäkrings AB')"),
    {"id": supplier_id, "u": user_id, "c": company_id},
  )
  return supplier_id


async def insert_supplier_invoice(session: AsyncSession, company_id: UUID, user_id: UUID, supplier_id: UUID) -> UUID:
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
         subtotal, vat_amount, total)
      VALUES (:id, :u, :c, :s, floor(random() * 1000000)::int, :number, '2026-01-15', '2026-02-14', 12000, 3000, 15000)
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "s": supplier_id, "number": f"F-{str(invoice_id)[:8]}"},
  )
  return invoice_id


async def insert_schedule(
  session: AsyncSession,
  ctx: Ctx,
  *,
  direction: str = "expense",
  supplier_invoice_id: Any = _UNSET,
  invoice_id: UUID | None = None,
  balance_account: str = "1730",
  target_account: str = "6310",
  period_start: str = "2026-01-01",
  period_end: str = "2026-12-31",
) -> UUID:
  schedule_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO accrual_schedules
        (id, user_id, company_id, direction, supplier_invoice_id, invoice_id, balance_account, target_account,
         total_amount, period_start, period_end, months)
      VALUES (:id, :u, :c, :direction, :si, :inv, :balance, :target, 12000, CAST(CAST(:start AS text) AS date), CAST(CAST(:end AS text) AS date), 12)
    """),
    {
      "id": schedule_id,
      "u": ctx.user_id,
      "c": ctx.company_id,
      "direction": direction,
      "si": ctx.supplier_invoice_id if supplier_invoice_id is _UNSET else supplier_invoice_id,
      "inv": invoice_id,
      "balance": balance_account,
      "target": target_account,
      "start": period_start,
      "end": period_end,
    },
  )
  return schedule_id


async def insert_customer_invoice(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
         vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :customer, :number, '2026-01-15', '2026-02-14', 'SEK', 12000, 3000, 15000,
              'standard_25', 25, 'sent', 0, 15000)
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "customer": customer_id, "number": f"F-{str(invoice_id)[:8]}"},
  )
  return invoice_id


async def insert_installment(
  session: AsyncSession,
  ctx: Ctx,
  schedule_id: UUID,
  *,
  period_month: str = "2026-01-01",
  status: str = "pending",
  journal_entry_id: UUID | None = None,
) -> UUID:
  installment_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO accrual_schedule_installments
        (id, user_id, company_id, schedule_id, period_month, amount, status, journal_entry_id)
      VALUES (:id, :u, :c, :s, CAST(CAST(:month AS text) AS date), 1000, :status, :je)
    """),
    {"id": installment_id, "u": ctx.user_id, "c": ctx.company_id, "s": schedule_id, "month": period_month, "status": status, "je": journal_entry_id},
  )
  return installment_id


async def seed_schedule_context(session: AsyncSession) -> Ctx:
  seeded = await seed_company(session)
  supplier_id = await insert_supplier(session, seeded.company_id, seeded.user_id)
  supplier_invoice_id = await insert_supplier_invoice(session, seeded.company_id, seeded.user_id, supplier_id)
  return Ctx(seeded, supplier_id, supplier_invoice_id)


class TestAccrualSchedulesConstraints:
  async def test_rejects_a_schedule_without_any_source_invoice(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    async with refused(session, "(?i)one_source|direction_matches_source"):
      await insert_schedule(session, ctx, supplier_invoice_id=None)

  async def test_rejects_a_direction_that_does_not_match_the_source_side(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    # Accounts are valid for the 'revenue' direction so the only violated constraint is direction_matches_source
    # (supplier invoice -> expense).
    async with refused(session, "(?i)direction_matches_source"):
      await insert_schedule(session, ctx, direction="revenue", balance_account="2970", target_account="3001")

  async def test_rejects_period_end_before_period_start(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    async with refused(session, "(?i)period_valid"):
      await insert_schedule(session, ctx, period_start="2026-06-01", period_end="2026-01-31")

  @behind_pin("files", "tests/pg/accrual-schedules.pg.test.ts", "accrual_schedules_balance_account_range accepts 17xx and 29xx for both directions at the pin")
  async def test_rejects_a_non_17xx_balance_account_on_an_expense_schedule(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    async with refused(session, "(?i)balance_account_range"):
      await insert_schedule(session, ctx, balance_account="2970")
    async with refused(session, "(?i)balance_account_range"):
      await insert_schedule(session, ctx, balance_account="5010")

  @behind_pin("files", "tests/pg/accrual-schedules.pg.test.ts", "accrual_schedules_balance_account_range accepts 17xx and 29xx for both directions at the pin")
  async def test_rejects_a_non_29xx_balance_account_on_a_revenue_schedule(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    invoice_id = await insert_customer_invoice(session, ctx.company_id, ctx.user_id)
    async with refused(session, "(?i)balance_account_range"):
      await insert_schedule(session, ctx, direction="revenue", supplier_invoice_id=None, invoice_id=invoice_id, balance_account="1730", target_account="3001")

    # The mirrored valid combination passes.
    schedule_id = await insert_schedule(
      session, ctx, direction="revenue", supplier_invoice_id=None, invoice_id=invoice_id, balance_account="2970", target_account="3001"
    )
    assert schedule_id is not None

  async def test_rejects_an_implausible_bas_target_account(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    async with refused(session, "(?i)target_account_range"):
      await insert_schedule(session, ctx, target_account="9999")
    async with refused(session, "(?i)target_account_range"):
      await insert_schedule(session, ctx, target_account="631")


class TestAccrualScheduleInstallmentsConstraints:
  async def test_rejects_a_period_month_that_is_not_the_first_day_of_a_month(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    schedule_id = await insert_schedule(session, ctx)
    async with refused(session, "(?i)month_normalized"):
      await insert_installment(session, ctx, schedule_id, period_month="2026-02-15")

  async def test_rejects_two_installments_for_the_same_schedule_and_month(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    schedule_id = await insert_schedule(session, ctx)
    await insert_installment(session, ctx, schedule_id, period_month="2026-03-01")
    async with refused(session, "(?i)duplicate|unique"):
      await insert_installment(session, ctx, schedule_id, period_month="2026-03-01")

  async def test_rejects_status_posted_without_a_journal_entry_link(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    schedule_id = await insert_schedule(session, ctx)
    async with refused(session, "(?i)posted_consistent"):
      await insert_installment(session, ctx, schedule_id, status="posted", journal_entry_id=None)


class TestPostedInstallmentImmutabilityAndVerifikatProtection:
  async def test_freezes_amount_and_period_month_once_a_journal_entry_is_linked(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    schedule_id = await insert_schedule(session, ctx)
    entry_id = await insert_draft_journal_entry(session, ctx.seeded)
    installment_id = await insert_installment(session, ctx, schedule_id, status="posted", journal_entry_id=entry_id)

    async with refused(session, "(?i)posted accrual installment"):
      await session.execute(text("UPDATE accrual_schedule_installments SET amount = 999 WHERE id = :id"), {"id": installment_id})

    # Non-financial fields stay editable (cron error bookkeeping).
    result = await session.execute(text("UPDATE accrual_schedule_installments SET last_error = 'x' WHERE id = :id"), {"id": installment_id})
    assert result.rowcount == 1  # type: ignore[attr-defined]

  async def test_blocks_deleting_a_journal_entry_referenced_by_an_installment(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    schedule_id = await insert_schedule(session, ctx)
    entry_id = await insert_draft_journal_entry(session, ctx.seeded)
    await insert_installment(session, ctx, schedule_id, status="posted", journal_entry_id=entry_id)

    # The engine-level delete guard fires before the FK RESTRICT can: either layer blocking the delete satisfies the
    # verifikat-protection invariant.
    async with refused(session, "(?i)foreign key|violates|cannot delete journal entries"):
      await session.execute(text("DELETE FROM journal_entries WHERE id = :id"), {"id": entry_id})


class TestAccrualTenantIsolation:
  async def test_isolates_schedules_and_installments_by_company(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    schedule_id = await insert_schedule(session, ctx)
    await insert_installment(session, ctx, schedule_id)
    stranger = await insert_user(session)

    async with company_scope(session, ctx.user_id, ctx.company_id):
      owner_schedules = (await session.execute(select(AccrualSchedule.id).where(AccrualSchedule.id == schedule_id))).all()
    assert len(owner_schedules) == 1

    # The stranger names the owner's company, of which they are not a member: nothing is visible, as RLS showed nothing.
    async with company_scope(session, stranger, ctx.company_id):
      stranger_schedules = (await session.execute(select(AccrualSchedule.id).where(AccrualSchedule.id == schedule_id))).all()
      stranger_installments = (await session.execute(select(AccrualScheduleInstallment.id).where(AccrualScheduleInstallment.schedule_id == schedule_id))).all()
    assert stranger_schedules == []
    assert stranger_installments == []

  async def test_lets_owners_delete_only_unposted_rows(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)
    schedule_id = await insert_schedule(session, ctx)
    entry_id = await insert_draft_journal_entry(session, ctx.seeded)
    posted_id = await insert_installment(session, ctx, schedule_id, period_month="2026-01-01", status="posted", journal_entry_id=entry_id)
    pending_id = await insert_installment(session, ctx, schedule_id, period_month="2026-02-01")

    # Accounted's DELETE policies filtered these rows out (rowCount 0); the delete-guard triggers refuse them.
    async with as_user(session, ctx.user_id, ctx.company_id):
      async with refused(session, "(?i)cannot delete a posted accrual installment"):
        await session.execute(text("DELETE FROM accrual_schedule_installments WHERE id = :id"), {"id": posted_id})

      async with refused(session, "(?i)cannot delete an accrual schedule with posted installments"):
        await session.execute(text("DELETE FROM accrual_schedules WHERE id = :id"), {"id": schedule_id})

      pending = await session.execute(text("DELETE FROM accrual_schedule_installments WHERE id = :id"), {"id": pending_id})
      assert pending.rowcount == 1  # type: ignore[attr-defined]

    remaining = (await session.execute(text("SELECT id FROM accrual_schedule_installments WHERE schedule_id = :s"), {"s": schedule_id})).scalars().all()
    assert remaining == [posted_id]
    assert (await session.execute(text("SELECT count(*) FROM accrual_schedules WHERE id = :s"), {"s": schedule_id})).scalar_one() == 1


class TestInvoiceItemAccrualColumns:
  async def test_rejects_a_period_start_without_an_end_and_non_17xx_balance_accounts(self, session: AsyncSession) -> None:
    ctx = await seed_schedule_context(session)

    async def insert_item(columns: str, values: str) -> None:
      await session.execute(
        text(f"""
          INSERT INTO supplier_invoice_items (supplier_invoice_id, description, line_total, account_number, {columns})
          VALUES (:si, 'Försäkring', 12000, '6310', {values})
        """),
        {"si": ctx.supplier_invoice_id},
      )

    async with refused(session, "(?i)accrual_atomic"):
      await insert_item("accrual_period_start", "'2026-01-01'")
    async with refused(session, "(?i)account_range"):
      await insert_item("accrual_period_start, accrual_period_end, accrual_balance_account", "'2026-01-01', '2026-12-31', '5010'")
    await insert_item("accrual_period_start, accrual_period_end, accrual_balance_account", "'2026-01-01', '2026-12-31', '1730'")
    count = (
      await session.execute(text("SELECT count(*) FROM supplier_invoice_items WHERE supplier_invoice_id = :si"), {"si": ctx.supplier_invoice_id})
    ).scalar_one()
    assert count == 1
