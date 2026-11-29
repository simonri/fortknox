"""Ports of the invoicing schema suites of tests/pg (invoicing.tests.01) on the migrated database:

- credit-note-amount-cap.pg.test.ts (11) and credit-note-creation-guards.pg.test.ts (2): the
  enforce_credit_note_total_within_original trigger and the posted credit-note source index.
- invoices-remaining-amount-guard.pg.test.ts (8): the invoices_derive_remaining_amount trigger.
- invoice-email-reply-to.pg.test.ts (2), invoice-rows-completed-event.pg.test.ts (3),
  recurring-schedule-text-rows.pg.test.ts (3), rot-rut-avdrag.pg.test.ts (7): columns, CHECKs and indexes.
- invoice-payments-manual-rows.pg.test.ts (3): the payment-row indexes the transaction-less settle relies on.
- employee-recurring-lines.pg.test.ts (7): the CHECKs and FKs, with the RLS cases mapped as PLAN 4.1 step 4 and 4.2
  drop RLS: reads isolate inside api.companies.scoping.company_scope (the CompanyScoped hook); the write policies'
  `current_user_can_write()` is require_write_permission, which every writing route runs, so a viewer and a stranger
  are refused there, and a stranger's scoped ORM delete reaches no row.

Accounted's superuser pool writes are the test session's statements; one expected to fail runs in `refused()`.
"""

import json
import re
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.auth.service import require_write_permission
from api.companies.scoping import company_scope
from api.models.invoicing import EmployeeRecurringLine, InvoicePayment
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  insert_company,
  insert_company_member,
  insert_posted_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
  set_active_company,
)
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_UNSET: Any = object()


