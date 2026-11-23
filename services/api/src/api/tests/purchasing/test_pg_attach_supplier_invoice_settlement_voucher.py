"""Port of tests/pg/attach-supplier-invoice-settlement-voucher.pg.test.ts (migration
20260921084700_attach_supplier_invoice_settlement_voucher), against
api.supplier_invoices.voucher_settlement_rpc.attach_supplier_invoice_settlement_voucher.

A migrated supplier invoice arrives settled (status 'paid', paid_amount = total) but with no supplier_invoice_payments
row, so the kontantmetoden year-end cut-off counts it as a leverantörsskuld. The function attaches the verifikat that
paid it as the missing row, and does exactly that: the invoice row and the journal stay untouched.

Accounted's withUserContext is as_user. 'anon cannot execute the function at all' (EXECUTE grants) becomes "no SQL
function of that name is left": there are no roles or grants under PLAN 4.1 step 4, and the only path is the service.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.supplier_invoices.service import attach_supplier_invoice_settlement_voucher
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_user,
  seed_company,
  set_active_company,
)
from api.tests.purchasing.settlement_seed import (
  accrual_payment_lines,
  cash_payment_lines,
  close_and_lock,
  payment_rows,
  seed_company_with_method,
  seed_posted_cutoff,
  seed_supplier_invoice,
  seed_voucher,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_DEFAULT = object()


async def attach(
  session: AsyncSession,
  company: Seeded,
  invoice_id: UUID,
  voucher_id: UUID,
  *,
  notes: str | None = None,
  dry_run: Any = False,
  company_id: UUID | None = None,
  user_id: Any = _DEFAULT,
) -> dict[str, Any]:
  return await attach_supplier_invoice_settlement_voucher(
    session,
    invoice_id,
    voucher_id,
    company.user_id if user_id is _DEFAULT else user_id,
    company_id or company.company_id,
    notes,
    dry_run,
  )


async def invoice_snapshot(session: AsyncSession, invoice_id: UUID) -> dict[str, Any]:
  row = (
    await session.execute(
      text("""
        SELECT status, paid_amount::text, remaining_amount::text, paid_at::text, updated_at::text, registration_journal_entry_id,
               payment_journal_entry_id
          FROM supplier_invoices WHERE id = :id
      """),
      {"id": invoice_id},
    )
  ).mappings()
  return dict(row.one())


def matches(result: dict[str, Any], expected: dict[str, Any]) -> None:
  """toMatchObject: every expected key, nested dicts by subset, numbers by value."""
  for key, value in expected.items():
    assert key in result, key
    if isinstance(value, dict):
      matches(result[key], value)
    elif isinstance(value, (int, Decimal)) and not isinstance(value, bool):
      assert Decimal(str(result[key])) == Decimal(value), (key, result[key], value)
    else:
      assert result[key] == value, (key, result[key], value)


class TestAttachSupplierInvoiceSettlementVoucher:
  async def test_kontantmetoden_writes_one_row_dated_at_the_verifikat_and_leaves_the_invoice_untouched(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, total=1250, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1250), entry_date=date(2026, 5, 7))
    before = await invoice_snapshot(session, invoice_id)

    result = await attach(session, company, invoice_id, voucher_id, notes="Bokio V342")

    matches(
      result,
      {
        "ok": True,
        "dry_run": False,
        "amount": 1250,
        "settled": 1250,
        "explained_before": 0,
        "voucher_settlement_side": 1250,
        "voucher_capacity_after": 0,
        "payment_date": "2026-05-07",
      },
    )
    assert result["payment_id"]

    rows = await payment_rows(session, invoice_id)
    assert len(rows) == 1
    assert rows[0]["amount"] == 1250
    matches(
      rows[0],
      {
        "payment_date": "2026-05-07",
        "currency": "SEK",
        "journal_entry_id": voucher_id,
        "transaction_id": None,
        "notes": "settlement-evidence: Bokio V342",
        "user_id": company.user_id,
      },
    )
    # Status, amounts, paid_at and even updated_at stand as they were. Only the payment row is new.
    assert await invoice_snapshot(session, invoice_id) == before

  async def test_writes_the_bare_marker_when_no_note_is_given(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))

    assert (await attach(session, company, invoice_id, voucher_id))["ok"] is True
    assert (await payment_rows(session, invoice_id))[0]["notes"] == "settlement-evidence"

  async def test_dry_run_passes_every_check_and_writes_nothing(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))

    result = await attach(session, company, invoice_id, voucher_id, dry_run=True)

    matches(result, {"ok": True, "dry_run": True, "payment_id": None, "amount": 1000})
    assert await payment_rows(session, invoice_id) == []

    # And the same pair then attaches for real: the dry run reserved nothing.
    assert (await attach(session, company, invoice_id, voucher_id))["ok"] is True
    assert len(await payment_rows(session, invoice_id)) == 1

  async def test_an_explicit_none_dry_run_fails_safe(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))

    result = await attach(session, company, invoice_id, voucher_id, dry_run=None)

    matches(result, {"ok": True, "dry_run": True, "payment_id": None, "amount": 1000})
    assert await payment_rows(session, invoice_id) == []

  async def test_faktureringsmetoden_reads_the_244x_debit(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "accrual")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, accrual_payment_lines(1000))

    matches(await attach(session, company, invoice_id, voucher_id), {"ok": True, "amount": 1000, "voucher_settlement_side": 1000})

  async def test_defaults_to_faktureringsmetoden_when_the_company_has_no_settings_row(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    cash_shaped = await seed_voucher(session, company, cash_payment_lines(1000))

    matches(
      await attach(session, company, invoice_id, cash_shaped),
      {"ok": False, "code": "ATTACH_SI_SETTLEMENT_NO_SETTLEMENT_SIDE", "details": {"accounting_method": "accrual", "expected": "244x debit"}},
    )

  async def test_refuses_a_verifikat_without_the_settlement_side_for_the_method(self, session: AsyncSession) -> None:
    cash = await seed_company_with_method(session, "cash")
    cash_invoice = await seed_supplier_invoice(session, cash, status="paid")
    # Paid privately by the owner: no liquid-funds account is credited.
    privately_paid = await seed_voucher(session, cash, [Line("5410", debit_amount=1000), Line("2893", credit_amount=1000)])
    matches(
      await attach(session, cash, cash_invoice, privately_paid),
      {"ok": False, "code": "ATTACH_SI_SETTLEMENT_NO_SETTLEMENT_SIDE", "details": {"accounting_method": "cash", "expected": "19xx credit"}},
    )
    # A deposit debits 19xx; only the credit side is an outgoing payment.
    deposit = await seed_voucher(session, cash, [Line("1930", debit_amount=1000), Line("3001", credit_amount=1000)])
    assert (await attach(session, cash, cash_invoice, deposit))["code"] == "ATTACH_SI_SETTLEMENT_NO_SETTLEMENT_SIDE"
    assert await payment_rows(session, cash_invoice) == []

  async def test_lets_one_batch_payment_verifikat_settle_several_invoices_never_past_its_settlement_side(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    first = await seed_supplier_invoice(session, company, total=1000, status="paid")
    second = await seed_supplier_invoice(session, company, total=2000, status="paid")
    third = await seed_supplier_invoice(session, company, total=500, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(3000))

    matches(await attach(session, company, first, voucher_id), {"ok": True, "amount": 1000, "voucher_capacity_after": 2000})
    matches(await attach(session, company, second, voucher_id), {"ok": True, "amount": 2000, "voucher_capacity_after": 0})
    matches(
      await attach(session, company, third, voucher_id),
      {
        "ok": False,
        "code": "ATTACH_SI_SETTLEMENT_EXCEEDS_VOUCHER",
        "details": {"unexplained": 500, "voucher_settlement_side": 3000, "already_attached": 3000, "capacity": 0},
      },
    )
    assert await payment_rows(session, third) == []

  async def test_refuses_a_verifikat_that_cannot_cover_the_whole_unexplained_amount(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, total=1000, status="paid")
    too_small = await seed_voucher(session, company, cash_payment_lines(400))

    matches(
      await attach(session, company, invoice_id, too_small),
      {"ok": False, "code": "ATTACH_SI_SETTLEMENT_EXCEEDS_VOUCHER", "details": {"unexplained": 1000, "capacity": 400}},
    )
    assert await payment_rows(session, invoice_id) == []

  async def test_is_idempotent_per_pair_and_stops_once_the_settlement_is_explained(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))
    other = await seed_voucher(session, company, cash_payment_lines(1000))

    assert (await attach(session, company, invoice_id, voucher_id))["ok"] is True
    assert (await attach(session, company, invoice_id, voucher_id))["code"] == "ATTACH_SI_SETTLEMENT_ALREADY_LINKED"
    matches(
      await attach(session, company, invoice_id, other),
      {"ok": False, "code": "ATTACH_SI_SETTLEMENT_NOTHING_TO_EXPLAIN", "details": {"settled": 1000, "explained": 1000}},
    )
    assert len(await payment_rows(session, invoice_id)) == 1

  async def test_explains_only_what_paid_amount_says_on_a_partially_paid_invoice(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, total=1000, status="partially_paid", paid_amount=400)
    voucher_id = await seed_voucher(session, company, cash_payment_lines(400))

    matches(await attach(session, company, invoice_id, voucher_id), {"ok": True, "amount": 400, "settled": 400})
    assert (await payment_rows(session, invoice_id))[0]["amount"] == 400

  async def test_counts_rows_written_by_other_paths_against_the_invoice_and_the_verifikat(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, total=1000, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))
    earlier = await seed_voucher(session, company, cash_payment_lines(300), entry_date=date(2026, 4, 20))
    # A payment another flow recorded earlier explains 300 of the 1000.
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id)
        VALUES (:u, :c, :si, DATE '2026-04-20', 300, 'SEK', :je)
      """),
      {"u": company.user_id, "c": company.company_id, "si": invoice_id, "je": earlier},
    )

    matches(await attach(session, company, invoice_id, voucher_id), {"ok": True, "amount": 700, "explained_before": 300, "voucher_capacity_after": 300})

  async def test_refuses_an_open_invoice_a_credit_note_and_a_foreign_currency_invoice(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))

    open_ = await seed_supplier_invoice(session, company, status="approved")
    matches(await attach(session, company, open_, voucher_id), {"ok": False, "code": "ATTACH_SI_SETTLEMENT_NOT_SETTLED", "details": {"status": "approved"}})

    # 'credited' is the only settled-looking state the schema lets a new credit note hold.
    credit_note = await seed_supplier_invoice(session, company, is_credit_note=True, status="credited")
    assert (await attach(session, company, credit_note, voucher_id))["code"] == "ATTACH_SI_SETTLEMENT_CREDIT_NOTE_UNSUPPORTED"

    euro = await seed_supplier_invoice(session, company, currency="EUR", status="paid")
    matches(
      await attach(session, company, euro, voucher_id),
      {"ok": False, "code": "ATTACH_SI_SETTLEMENT_CURRENCY_UNSUPPORTED", "details": {"invoice_currency": "EUR"}},
    )

    for invoice_id in (open_, credit_note, euro):
      assert await payment_rows(session, invoice_id) == []

  async def test_refuses_a_verifikat_that_is_not_posted_or_is_an_opening_balance_or_a_storno(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")

    draft = await insert_draft_journal_entry(session, company)
    matches(await attach(session, company, invoice_id, draft), {"ok": False, "code": "ATTACH_SI_SETTLEMENT_NOT_POSTED", "details": {"status": "draft"}})

    for source_type in ("opening_balance", "storno"):
      voucher_id = await seed_voucher(session, company, cash_payment_lines(1000), source_type=source_type)
      matches(
        await attach(session, company, invoice_id, voucher_id),
        {"ok": False, "code": "ATTACH_SI_SETTLEMENT_VOUCHER_NOT_ELIGIBLE", "details": {"reason": "source_type", "source_type": source_type}},
      )
    assert await payment_rows(session, invoice_id) == []

  async def test_refuses_when_a_foreign_currency_row_already_sits_on_the_verifikat(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, total=1000, status="paid")
    euro_invoice = await seed_supplier_invoice(session, company, total=100, currency="EUR", status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(5000))
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id)
        VALUES (:u, :c, :si, DATE '2026-05-05', 100, 'EUR', :je)
      """),
      {"u": company.user_id, "c": company.company_id, "si": euro_invoice, "je": voucher_id},
    )

    assert (await attach(session, company, invoice_id, voucher_id))["code"] == "ATTACH_SI_SETTLEMENT_VOUCHER_CURRENCY_UNSUPPORTED"

  async def test_never_crosses_companies_whichever_side_is_foreign(self, session: AsyncSession) -> None:
    a = await seed_company_with_method(session, "cash")
    b = await seed_company_with_method(session, "cash")
    invoice_a = await seed_supplier_invoice(session, a, status="paid")
    voucher_a = await seed_voucher(session, a, cash_payment_lines(1000))
    invoice_b = await seed_supplier_invoice(session, b, status="paid")
    voucher_b = await seed_voucher(session, b, cash_payment_lines(1000))

    assert (await attach(session, a, invoice_a, voucher_b))["code"] == "ATTACH_SI_SETTLEMENT_VOUCHER_NOT_FOUND"
    assert (await attach(session, a, invoice_b, voucher_a))["code"] == "ATTACH_SI_SETTLEMENT_INVOICE_NOT_FOUND"
    # Naming the other company outright finds neither of this company's rows.
    assert (await attach(session, a, invoice_a, voucher_a, company_id=b.company_id))["code"] == "ATTACH_SI_SETTLEMENT_INVOICE_NOT_FOUND"
    assert await payment_rows(session, invoice_a) == []
    assert await payment_rows(session, invoice_b) == []

  async def test_refuses_a_note_longer_than_2000_characters(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))

    matches(
      await attach(session, company, invoice_id, voucher_id, notes="x" * 2001),
      {"ok": False, "code": "ATTACH_SI_SETTLEMENT_NOTES_TOO_LONG", "details": {"max_length": 2000, "length": 2001}},
    )


class TestClosedYearsAndAPostedCutoff:
  async def test_a_closed_year_alone_does_not_refuse(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))
    # Closed after the verifikat was posted, as an imported year is.
    await close_and_lock(session, company.fiscal_period_id)

    assert (await attach(session, company, invoice_id, voucher_id))["ok"] is True
    assert len(await payment_rows(session, invoice_id)) == 1

  async def test_refuses_evidence_that_a_posted_cutoff_for_that_year_would_contradict(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000), entry_date=date(2026, 5, 5))
    await seed_posted_cutoff(session, company)

    matches(
      await attach(session, company, invoice_id, voucher_id),
      {"ok": False, "code": "ATTACH_SI_SETTLEMENT_CUTOFF_ALREADY_POSTED", "details": {"voucher_date": "2026-05-05", "invoice_date": "2026-04-01"}},
    )
    # The dry run says the same, so a preview never promises what apply refuses.
    assert (await attach(session, company, invoice_id, voucher_id, dry_run=True))["code"] == "ATTACH_SI_SETTLEMENT_CUTOFF_ALREADY_POSTED"
    assert await payment_rows(session, invoice_id) == []

  async def test_passes_evidence_dated_after_that_year(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    next_year = await insert_fiscal_period(
      session, company.user_id, company.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31)
    )
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    paid_in_january = await seed_voucher(session, company, cash_payment_lines(1000), entry_date=date(2027, 1, 8), fiscal_period_id=next_year)
    await seed_posted_cutoff(session, company)

    matches(await attach(session, company, invoice_id, paid_in_january), {"ok": True, "payment_date": "2027-01-08"})

  async def test_reads_a_stornoed_cutoff_as_absent_and_ignores_the_receivable_half(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))
    # reverse_entry() leaves the cancelled verifikat at 'reversed'; that is how the wrong cut-off is cleared.
    cancelled = await seed_posted_cutoff(session, company)
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": cancelled})
    await seed_posted_cutoff(session, company, kind="receivable")

    assert (await attach(session, company, invoice_id, voucher_id))["ok"] is True

  async def test_refuses_a_verifikat_that_has_been_reversed(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": voucher_id})

    matches(await attach(session, company, invoice_id, voucher_id), {"ok": False, "code": "ATTACH_SI_SETTLEMENT_NOT_POSTED", "details": {"status": "reversed"}})
    assert await payment_rows(session, invoice_id) == []


class TestSignedInCallers:
  async def test_a_writing_member_attaches_attributed_to_the_session_user(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    await set_active_company(session, company.user_id, company.company_id)
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))
    someone_else = await insert_user(session)

    async with as_user(session, company.user_id, company.company_id):
      result = await attach(session, company, invoice_id, voucher_id, user_id=someone_else)
      assert result["ok"] is True
      # user_id named someone else; the row still belongs to the caller.
      written = await payment_rows(session, invoice_id)
      assert len(written) == 1
      assert written[0]["user_id"] == company.user_id

  async def test_a_member_of_another_company_finds_nothing_and_writes_nothing(self, session: AsyncSession) -> None:
    a = await seed_company_with_method(session, "cash")
    b = await seed_company_with_method(session, "cash")
    await set_active_company(session, b.user_id, b.company_id)
    invoice_id = await seed_supplier_invoice(session, a, status="paid")
    voucher_id = await seed_voucher(session, a, cash_payment_lines(1000))

    async with as_user(session, b.user_id, b.company_id):
      result = await attach(session, a, invoice_id, voucher_id)
    matches(result, {"ok": False, "code": "ATTACH_SI_SETTLEMENT_INVOICE_NOT_FOUND"})
    assert await payment_rows(session, invoice_id) == []

  async def test_a_read_only_member_cannot_attach(self, session: AsyncSession) -> None:
    company = await seed_company_with_method(session, "cash")
    viewer = await insert_user(session)
    await insert_company_member(session, company.company_id, viewer, "viewer")
    await set_active_company(session, viewer, company.company_id)
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    voucher_id = await seed_voucher(session, company, cash_payment_lines(1000))

    async with as_user(session, viewer, company.company_id):
      result = await attach(session, company, invoice_id, voucher_id)
      assert result["ok"] is False
      assert await payment_rows(session, invoice_id) == []
    assert await payment_rows(session, invoice_id) == []

  async def test_no_sql_function_of_that_name_is_left(self, session: AsyncSession) -> None:
    """'anon cannot execute the function at all': the function is the Python service now, so no SQL entry point
    remains for any database role to call."""
    company = await seed_company_with_method(session, "cash")
    invoice_id = await seed_supplier_invoice(session, company, status="paid")
    count = (await session.execute(text("SELECT count(*) FROM pg_proc WHERE proname = 'attach_supplier_invoice_settlement_voucher'"))).scalar_one()
    assert count == 0
    assert await payment_rows(session, invoice_id) == []
