"""Ports of the invoice schema suites of src/lib/invoices/__tests__ (invoicing.api.02) on real Postgres:

- generate-quote-number.pg.test.ts (14): the OF-series RPC is the Python port (api.invoices.numbering); the CHECKs,
  the invoices_quote_defaults trigger, the one-live-conversion index and the decision guard are the baseline's. The
  anon EXECUTE case has no Fortknox counterpart (no PostgREST roles, PLAN 4.1 step 4): it asks that a signed-in
  non-member is refused instead. The pg_get_functiondef case asks the gate by behavior: a viewer is refused.
- credit-note-not-payable.pg.test.ts (3), invoice-number-nullable.pg.test.ts (4),
  invoice-vat-treatment-override.pg.test.ts (9), reminder-days.pg.test.ts (6).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.numbering import generate_quote_number
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def ensure_company_settings(session: AsyncSession, user_id: UUID, company_id: UUID, next_quote_number: int = 1) -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, invoice_prefix, next_invoice_number, next_quote_number)
      VALUES (:u, :c, 'F', 1, :n)
      ON CONFLICT (company_id) DO UPDATE SET next_quote_number = EXCLUDED.next_quote_number
    """),
    {"u": user_id, "c": company_id, "n": next_quote_number},
  )


async def insert_customer(session: AsyncSession, user_id: UUID, company_id: UUID, **columns: Any) -> UUID:
  values = {"id": uuid4(), "user_id": user_id, "company_id": company_id, "name": "Test Customer", **columns}
  await session.execute(text(f"INSERT INTO customers ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def insert_invoice_row(session: AsyncSession, user_id: UUID, company_id: UUID, customer_id: UUID, **columns: Any) -> UUID:
  """The suites' insertInvoiceRow: a 1 000 + 250 draft at 25 % dated 2026-06-01, due 2026-07-01."""
  values: dict[str, Any] = {
    "id": uuid4(),
    "user_id": user_id,
    "company_id": company_id,
    "customer_id": customer_id,
    "invoice_number": None,
    "document_type": "invoice",
    "invoice_date": date(2026, 6, 1),
    "due_date": date(2026, 7, 1),
    "currency": "SEK",
    "subtotal": 1000,
    "vat_amount": 250,
    "total": 1250,
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "moms_ruta": "10",
    "status": "draft",
    **columns,
  }
  async with session.begin_nested():
    await session.execute(text(f"INSERT INTO invoices ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def read_counters(session: AsyncSession, company_id: UUID) -> tuple[int, int]:
  row = (await session.execute(text("SELECT next_quote_number, next_invoice_number FROM company_settings WHERE company_id = :c"), {"c": company_id})).one()
  return row.next_quote_number, row.next_invoice_number


async def quote_dates(session: AsyncSession, invoice_id: UUID) -> dict[str, Any]:
  row = (
    await session.execute(
      text("SELECT quote_status, valid_until::text AS valid_until, due_date::text AS due_date FROM invoices WHERE id = :id"), {"id": invoice_id}
    )
  ).one()
  return dict(row._mapping)


# ── generate-quote-number.pg.test.ts: generate_quote_number RPC ─────────────────────────────────────────────────


class TestGenerateQuoteNumber:
  async def test_allocates_of_nnn_from_its_own_counter_and_leaves_the_f_series_untouched(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await ensure_company_settings(session, c.user_id, c.company_id, 1)

    first = await generate_quote_number(session, c.company_id)
    second = await generate_quote_number(session, c.company_id)

    assert first == "OF-001"
    assert second == "OF-002"
    assert await read_counters(session, c.company_id) == (3, 1)

  async def test_grows_past_three_digits_without_truncation(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await ensure_company_settings(session, c.user_id, c.company_id, 1234)

    assert await generate_quote_number(session, c.company_id) == "OF-1234"

  async def test_raises_when_the_company_has_no_settings_row(self, session: AsyncSession) -> None:
    with pytest.raises(RpcError, match="Company settings not found"):
      await generate_quote_number(session, uuid4())

  async def test_refuses_a_signed_in_caller_who_is_not_a_member(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    outsider = await seed_company(session)
    await ensure_company_settings(session, c.user_id, c.company_id, 1)

    with pytest.raises(RpcError) as raised:
      async with as_user(session, outsider.user_id):
        await generate_quote_number(session, c.company_id)
    assert raised.value.code == "42501"
    assert await read_counters(session, c.company_id) == (1, 1)


# ── generate-quote-number.pg.test.ts: invoices quote columns ────────────────────────────────────────────────────


class TestQuoteColumns:
  async def test_accepts_document_type_quote_with_an_open_quote_status(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    customer_id = await insert_customer(session, c.user_id, c.company_id)

    invoice_id = await insert_invoice_row(
      session, c.user_id, c.company_id, customer_id, document_type="quote", invoice_number="OF-001", quote_status="open", valid_until=date(2026, 7, 1)
    )

    row = (await session.execute(text("SELECT document_type, quote_status, valid_until::text AS v FROM invoices WHERE id = :id"), {"id": invoice_id})).one()
    assert (row.document_type, row.quote_status, row.v) == ("quote", "open", "2026-07-01")

  async def test_rejects_a_non_quote_that_carries_a_quote_status(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    customer_id = await insert_customer(session, c.user_id, c.company_id)

    async with refused(session, "invoices_quote_columns_check"):
      await insert_invoice_row(session, c.user_id, c.company_id, customer_id, document_type="invoice", quote_status="open")

  async def test_rejects_an_unknown_quote_status_and_an_unknown_document_type(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    customer_id = await insert_customer(session, c.user_id, c.company_id)

    async with refused(session, "invoices_quote_status_check"):
      await insert_invoice_row(session, c.user_id, c.company_id, customer_id, document_type="quote", invoice_number="OF-003", quote_status="expired")
    async with refused(session, "invoices_document_type_check"):
      await insert_invoice_row(session, c.user_id, c.company_id, customer_id, document_type="estimate")


# ── generate-quote-number.pg.test.ts: invoices_quote_defaults trigger and one-live-conversion index ─────────────


class TestQuoteDefaultsAndConversionIndex:
  async def test_opens_a_new_quote_and_mirrors_due_date_into_valid_until_when_a_writer_omits_them(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    customer_id = await insert_customer(session, c.user_id, c.company_id)

    invoice_id = await insert_invoice_row(session, c.user_id, c.company_id, customer_id, document_type="quote", invoice_number="OF-010")

    assert await quote_dates(session, invoice_id) == {"quote_status": "open", "valid_until": "2026-07-01", "due_date": "2026-07-01"}

  async def test_keeps_the_two_dates_equal_on_update_valid_until_winning_and_never_rewrites_a_decision(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    customer_id = await insert_customer(session, c.user_id, c.company_id)
    invoice_id = await insert_invoice_row(
      session, c.user_id, c.company_id, customer_id, document_type="quote", invoice_number="OF-011", quote_status="accepted", valid_until=date(2026, 7, 1)
    )

    await session.execute(text("UPDATE invoices SET due_date = '2026-08-15' WHERE id = :id"), {"id": invoice_id})
    assert await quote_dates(session, invoice_id) == {"quote_status": "accepted", "valid_until": "2026-08-15", "due_date": "2026-08-15"}

    await session.execute(text("UPDATE invoices SET valid_until = '2026-09-30' WHERE id = :id"), {"id": invoice_id})
    assert await quote_dates(session, invoice_id) == {"quote_status": "accepted", "valid_until": "2026-09-30", "due_date": "2026-09-30"}

  async def test_leaves_non_quote_rows_untouched(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    customer_id = await insert_customer(session, c.user_id, c.company_id)
    invoice_id = await insert_invoice_row(session, c.user_id, c.company_id, customer_id)

    row = (await session.execute(text("SELECT quote_status, valid_until FROM invoices WHERE id = :id"), {"id": invoice_id})).one()
    assert (row.quote_status, row.valid_until) == (None, None)

  async def test_allows_one_whole_live_invoice_per_converted_quote_and_another_once_the_first_is_cancelled(self, session: AsyncSession) -> None:
    # invoices_converted_source_guard replaced the unique index (crm#1196: a quote may be invoiced in parts up to its
    # net); a second whole invoice of the same quote is still refused.
    c = await seed_company(session)
    customer_id = await insert_customer(session, c.user_id, c.company_id)
    quote_id = await insert_invoice_row(
      session, c.user_id, c.company_id, customer_id, document_type="quote", invoice_number="OF-012", quote_status="accepted", valid_until=date(2026, 7, 1)
    )

    first = await insert_invoice_row(session, c.user_id, c.company_id, customer_id, invoice_number="F-901", converted_from_id=quote_id)
    async with refused(session, "INVOICE_QUOTE_ALREADY_INVOICED"):
      await insert_invoice_row(session, c.user_id, c.company_id, customer_id, invoice_number="F-902", converted_from_id=quote_id)

    await session.execute(text("UPDATE invoices SET status = 'cancelled' WHERE id = :id"), {"id": first})
    assert await insert_invoice_row(session, c.user_id, c.company_id, customer_id, invoice_number="F-903", converted_from_id=quote_id)


# ── generate-quote-number.pg.test.ts: quote decision guard and viewer gate ──────────────────────────────────────


class TestQuoteDecisionGuardAndViewerGate:
  async def test_refuses_to_move_an_accepted_quote_away_from_accepted_while_a_live_converted_invoice_exists(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    customer_id = await insert_customer(session, c.user_id, c.company_id)
    quote_id = await insert_invoice_row(
      session, c.user_id, c.company_id, customer_id, document_type="quote", invoice_number="OF-020", quote_status="accepted", valid_until=date(2026, 7, 1)
    )
    invoice_id = await insert_invoice_row(session, c.user_id, c.company_id, customer_id, invoice_number="F-920", converted_from_id=quote_id)

    async with refused(session, "INVOICE_QUOTE_ALREADY_INVOICED"):
      await session.execute(text("UPDATE invoices SET quote_status = 'declined' WHERE id = :id"), {"id": quote_id})

    # Cancelling the invoice frees the decision again.
    await session.execute(text("UPDATE invoices SET status = 'cancelled' WHERE id = :id"), {"id": invoice_id})
    await session.execute(text("UPDATE invoices SET quote_status = 'declined' WHERE id = :id"), {"id": quote_id})

  async def test_leaves_an_accepted_quote_without_a_converted_invoice_free_to_change(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    customer_id = await insert_customer(session, c.user_id, c.company_id)
    quote_id = await insert_invoice_row(
      session, c.user_id, c.company_id, customer_id, document_type="quote", invoice_number="OF-021", quote_status="accepted", valid_until=date(2026, 7, 1)
    )

    await session.execute(text("UPDATE invoices SET quote_status = 'open' WHERE id = :id"), {"id": quote_id})
    assert await scalar(session, "SELECT quote_status FROM invoices WHERE id = :id", id=quote_id) == "open"

  async def test_generate_quote_number_requires_a_non_viewer_membership_under_a_user(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    await ensure_company_settings(session, c.user_id, c.company_id, 1)
    viewer = await insert_user(session)
    await insert_company_member(session, c.company_id, viewer, role="viewer")

    with pytest.raises(RpcError) as raised:
      async with as_user(session, viewer):
        await generate_quote_number(session, c.company_id)
    assert raised.value.code == "42501"

    async with as_user(session, c.user_id):
      assert await generate_quote_number(session, c.company_id) == "OF-001"


# ── credit-note-not-payable.pg.test.ts ──────────────────────────────────────────────────────────────────────────


async def seed_customer_invoice_pair(session: AsyncSession) -> tuple[UUID, UUID]:
  c = await seed_company(session)
  customer_id = await insert_customer(session, c.user_id, c.company_id, name="Test Kund AB", customer_type="swedish_business")
  original_id, credit_note_id = uuid4(), uuid4()
  common = {
    "invoice_date": date(2026, 7, 1),
    "due_date": date(2026, 7, 31),
    "vat_amount": 0,
    "status": "sent",
    "paid_amount": 0,
    "moms_ruta": None,
  }
  await insert_invoice_row(
    session,
    c.user_id,
    c.company_id,
    customer_id,
    id=original_id,
    invoice_number=f"F-{str(original_id)[:8]}",
    subtotal=1000,
    total=1000,
    remaining_amount=1000,
    **common,
  )
  await insert_invoice_row(
    session,
    c.user_id,
    c.company_id,
    customer_id,
    id=credit_note_id,
    invoice_number=f"KR-{str(credit_note_id)[:8]}",
    subtotal=-1000,
    total=-1000,
    remaining_amount=-1000,
    credited_invoice_id=original_id,
    **common,
  )
  return original_id, credit_note_id


class TestCreditNoteNotPaid:
  @pytest.mark.parametrize("status", ["paid", "partially_paid"])
  async def test_rejects_credit_note_status(self, session: AsyncSession, status: str) -> None:
    _, credit_note_id = await seed_customer_invoice_pair(session)

    async with refused(session) as refusal:
      await session.execute(text("UPDATE invoices SET status = :s WHERE id = :id"), {"s": status, "id": credit_note_id})
    assert refusal.sqlstate == "23514"

  async def test_lets_a_sent_credit_note_carry_its_refund_in_paid_amount_and_paid_at(self, session: AsyncSession) -> None:
    # A refund of the credit (lib/invoices/refund-credit-note.ts) is recorded in paid_amount and paid_at while the
    # status stays out of the payment states.
    _, credit_note_id = await seed_customer_invoice_pair(session)

    await session.execute(text("UPDATE invoices SET paid_amount = -1000, paid_at = '2026-07-15T12:00:00Z' WHERE id = :id"), {"id": credit_note_id})
    row = (await session.execute(text("SELECT status, paid_amount FROM invoices WHERE id = :id"), {"id": credit_note_id})).one()
    assert tuple(row) == ("sent", -1000)

  async def test_allows_an_ordinary_customer_invoice_to_be_marked_paid(self, session: AsyncSession) -> None:
    original_id, _ = await seed_customer_invoice_pair(session)

    result = await session.execute(text("UPDATE invoices SET status = 'paid' WHERE id = :id"), {"id": original_id})
    assert result.rowcount == 1  # type: ignore[attr-defined]


# ── invoice-number-nullable.pg.test.ts ──────────────────────────────────────────────────────────────────────────


async def insert_numbered(session: AsyncSession, user_id: UUID, company_id: UUID, invoice_number: str | None) -> UUID:
  customer_id = await insert_customer(session, user_id, company_id)
  return await insert_invoice_row(
    session, user_id, company_id, customer_id, invoice_number=invoice_number, invoice_date=date(2026, 4, 27), due_date=date(2026, 5, 27)
  )


class TestInvoiceNumberNullable:
  async def test_accepts_null_invoice_number_for_drafts(self, session: AsyncSession) -> None:
    c = await seed_company(session)

    invoice_id = await insert_numbered(session, c.user_id, c.company_id, None)

    assert await scalar(session, "SELECT invoice_number FROM invoices WHERE id = :id", id=invoice_id) is None

  async def test_allows_multiple_drafts_with_null_invoice_number_in_the_same_company(self, session: AsyncSession) -> None:
    c = await seed_company(session)

    a = await insert_numbered(session, c.user_id, c.company_id, None)
    b = await insert_numbered(session, c.user_id, c.company_id, None)

    assert a != b
    assert await scalar(session, "SELECT count(*)::int FROM invoices WHERE company_id = :c AND invoice_number IS NULL", c=c.company_id) == 2

  async def test_still_rejects_duplicate_non_null_numbers_within_a_company(self, session: AsyncSession) -> None:
    c = await seed_company(session)

    await insert_numbered(session, c.user_id, c.company_id, "F-2026001")

    async with refused(session, "(?i)idx_invoices_company_invoice_number|duplicate key"):
      await insert_numbered(session, c.user_id, c.company_id, "F-2026001")

  async def test_lets_two_different_companies_use_the_same_invoice_number(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)

    await insert_numbered(session, a.user_id, a.company_id, "F-2026001")
    await insert_numbered(session, b.user_id, b.company_id, "F-2026001")

    count = await scalar(
      session, "SELECT count(*)::int FROM invoices WHERE invoice_number = 'F-2026001' AND company_id IN (:a, :b)", a=a.company_id, b=b.company_id
    )
    assert count == 2


# ── invoice-vat-treatment-override.pg.test.ts ───────────────────────────────────────────────────────────────────


async def insert_override(session: AsyncSession, vat_treatment_override: str | None = None, delivery_country: str | None = None) -> UUID:
  c = await seed_company(session)
  customer_id = await insert_customer(session, c.user_id, c.company_id)
  return await insert_invoice_row(
    session,
    c.user_id,
    c.company_id,
    customer_id,
    invoice_date=date(2026, 9, 27),
    due_date=date(2026, 10, 27),
    vat_amount=0,
    total=1000,
    vat_treatment="export",
    vat_rate=0,
    moms_ruta="36",
    vat_treatment_override=vat_treatment_override,
    delivery_country=delivery_country,
  )


class TestVatTreatmentOverride:
  async def test_defaults_both_to_null_so_an_invoice_written_without_them_books_as_before(self, session: AsyncSession) -> None:
    invoice_id = await insert_override(session)

    row = (await session.execute(text("SELECT vat_treatment_override, delivery_country FROM invoices WHERE id = :id"), {"id": invoice_id})).one()
    assert (row.vat_treatment_override, row.delivery_country) == (None, None)

  async def test_accepts_the_three_treatments_and_an_iso_alpha_2_country(self, session: AsyncSession) -> None:
    for treatment in ("standard", "export", "reverse_charge"):
      assert await insert_override(session, treatment, "NO")

  async def test_accepts_reverse_charge_domestic_the_construction_services_treatment(self, session: AsyncSession) -> None:
    assert await insert_override(session, "reverse_charge_domestic")

  async def test_accepts_outside_scope_a_rantefaktura_without_swedish_vat(self, session: AsyncSession) -> None:
    assert await insert_override(session, "outside_scope")

  async def test_refuses_a_treatment_the_booking_does_not_know(self, session: AsyncSession) -> None:
    for treatment in ("standard_25", "domestic"):
      async with refused(session, "invoices_vat_treatment_override_check"):
        await insert_override(session, treatment)

  async def test_refuses_a_delivery_country_that_is_not_an_uppercase_alpha_2_code(self, session: AsyncSession) -> None:
    for country in ("no", "Norway", "NOR", ""):
      async with refused(session, "invoices_delivery_country_check"):
        await insert_override(session, "export", country)


class TestLateInterestInvoice:
  """The link from a charged invoice to its räntefaktura: set once by the create service (a compare-and-set where it is
  NULL), freed when the draft räntefaktura is deleted."""

  @staticmethod
  async def _insert(session: AsyncSession, seeded: Any, customer_id: UUID, **columns: Any) -> UUID:
    return await insert_invoice_row(
      session,
      seeded.user_id,
      seeded.company_id,
      customer_id,
      invoice_date=date(2026, 11, 27),
      due_date=date(2026, 12, 27),
      subtotal=Decimal("68.49"),
      vat_amount=0,
      total=Decimal("68.49"),
      vat_treatment="outside_scope",
      vat_rate=0,
      moms_ruta=None,
      **columns,
    )

  async def test_defaults_to_no_rantefaktura_and_not_being_one(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    invoice_id = await self._insert(session, c, await insert_customer(session, c.user_id, c.company_id))
    row = (await session.execute(text("SELECT late_interest_invoice_id, is_late_interest_invoice FROM invoices WHERE id = :id"), {"id": invoice_id})).one()
    assert tuple(row) == (None, False)

  async def test_claims_only_where_no_rantefaktura_holds_the_invoice_and_deleting_the_draft_frees_it(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    customer_id = await insert_customer(session, c.user_id, c.company_id)
    source = await self._insert(session, c, customer_id)
    first = await self._insert(session, c, customer_id, is_late_interest_invoice=True)
    second = await self._insert(session, c, customer_id, is_late_interest_invoice=True)

    async def claim(draft: UUID) -> int:
      claimed = await session.execute(
        text("UPDATE invoices SET late_interest_invoice_id = :d WHERE id = :s AND late_interest_invoice_id IS NULL RETURNING id"),
        {"d": draft, "s": source},
      )
      return len(claimed.all())

    assert await claim(first) == 1
    # A second click finds it taken: it matches nothing and discards its draft.
    assert await claim(second) == 0

    await session.execute(text("DELETE FROM invoices WHERE id = :id"), {"id": first})
    assert await scalar(session, "SELECT late_interest_invoice_id FROM invoices WHERE id = :id", id=source) is None
    assert await claim(second) == 1

  async def test_refuses_a_link_to_an_invoice_that_does_not_exist(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    source = await self._insert(session, c, await insert_customer(session, c.user_id, c.company_id))
    async with refused(session, "late_interest_invoice_id"):
      await session.execute(text("UPDATE invoices SET late_interest_invoice_id = :d WHERE id = :s"), {"d": uuid4(), "s": source})


# ── reminder-days.pg.test.ts ────────────────────────────────────────────────────────────────────────────────────


async def seed_company_settings(session: AsyncSession) -> UUID:
  c = await seed_company(session)
  await session.execute(text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c)"), {"u": c.user_id, "c": c.company_id})
  return c.company_id


class TestReminderDayConstraints:
  async def test_starts_every_new_company_with_automatic_reminders_off_opt_in(self, session: AsyncSession) -> None:
    company_id = await seed_company_settings(session)

    assert await session.scalar(text("SELECT send_invoice_reminders FROM company_settings WHERE company_id = :c"), {"c": company_id}) is False

  async def test_uses_the_legacy_15_30_and_45_day_defaults(self, session: AsyncSession) -> None:
    company_id = await seed_company_settings(session)

    row = (
      await session.execute(
        text("SELECT reminder_days_level_1, reminder_days_level_2, reminder_days_level_3 FROM company_settings WHERE company_id = :c"), {"c": company_id}
      )
    ).one()
    assert tuple(row) == (15, 30, 45)

  async def test_accepts_a_strictly_increasing_custom_schedule(self, session: AsyncSession) -> None:
    company_id = await seed_company_settings(session)

    result = await session.execute(
      text("UPDATE company_settings SET reminder_days_level_1 = 7, reminder_days_level_2 = 21, reminder_days_level_3 = 35 WHERE company_id = :c"),
      {"c": company_id},
    )
    assert result.rowcount == 1  # type: ignore[attr-defined]

  @pytest.mark.parametrize(("level1", "level2", "level3"), [(30, 20, 45), (15, 15, 45), (0, 30, 45), (15, 30, 366)])
  async def test_rejects_invalid_schedule(self, session: AsyncSession, level1: int, level2: int, level3: int) -> None:
    company_id = await seed_company_settings(session)

    async with refused(session) as refusal:
      await session.execute(
        text("UPDATE company_settings SET reminder_days_level_1 = :a, reminder_days_level_2 = :b, reminder_days_level_3 = :d WHERE company_id = :c"),
        {"a": level1, "b": level2, "d": level3, "c": company_id},
      )
    assert refusal.sqlstate == "23514"