async def insert_row(session: AsyncSession, table: str, **values: Any) -> UUID:
  values = {"id": uuid4(), **values}
  await session.execute(text(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def index_def(session: AsyncSession, name: str) -> list[str]:
  rows = await session.execute(text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = :n"), {"n": name})
  return [r[0] for r in rows]


# ── credit-note-amount-cap.pg.test.ts ───────────────────────────────────────────────────────────────────────────


async def cap_invoice(
  session: AsyncSession, s: Seeded, number: str, total: Decimal | int | str, *, currency: Any = _UNSET, status: Any = _UNSET, credited: UUID | None = None
) -> UUID:
  """The suite's insertInvoice: an explicit None inserts NULL (both columns are nullable with a default)."""
  async with session.begin_nested():
    return await insert_row(
      session,
      "invoices",
      user_id=s.user_id,
      company_id=s.company_id,
      invoice_number=f"{number}-{uuid4()}",
      invoice_date=date(2026, 7, 26),
      due_date=date(2026, 7, 26),
      status="sent" if status is _UNSET else status,
      currency="SEK" if currency is _UNSET else currency,
      total=Decimal(str(total)),
      credited_invoice_id=credited,
    )


class TestCreditNoteAmountCap:
  async def test_drops_the_old_one_credit_note_per_invoice_unique_index(self, session: AsyncSession) -> None:
    assert await index_def(session, "uq_invoices_company_credited_invoice") == []

  async def test_allows_two_partial_credit_notes_that_stay_within_the_original_total(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await cap_invoice(session, s, "F", 12500)
    await cap_invoice(session, s, "KR1", -5000, credited=original)
    await cap_invoice(session, s, "KR2", -7500, credited=original)
    credited = await scalar(session, "SELECT COALESCE(SUM(ABS(total)), 0) FROM invoices WHERE credited_invoice_id = :o", o=original)
    assert credited == Decimal(12500)

  async def test_refuses_a_credit_note_that_pushes_the_credited_total_past_the_original(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await cap_invoice(session, s, "F", 12500)
    await cap_invoice(session, s, "KR1", -10000, credited=original)
    async with refused(session, "(?i)exceeds the invoice total"):
      await cap_invoice(session, s, "KR2", "-2500.02", credited=original)

  async def test_still_refuses_two_full_mirrors_of_the_same_invoice(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await cap_invoice(session, s, "F", 12500)
    await cap_invoice(session, s, "KR1", -12500, credited=original)
    async with refused(session, "(?i)exceeds the invoice total"):
      await cap_invoice(session, s, "KR2", -12500, credited=original)

  async def test_frees_the_credited_amount_again_when_a_credit_note_is_cancelled(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await cap_invoice(session, s, "F", 12500)
    first = await cap_invoice(session, s, "KR1", -12500, credited=original)
    await session.execute(text("UPDATE invoices SET status = 'cancelled' WHERE id = :id"), {"id": first})
    assert await cap_invoice(session, s, "KR2", -12500, credited=original)

  async def test_counts_a_null_status_sibling_against_the_cap(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await cap_invoice(session, s, "F", 12500)
    await cap_invoice(session, s, "KR1", -12500, status=None, credited=original)
    async with refused(session, "(?i)exceeds the invoice total"):
      await cap_invoice(session, s, "KR2", -12500, credited=original)

  async def test_caps_an_incoming_null_status_credit_note_instead_of_treating_it_as_cancelled(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await cap_invoice(session, s, "F", 12500)
    await cap_invoice(session, s, "KR1", -12500, credited=original)
    async with refused(session, "(?i)exceeds the invoice total"):
      await cap_invoice(session, s, "KR2", -12500, status=None, credited=original)

  async def test_refuses_a_credit_note_denominated_in_another_currency_than_the_original(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await cap_invoice(session, s, "F", 12500, currency="SEK")
    async with refused(session, "(?i)currency"):
      await cap_invoice(session, s, "KR", -1000, currency="EUR", credited=original)

  async def test_treats_a_null_currency_as_sek_on_both_sides_of_the_assert(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    eur_original = await cap_invoice(session, s, "F", 12500, currency="EUR")
    async with refused(session, "(?i)currency"):
      await cap_invoice(session, s, "KR", -1000, currency=None, credited=eur_original)
    sek_original = await cap_invoice(session, s, "F2", 12500, currency="SEK")
    assert await cap_invoice(session, s, "KR2", -1000, currency=None, credited=sek_original)

  async def test_rejects_a_credit_note_that_references_another_tenants_invoice(self, session: AsyncSession) -> None:
    victim = await seed_company(session)
    attacker = await seed_company(session)
    victim_invoice = await cap_invoice(session, victim, "F", "98765.43")
    async with refused(session, "(?i)not found for credit note") as refusal:
      await cap_invoice(session, attacker, "KR", -1000, credited=victim_invoice)
    # The exception must not leak the victim invoice's figures.
    assert "98765.43" not in refusal.message

  async def test_leaves_ordinary_invoices_untouched(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await cap_invoice(session, s, "F", 12500)


# ── credit-note-creation-guards.pg.test.ts ──────────────────────────────────────────────────────────────────────


class TestCreditNoteCreationGuards:
  async def test_refuses_a_second_full_value_credit_note_for_the_same_original(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await cap_invoice(session, s, "F", 12500)
    await cap_invoice(session, s, "KR", -12500, credited=original)
    async with refused(session, "(?i)exceeds the invoice total"):
      await cap_invoice(session, s, "KR", -12500, credited=original)

  async def test_persists_the_completion_marker_and_installs_a_unique_posted_source_guard(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await insert_row(
      session,
      "invoices",
      user_id=s.user_id,
      company_id=s.company_id,
      invoice_number=f"KR-{uuid4()}",
      invoice_date=date(2026, 7, 15),
      due_date=date(2026, 7, 15),
      total=Decimal(0),
      creation_complete=False,
    )
    assert await scalar(session, "SELECT creation_complete FROM invoices WHERE id = :id", id=invoice_id) is False

    definitions = await index_def(session, "uq_posted_credit_note_journal_source")
    assert len(definitions) == 1
    assert "UNIQUE" in definitions[0]
    assert re.search(r"source_type.*credit_note", definitions[0])
    assert re.search(r"status.*posted", definitions[0])


# ── invoices-remaining-amount-guard.pg.test.ts ──────────────────────────────────────────────────────────────────


class TestInvoicesDeriveRemainingAmount:
  async def remaining(self, session: AsyncSession, s: Seeded, customer_id: UUID, **columns: Any) -> float:
    invoice_id = uuid4()
    values: dict[str, Any] = {
      "id": invoice_id,
      "user_id": s.user_id,
      "company_id": s.company_id,
      "customer_id": customer_id,
      "invoice_date": date(2026, 6, 1),
      "due_date": date(2026, 6, 30),
      "currency": "SEK",
      "vat_treatment": "standard_25",
      "vat_rate": 25,
      "subtotal": 8000,
      "vat_amount": 2000,
      "total": 10000,
      # invoices_sent_requires_number: anything past draft carries a number.
      "invoice_number": None if columns.get("status") == "draft" else f"T-{str(invoice_id)[:8]}",
      **columns,
    }
    await session.execute(text(f"INSERT INTO invoices ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
    return await scalar(session, "SELECT CAST(remaining_amount AS float8) FROM invoices WHERE id = :id", id=invoice_id)

  async def customer(self, session: AsyncSession, s: Seeded) -> UUID:
    return await insert_row(session, "customers", user_id=s.user_id, company_id=s.company_id, name="Guard Cust", customer_type="swedish_business")

  async def test_trigger_exists_on_invoices(self, session: AsyncSession) -> None:
    found = await scalar(
      session,
      """
      SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
      WHERE c.relname = 'invoices' AND t.tgname = 'invoices_derive_remaining_amount' AND NOT t.tgisinternal
      """,
    )
    assert found == 1

  async def test_an_unpaid_invoice_inserted_without_remaining_amount_gets_its_total(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await self.remaining(session, s, await self.customer(session, s), status="sent") == 10000

  async def test_an_explicit_remaining_amount_is_respected(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await self.remaining(session, s, await self.customer(session, s), status="sent", remaining_amount=Decimal("4321.5")) == 4321.5

  async def test_prior_payments_and_the_rot_rut_share_are_excluded_from_what_the_customer_owes(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await self.remaining(session, s, await self.customer(session, s), status="sent", paid_amount=1000, deduction_total=3000) == 6000

  async def test_drafts_derive_too_overdue_as_well(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await self.customer(session, s)
    assert await self.remaining(session, s, customer, status="draft") == 10000
    assert await self.remaining(session, s, customer, status="overdue") == 10000

  async def test_paid_cancelled_and_credited_invoices_keep_0(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await self.customer(session, s)
    assert await self.remaining(session, s, customer, status="paid", paid_amount=10000) == 0
    assert await self.remaining(session, s, customer, status="cancelled") == 0

  async def test_credit_notes_and_non_invoice_documents_keep_0(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await self.customer(session, s)
    original = uuid4()
    await session.execute(
      text("""
        INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_date, due_date, currency,
          vat_treatment, vat_rate, subtotal, vat_amount, total, status, invoice_number)
        VALUES (:id, :u, :c, :cu, '2026-06-01', '2026-06-30', 'SEK', 'standard_25', 25, 8000, 2000, 10000, 'sent', :n)
      """),
      {"id": original, "u": s.user_id, "c": s.company_id, "cu": customer, "n": f"T-{str(original)[:8]}"},
    )
    credit = await self.remaining(session, s, customer, status="sent", credited_invoice_id=original, subtotal=-8000, vat_amount=-2000, total=-10000)
    assert credit == 0
    assert await self.remaining(session, s, customer, status="sent", document_type="proforma") == 0

  async def test_never_goes_negative_when_paid_amount_exceeds_total_on_insert(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await self.remaining(session, s, await self.customer(session, s), status="sent", paid_amount=12000) == 0


# ── invoice-email-reply-to.pg.test.ts ───────────────────────────────────────────────────────────────────────────


class TestInvoiceEmailReplyTo:
  async def test_accepts_null_and_a_plain_address(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    params = {"u": s.user_id, "c": s.company_id}
    await session.execute(text("INSERT INTO company_settings (user_id, company_id, invoice_email_reply_to) VALUES (:u, :c, NULL)"), params)
    await session.execute(text("UPDATE company_settings SET invoice_email_reply_to = 'faktura@example.test' WHERE company_id = :c"), params)
    assert await scalar(session, "SELECT invoice_email_reply_to FROM company_settings WHERE company_id = :c", c=s.company_id) == "faktura@example.test"

  async def test_rejects_a_value_that_is_not_an_email_address(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    async with refused(session, "company_settings_invoice_email_reply_to_format"):
      await session.execute(
        text("INSERT INTO company_settings (user_id, company_id, invoice_email_reply_to) VALUES (:u, :c, 'svara till mig')"),
        {"u": s.user_id, "c": s.company_id},
      )


# ── invoice-rows-completed-event.pg.test.ts ─────────────────────────────────────────────────────────────────────


class TestInvoiceRowsCompletedEvent:
  async def test_registers_invoice_rows_completed_in_the_processing_history_catalog(self, session: AsyncSession) -> None:
    rows = await session.execute(text("SELECT event_type FROM processing_event_types WHERE event_type = 'InvoiceRowsCompleted'"))
    assert [r[0] for r in rows] == ["InvoiceRowsCompleted"]

  async def test_accepts_the_event_on_the_invoice_aggregate_shaped_the_way_the_emitter_writes_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    payload = {
      "source": "complete-invoice-lines",
      "provider": "fortnox",
      "consent_id": str(uuid4()),
      "rows": 2,
      "header_updated": True,
      "header_before": {"subtotal": 1250, "vat_amount": 0, "vat_rate": 25, "vat_treatment": "standard_25"},
      "header_after": {"subtotal": 1000, "vat_amount": 250, "vat_rate": 25, "vat_treatment": "standard_25"},
    }
    row = (
      await session.execute(
        text("""
          INSERT INTO processing_history (company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload, actor, occurred_at)
          VALUES (:c, :run, 'Invoice', :i, 'InvoiceRowsCompleted', CAST(:p AS jsonb), '{"type":"cron","id":"complete-invoice-lines"}', now())
          RETURNING aggregate_type, event_type
        """),
        {"c": s.company_id, "run": uuid4(), "i": uuid4(), "p": json.dumps(payload)},
      )
    ).all()
    assert [tuple(r) for r in row] == [("Invoice", "InvoiceRowsCompleted")]

  async def test_still_refuses_an_aggregate_the_constraint_does_not_name(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    some_id = uuid4()
    async with refused(session) as refusal:
      await session.execute(
        text("""
          INSERT INTO processing_history (company_id, correlation_id, aggregate_type, aggregate_id, event_type, payload, actor, occurred_at)
          VALUES (:c, :id, 'Kitten', :id, 'InvoiceRowsCompleted', '{}'::jsonb, '{"type":"system","id":"invoice-rows-completed-test"}', now())
        """),
        {"c": s.company_id, "id": some_id},
      )
    assert refusal.sqlstate == "23514"


# ── recurring-schedule-text-rows.pg.test.ts ─────────────────────────────────────────────────────────────────────


async def seed_schedule(session: AsyncSession) -> UUID:
  s = await seed_company(session)
  customer = await insert_row(session, "customers", company_id=s.company_id, user_id=s.user_id, name="Kund AB", customer_type="swedish_business")
  row = (
    await session.execute(
      text("""
        INSERT INTO recurring_invoice_schedules (company_id, user_id, customer_id, name, day_of_month, next_run_date, period_start)
        VALUES (:c, :u, :cu, 'Retainer', 1, '2026-10-01', '2026-10-01') RETURNING id, CAST(period_start AS text) AS period_start
      """),
      {"c": s.company_id, "u": s.user_id, "cu": customer},
    )
  ).one()
  assert row.period_start == "2026-10-01"
  return row.id


class TestRecurringScheduleItemLineType:
  async def test_accepts_a_text_row_with_an_empty_description_and_zero_quantity(self, session: AsyncSession) -> None:
    schedule = await seed_schedule(session)
    await session.execute(
      text("""
        INSERT INTO recurring_invoice_schedule_items (schedule_id, sort_order, line_type, description, quantity, unit, unit_price)
        VALUES (:s, 0, 'text', '', 0, '', 0)
      """),
      {"s": schedule},
    )
    assert await scalar(session, "SELECT line_type FROM recurring_invoice_schedule_items WHERE schedule_id = :s", s=schedule) == "text"

  async def test_still_requires_a_description_and_a_positive_quantity_on_a_product_row(self, session: AsyncSession) -> None:
    schedule = await seed_schedule(session)
    for description, quantity in (("Licens", 0), ("", 1)):
      async with refused(session, "recurring_invoice_schedule_items_product_line_shape"):
        await session.execute(
          text("""
            INSERT INTO recurring_invoice_schedule_items (schedule_id, sort_order, description, quantity, unit, unit_price)
            VALUES (:s, 0, :d, :q, 'st', 100)
          """),
          {"s": schedule, "d": description, "q": quantity},
        )

  async def test_defaults_existing_style_inserts_to_product_and_rejects_unknown_line_types(self, session: AsyncSession) -> None:
    schedule = await seed_schedule(session)
    line_type = await scalar(
      session,
      """
      INSERT INTO recurring_invoice_schedule_items (schedule_id, sort_order, description, quantity, unit, unit_price)
      VALUES (:s, 0, 'Licens', 1, 'st', 100) RETURNING line_type
      """,
      s=schedule,
    )
    assert line_type == "product"
    async with refused(session, "line_type"):
      await session.execute(
        text("""
          INSERT INTO recurring_invoice_schedule_items (schedule_id, sort_order, line_type, description, quantity, unit, unit_price)
          VALUES (:s, 1, 'header', 'x', 1, 'st', 1)
        """),
        {"s": schedule},
      )


# ── rot-rut-avdrag.pg.test.ts ───────────────────────────────────────────────────────────────────────────────────


async def deduction_invoice(session: AsyncSession, **columns: Any) -> UUID:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  customer = await insert_row(session, "customers", user_id=user_id, company_id=company_id, name="Test Cust", customer_type="individual")
  return await insert_row(
    session,
    "invoices",
    user_id=user_id,
    company_id=company_id,
    customer_id=customer,
    invoice_date=date(2026, 5, 1),
    due_date=date(2026, 5, 31),
    currency="SEK",
    vat_treatment="standard_25",
    vat_rate=25,
    **columns,
  )


async def columns_of(session: AsyncSession, table: str, names: tuple[str, ...]) -> set[str]:
  rows = await session.execute(
    text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t AND column_name = ANY(:n)"),
    {"t": table, "n": list(names)},
  )
  return {r[0] for r in rows}


_ITEM_INSERT = """
  INSERT INTO invoice_items (id, invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount, {column})
  VALUES (:id, :i, 0, 'X', 1, 'st', 100, 100, 25, 25, :v)
"""


class TestRotRutAvdragSchema:
  async def test_invoice_items_has_the_new_deduction_columns(self, session: AsyncSession) -> None:
    names = ("deduction_type", "deduction_amount", "labor_hours", "work_type", "housing_designation", "apartment_number")
    assert await columns_of(session, "invoice_items", names) == set(names)

  async def test_invoices_has_the_new_deduction_columns(self, session: AsyncSession) -> None:
    names = ("deduction_total", "deduction_personnummer_encrypted", "deduction_personnummer_last4")
    assert await columns_of(session, "invoices", names) == set(names)

  async def test_deduction_type_check_rejects_values_other_than_rot_rut_null(self, session: AsyncSession) -> None:
    invoice_id = await deduction_invoice(session)
    async with refused(session):
      await session.execute(text(_ITEM_INSERT.format(column="deduction_type")), {"id": uuid4(), "i": invoice_id, "v": "invalid"})

  async def test_deduction_amount_check_rejects_negative_values(self, session: AsyncSession) -> None:
    invoice_id = await deduction_invoice(session)
    async with refused(session):
      await session.execute(text(_ITEM_INSERT.format(column="deduction_amount")), {"id": uuid4(), "i": invoice_id, "v": -100})

  async def test_valid_rot_row_inserts_cleanly_with_full_deduction_shape(self, session: AsyncSession) -> None:
    invoice_id = await deduction_invoice(session, deduction_total=3000, deduction_personnummer_last4="1234")
    item_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO invoice_items (id, invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount,
          deduction_type, deduction_amount, labor_hours, work_type, housing_designation, apartment_number)
        VALUES (:id, :i, 0, 'Snickeri', 1, 'st', 10000, 10000, 25, 2500, 'rot', 3000, 25, 'BYGG', 'Stockholm 1:23', '0301')
      """),
      {"id": item_id, "i": invoice_id},
    )
    row = (
      await session.execute(text("SELECT deduction_type, deduction_amount, work_type, housing_designation FROM invoice_items WHERE id = :id"), {"id": item_id})
    ).one()
    assert (row.deduction_type, row.deduction_amount, row.work_type, row.housing_designation) == ("rot", Decimal(3000), "BYGG", "Stockholm 1:23")

  async def test_idx_invoice_items_deduction_type_exists(self, session: AsyncSession) -> None:
    assert len(await index_def(session, "idx_invoice_items_deduction_type")) == 1

  async def test_idx_invoices_deduction_total_exists(self, session: AsyncSession) -> None:
    assert len(await index_def(session, "idx_invoices_deduction_total")) == 1


# ── invoice-payments-manual-rows.pg.test.ts ─────────────────────────────────────────────────────────────────────


_INSERT_MANUAL_PAYMENT = """
  INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, exchange_rate, journal_entry_id, transaction_id, notes)
  VALUES (:u, :c, :i, :d, :a, 'SEK', NULL, :je, NULL, NULL)
  RETURNING id
"""


async def customer_invoice(session: AsyncSession, s: Seeded, total: int = 12500) -> UUID:
  customer = await insert_row(session, "customers", user_id=s.user_id, company_id=s.company_id, name="Test Kund AB", customer_type="swedish_business")
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
        vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :cu, :n, '2026-08-01', '2026-08-31', 'SEK', :t, 0, :t, 'standard_25', 25, 'sent', 0, :t)
    """),
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "cu": customer, "n": f"F-{str(invoice_id)[:8]}", "t": total},
  )
  return invoice_id


async def payment_voucher(session: AsyncSession, s: Seeded, invoice_id: UUID, amount: int, voucher_number: int) -> UUID:
  return await insert_posted_journal_entry(
    session,
    s,
    voucher_number=voucher_number,
    entry_date=date(2026, 8, 28),
    description="Kontantbetalning kundfaktura",
    source_type="invoice_cash_payment",
    source_id=invoice_id,
    lines=(Line("1930", debit_amount=amount), Line("3001", credit_amount=amount)),
  )


async def manual_payment(session: AsyncSession, s: Seeded, invoice_id: UUID, day: date, amount: int, je: UUID) -> list[Any]:
  params = {"u": s.user_id, "c": s.company_id, "i": invoice_id, "d": day, "a": amount, "je": je}
  return list((await session.execute(text(_INSERT_MANUAL_PAYMENT), params)).all())


class TestInvoicePaymentsWithoutABankTransaction:
  async def test_lets_several_transaction_less_payments_coexist_on_one_invoice(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await customer_invoice(session, s)
    je_a = await payment_voucher(session, s, invoice_id, 5000, 31)
    je_b = await payment_voucher(session, s, invoice_id, 7500, 32)

    assert len(await manual_payment(session, s, invoice_id, date(2026, 8, 20), 5000, je_a)) == 1
    assert len(await manual_payment(session, s, invoice_id, date(2026, 8, 28), 7500, je_b)) == 1

    row = (
      await session.execute(
        text("SELECT CAST(count(*) AS text) AS n, CAST(sum(amount) AS text) AS total FROM invoice_payments WHERE invoice_id = :i AND transaction_id IS NULL"),
        {"i": invoice_id},
      )
    ).one()
    assert (row.n, Decimal(row.total)) == ("2", Decimal(12500))

  async def test_still_refuses_the_same_voucher_linked_twice_to_the_same_invoice(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await customer_invoice(session, s)
    je = await payment_voucher(session, s, invoice_id, 12500, 41)
    await manual_payment(session, s, invoice_id, date(2026, 8, 28), 12500, je)
    async with refused(session, "idx_invoice_payments_je_inv_unique"):
      await manual_payment(session, s, invoice_id, date(2026, 8, 28), 12500, je)

  async def test_lets_the_signed_in_writer_insert_and_delete_its_own_row(self, session: AsyncSession) -> None:
    # The RLS delete policy is the CompanyScoped scope: the CAS-failure branch deletes by (id, company_id) for the
    # active company, and the scope must let the row go.
    s = await seed_company(session)
    await set_active_company(session, s.user_id, s.company_id)
    invoice_id = await customer_invoice(session, s)
    je = await payment_voucher(session, s, invoice_id, 12500, 51)

    async with company_scope(session, s.user_id, s.company_id):
      inserted = await manual_payment(session, s, invoice_id, date(2026, 8, 28), 12500, je)
      deleted = await session.execute(delete(InvoicePayment).where(InvoicePayment.id == inserted[0].id, InvoicePayment.company_id == s.company_id))

    assert (len(inserted), deleted.rowcount) == (1, 1)


# ── employee-recurring-lines.pg.test.ts ─────────────────────────────────────────────────────────────────────────


async def seed_employee(session: AsyncSession) -> tuple[Seeded, UUID]:
  s = await seed_company(session)
  employee = await insert_row(
    session,
    "employees",
    company_id=s.company_id,
    user_id=s.user_id,
    first_name="Test",
    last_name="Testsson",
    personnummer="enc-payload",
    personnummer_last4="0000",
    employment_start=date(2026, 1, 1),
  )
  return s, employee


async def recurring_line(
  session: AsyncSession,
  s: Seeded,
  employee: UUID,
  *,
  item_type: str = "gross_deduction_other",
  amount: Decimal | int | str = "-670.17",
  account: str | None = None,
  valid_to: date | None = None,
) -> UUID:
  async with session.begin_nested():
    return await insert_row(
      session,
      "employee_recurring_lines",
      employee_id=employee,
      company_id=s.company_id,
      user_id=s.user_id,
      item_type=item_type,
      description="Förmånscykel bruttolöneavdrag",
      amount=Decimal(str(amount)),
      account_number=account,
      valid_from=date(2026, 1, 1),
      valid_to=valid_to,
    )


class TestEmployeeRecurringLinesTenancy:
  async def test_lets_company_members_read_strangers_see_nothing(self, session: AsyncSession) -> None:
    s, employee = await seed_employee(session)
    line_id = await recurring_line(session, s, employee)
    stranger = await insert_user(session)

    query = select(EmployeeRecurringLine.id).where(EmployeeRecurringLine.id == line_id)
    async with company_scope(session, s.user_id, s.company_id):
      assert len((await session.execute(query)).all()) == 1
    async with company_scope(session, stranger, s.company_id):
      assert (await session.execute(query)).all() == []

  async def test_viewers_read_but_are_denied_insert_update_and_delete(self, session: AsyncSession) -> None:
    s, employee = await seed_employee(session)
    line_id = await recurring_line(session, s, employee)
    viewer = await insert_user(session)
    await insert_company_member(session, s.company_id, viewer, "viewer")

    async with company_scope(session, viewer, s.company_id):
      assert len((await session.execute(select(EmployeeRecurringLine.id).where(EmployeeRecurringLine.id == line_id))).all()) == 1
    # The write policies' current_user_can_write(): the writing routes' require_write_permission.
    denied = await require_write_permission(session, viewer, company_id=s.company_id)
    assert denied.ok is False
    assert denied.response is not None and denied.response.status_code == 403

    assert await scalar(session, "SELECT amount FROM employee_recurring_lines WHERE id = :id", id=line_id) == Decimal("-670.17")

  async def test_non_members_cannot_write_at_all(self, session: AsyncSession) -> None:
    s, employee = await seed_employee(session)
    line_id = await recurring_line(session, s, employee)
    stranger = await insert_user(session)

    assert (await require_write_permission(session, stranger, company_id=s.company_id)).ok is False
    async with company_scope(session, stranger, s.company_id):
      deleted = await session.execute(delete(EmployeeRecurringLine).where(EmployeeRecurringLine.id == line_id))
    assert deleted.rowcount == 0

  async def test_the_composite_fk_refuses_pointing_a_line_at_another_company_employee(self, session: AsyncSession) -> None:
    a, _ = await seed_employee(session)
    _, b_employee = await seed_employee(session)
    async with refused(session, "foreign key"):
      await session.execute(
        text("""
          INSERT INTO employee_recurring_lines (employee_id, company_id, user_id, item_type, description, amount, valid_from)
          VALUES (:e, :c, :u, 'gross_deduction_other', 'IDOR', -100, '2026-01-01')
        """),
        {"e": b_employee, "c": a.company_id, "u": a.user_id},
      )


class TestEmployeeRecurringLinesConstraints:
  async def test_rejects_non_deduction_item_types_and_positive_amounts(self, session: AsyncSession) -> None:
    s, employee = await seed_employee(session)
    async with refused(session, "item_type"):
      await recurring_line(session, s, employee, item_type="other", amount=-500)
    async with refused(session, "amount_sign"):
      await recurring_line(session, s, employee, amount=500)

  async def test_rejects_valid_to_before_valid_from_and_malformed_account_overrides(self, session: AsyncSession) -> None:
    s, employee = await seed_employee(session)
    async with refused(session, "(?i)check constraint"):
      await recurring_line(session, s, employee, valid_to=date(2025, 12, 31))
    async with refused(session, "account_format"):
      await recurring_line(session, s, employee, account="73")


class TestSalaryLineItemsBackLink:
  async def test_no_action_blocks_deleting_a_line_that_has_been_derived_into_a_run(self, session: AsyncSession) -> None:
    s, employee = await seed_employee(session)
    line_id = await recurring_line(session, s, employee)
    run_id = await insert_row(
      session, "salary_runs", company_id=s.company_id, user_id=s.user_id, period_year=2026, period_month=8, payment_date=date(2026, 8, 25), status="draft"
    )
    sre_id = await insert_row(
      session,
      "salary_run_employees",
      salary_run_id=run_id,
      employee_id=employee,
      company_id=s.company_id,
      salary_type="monthly",
      monthly_salary=35000,
      employment_degree=100,
    )
    await session.execute(
      text("""
        INSERT INTO salary_line_items (id, salary_run_employee_id, company_id, item_type, description, quantity, amount,
          is_taxable, is_avgift_basis, is_vacation_basis, is_gross_deduction, is_net_deduction, source_recurring_line_id)
        VALUES (:id, :sre, :c, 'gross_deduction_other', 'Förmånscykel bruttolöneavdrag', 1, -670.17, true, true, false, true, false, :line)
      """),
      {"id": uuid4(), "sre": sre_id, "c": s.company_id, "line": line_id},
    )

    async with refused(session, "foreign key"):
      await session.execute(text("DELETE FROM employee_recurring_lines WHERE id = :id"), {"id": line_id})

    # Deactivation (the DELETE route's fallback) still works.
    deactivated = await session.execute(text("UPDATE employee_recurring_lines SET is_active = false WHERE id = :id"), {"id": line_id})
    assert deactivated.rowcount == 1
