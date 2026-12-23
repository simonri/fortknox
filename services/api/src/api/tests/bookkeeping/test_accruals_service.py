"""The accrual-schedule service paths bookkeeping.api.01 ported early (postDueInstallments, dissolveScheduleNow) and
createInvoicePaymentJournalEntry, against the real database through the ported engine. The cases follow
lib/bookkeeping/accruals/__tests__/service.test.ts and lib/bookkeeping/__tests__/invoice-entries.test.ts where they
pin these functions: due months only, the lock-date floor, the CAS claim, schedule completion, the dissolution's
öre sum and refusals; the payment entry's 1930/1510 shape, partial payments, the FX difference lines and the missing
rate refusal.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts import service as accounts
from api.bookkeeping import accruals_service, invoice_entries
from api.bookkeeping.accruals_errors import AccrualNothingToDissolveError, AccrualScheduleNotActiveError, AccrualScheduleNotFoundError
from api.money import js_round2
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from api.tests.tenancy.conftest import fake_while_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def resolve_sek_amount_or_null(amount: Any, amount_sek: Any, currency: str | None, exchange_rate: Any) -> Any:
  """currency-utils.ts resolveSekAmountOrNull (ledger's, faked while it is a stub)."""
  if not currency or currency == "SEK":
    return amount
  if amount_sek is not None:
    return js_round2(amount_sek)
  if exchange_rate is not None and exchange_rate > 0:
    return js_round2(float(amount) * float(exchange_rate))
  return None


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)
  fake_while_stubbed(monkeypatch, accounts, "resolve_sek_amount_or_null", resolve_sek_amount_or_null, 1, None, "SEK", None)


async def seeded(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1510", "1930", "2970", "3001", "3960", "7960")
  return s


async def insert_invoice(session: AsyncSession, s: Seeded, **cols: Any) -> dict[str, Any]:
  customer = await scalar(session, "INSERT INTO customers (user_id, company_id, name) VALUES (:u, :c, 'Kund AB') RETURNING id", u=s.user_id, c=s.company_id)
  values = {
    "invoice_number": f"F{uuid4().hex[:6]}",
    "total": 1250,
    "currency": "SEK",
    "exchange_rate": None,
    "total_sek": None,
    "paid_amount": 0,
    "remaining_amount": 1250,
    **cols,
  }
  invoice_id = await scalar(
    session,
    """INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, subtotal, vat_amount, total,
                             total_sek, paid_amount, remaining_amount, currency, exchange_rate)
       VALUES (:u, :c, :cu, :n, '2026-03-01', '2026-03-31', 'sent', :total, 0, :total, :total_sek, :paid, :remaining, :currency, :rate) RETURNING id""",
    u=s.user_id,
    c=s.company_id,
    cu=customer,
    n=values["invoice_number"],
    total=values["total"],
    total_sek=values["total_sek"],
    paid=values["paid_amount"],
    remaining=values["remaining_amount"],
    currency=values["currency"],
    rate=values["exchange_rate"],
  )
  return {"id": str(invoice_id), **values, "default_dimensions": {}}


async def insert_schedule(
  session: AsyncSession, s: Seeded, months: list[tuple[str, Any]], *, status: str = "active", description: str | None = "Support", target: str = "3001"
) -> UUID:
  invoice = await insert_invoice(session, s)
  schedule_id = await scalar(
    session,
    """INSERT INTO accrual_schedules (user_id, company_id, direction, invoice_id, balance_account, target_account, total_amount, period_start,
                                      period_end, months, posting_floor_date, status, description)
       VALUES (:u, :c, 'revenue', CAST(:i AS uuid), '2970', :target, :total, :start, :end, :n, '2026-01-01', :status, :d) RETURNING id""",
    u=s.user_id,
    c=s.company_id,
    i=invoice["id"],
    total=sum(a for _, a in months),
    start=date.fromisoformat(months[0][0]),
    end=date.fromisoformat(months[-1][0]),
    n=len(months),
    status=status,
    d=description,
    target=target,
  )
  for month, amount in months:
    await session.execute(
      text("INSERT INTO accrual_schedule_installments (user_id, company_id, schedule_id, period_month, amount) VALUES (:u, :c, :s, :m, :a)"),
      {"u": s.user_id, "c": s.company_id, "s": schedule_id, "m": date.fromisoformat(month), "a": amount},
    )
  return schedule_id


async def installment_states(session: AsyncSession, schedule_id: UUID) -> list[tuple[str, str]]:
  rows = await session.execute(
    text("SELECT to_char(period_month, 'YYYY-MM'), status FROM accrual_schedule_installments WHERE schedule_id = :s ORDER BY period_month"), {"s": schedule_id}
  )
  return [tuple(r) for r in rows.all()]


class TestPostDueInstallments:
  async def test_posts_the_months_that_have_begun_and_leaves_the_rest_pending(self, session: AsyncSession) -> None:
    s = await seeded(session)
    schedule = await insert_schedule(session, s, [("2026-01-01", 100), ("2026-02-01", 100), ("2026-03-01", 100)])
    result = await accruals_service.post_due_installments(session, s.company_id, today="2026-02-15")
    assert accruals_service.post_due_result_json(result) == {"posted": 2, "failed": 0, "skipped": 0, "errors": []}
    assert await installment_states(session, schedule) == [("2026-01", "posted"), ("2026-02", "posted"), ("2026-03", "pending")]
    rows = (
      await session.execute(
        text("""
          SELECT e.description, to_char(e.entry_date, 'YYYY-MM-DD'), e.source_type, l.account_number, l.debit_amount, l.credit_amount
            FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
           WHERE e.company_id = :c ORDER BY e.voucher_number, l.sort_order
        """),
        {"c": s.company_id},
      )
    ).all()
    assert [tuple(r) for r in rows[:2]] == [
      ("Periodisering 2026-01: Support", "2026-01-01", "accrual", "2970", Decimal("100.00"), Decimal("0.00")),
      ("Periodisering 2026-01: Support", "2026-01-01", "accrual", "3001", Decimal("0.00"), Decimal("100.00")),
    ]
    assert await scalar(session, "SELECT status FROM accrual_schedules WHERE id = :s", s=schedule) == "active"

    await accruals_service.post_due_installments(session, s.company_id, today="2026-03-01")
    assert await scalar(session, "SELECT status FROM accrual_schedules WHERE id = :s", s=schedule) == "completed"

  async def test_clamps_the_entry_date_to_the_day_after_the_lock_date(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await insert_schedule(session, s, [("2026-01-01", 100)])
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, DATE '2026-01-31')"),
      {"c": s.company_id, "u": s.user_id},
    )
    await accruals_service.post_due_installments(session, s.company_id, today="2026-02-10")
    assert await scalar(session, "SELECT to_char(entry_date, 'YYYY-MM-DD') FROM journal_entries WHERE company_id = :c", c=s.company_id) == "2026-02-01"

  async def test_a_failure_is_recorded_on_the_installment_and_never_blocks_the_rest(self, session: AsyncSession) -> None:
    s = await seeded(session)
    broken = await insert_schedule(session, s, [("2026-01-01", 100)], target="3999")
    healthy = await insert_schedule(session, s, [("2026-01-01", 100)])
    result = await accruals_service.post_due_installments(session, s.company_id, today="2026-01-20")
    assert (result.posted, result.failed, result.skipped) == (1, 1, 0)
    assert result.errors[0]["message"] == "Accounts not enabled in chart of accounts: 3999"
    assert await installment_states(session, broken) == [("2026-01", "pending")]
    assert await scalar(session, "SELECT last_error FROM accrual_schedule_installments WHERE schedule_id = :s", s=broken) == result.errors[0]["message"]
    assert await installment_states(session, healthy) == [("2026-01", "posted")]

  async def test_a_deferral_month_waits_for_its_release_day(self, session: AsyncSession) -> None:
    # installmentDueDate at f55bc8614: the month has begun but its release day is ahead, so it stays pending, as the
    # list's due_count says.
    s = await seeded(session)
    schedule = await insert_schedule(session, s, [("2026-02-01", 100)])
    await session.execute(text("UPDATE accrual_schedules SET release_day = 25 WHERE id = :id"), {"id": schedule})
    result = await accruals_service.post_due_installments(session, s.company_id, today="2026-02-24")
    assert result.posted == 0
    assert await installment_states(session, schedule) == [("2026-02", "pending")]
    result = await accruals_service.post_due_installments(session, s.company_id, today="2026-02-25")
    assert result.posted == 1
    assert await installment_states(session, schedule) == [("2026-02", "posted")]

  async def test_skips_schedules_that_are_not_active(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await insert_schedule(session, s, [("2026-01-01", 100)], status="cancelled")
    result = await accruals_service.post_due_installments(session, s.company_id, today="2026-06-01")
    assert result.posted == 0
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=s.company_id) == 0


class TestDissolveScheduleNow:
  async def test_books_the_remainder_in_one_entry_and_completes_the_schedule(self, session: AsyncSession) -> None:
    s = await seeded(session)
    schedule = await insert_schedule(session, s, [("2026-05-01", 33.33), ("2026-06-01", 33.33), ("2026-07-01", 33.34)])
    result = await accruals_service.dissolve_schedule_now(session, s.company_id, s.user_id, str(schedule), today="2026-04-10")
    assert result.amount == Decimal("100")
    assert await installment_states(session, schedule) == [("2026-05", "posted"), ("2026-06", "posted"), ("2026-07", "posted")]
    assert await scalar(session, "SELECT status FROM accrual_schedules WHERE id = :s", s=schedule) == "completed"
    entry = (
      await session.execute(
        text("SELECT description, to_char(entry_date, 'YYYY-MM-DD') FROM journal_entries WHERE id = CAST(:id AS uuid)"), {"id": result.journal_entry_id}
      )
    ).one()
    assert tuple(entry) == ("Periodisering, slutupplösning: Support", "2026-04-10")

  async def test_refusals(self, session: AsyncSession) -> None:
    s = await seeded(session)
    with pytest.raises(AccrualScheduleNotFoundError):
      await accruals_service.dissolve_schedule_now(session, s.company_id, s.user_id, "not-a-uuid")
    cancelled = await insert_schedule(session, s, [("2026-05-01", 100)], status="cancelled")
    with pytest.raises(AccrualScheduleNotActiveError):
      await accruals_service.dissolve_schedule_now(session, s.company_id, s.user_id, str(cancelled))
    done = await insert_schedule(session, s, [("2026-05-01", 100)])
    await accruals_service.dissolve_schedule_now(session, s.company_id, s.user_id, str(done), today="2026-04-10")
    await session.execute(text("UPDATE accrual_schedules SET status = 'active' WHERE id = :s"), {"s": done})
    with pytest.raises(AccrualNothingToDissolveError):
      await accruals_service.dissolve_schedule_now(session, s.company_id, s.user_id, str(done), today="2026-04-10")
    # Nothing pending: the schedule is completed on the way out.
    assert await scalar(session, "SELECT status FROM accrual_schedules WHERE id = :s", s=done) == "completed"


async def lines_of(session: AsyncSession, entry: dict[str, Any]) -> list[tuple[str, float, float, str | None]]:
  return [(l["account_number"], l["debit_amount"], l["credit_amount"], l["line_description"]) for l in entry["lines"]]


class TestInvoicePaymentJournalEntry:
  async def test_books_the_outstanding_amount_bank_against_receivable(self, session: AsyncSession) -> None:
    s = await seeded(session)
    invoice = await insert_invoice(session, s)
    entry = await invoice_entries.create_invoice_payment_journal_entry(session, s.company_id, s.user_id, invoice, "2026-03-20", None, "Kund AB", None, "1930")
    assert entry is not None
    assert (entry["source_type"], entry["source_id"], entry["description"]) == (
      "invoice_paid",
      invoice["id"],
      f"Inbetalning kundfaktura {invoice['invoice_number']}, Kund AB",
    )
    assert await lines_of(session, entry) == [
      ("1930", 1250, 0, f"Inbetalning kundfaktura {invoice['invoice_number']}, Kund AB"),
      ("1510", 0, 1250, f"Inbetalning kundfaktura {invoice['invoice_number']}, Kund AB"),
    ]

  async def test_a_partial_payment_books_the_amount_paid(self, session: AsyncSession) -> None:
    s = await seeded(session)
    invoice = await insert_invoice(session, s)
    entry = await invoice_entries.create_invoice_payment_journal_entry(
      session, s.company_id, s.user_id, invoice, "2026-03-20", None, None, Decimal("500"), "1930"
    )
    assert entry["description"] == f"Delbetalning kundfaktura {invoice['invoice_number']}"
    assert [(a, d, c) for a, d, c, _ in await lines_of(session, entry)] == [("1930", 500, 0), ("1510", 0, 500)]

  async def test_an_unmaintained_zero_remaining_falls_back_to_total_less_paid(self, session: AsyncSession) -> None:
    s = await seeded(session)
    invoice = await insert_invoice(session, s, paid_amount=250, remaining_amount=0)
    entry = await invoice_entries.create_invoice_payment_journal_entry(session, s.company_id, s.user_id, invoice, "2026-03-20", None, None, None, "1930")
    assert [(a, d, c) for a, d, c, _ in await lines_of(session, entry)] == [("1930", 1000, 0), ("1510", 0, 1000)]

  async def test_a_foreign_payment_books_the_rate_difference(self, session: AsyncSession) -> None:
    s = await seeded(session)
    invoice = await insert_invoice(session, s, total=100, remaining_amount=100, currency="EUR", exchange_rate=11.5, total_sek=1150)
    gain = await invoice_entries.create_invoice_payment_journal_entry(session, s.company_id, s.user_id, invoice, "2026-03-20", 20, None, None, "1930")
    assert [(a, d, c) for a, d, c, _ in await lines_of(session, gain)] == [("1930", 1170, 0), ("1510", 0, 1150), ("3960", 0, 20)]
    assert gain["lines"][2]["line_description"] == "Valutakursvinst"
    loss = await invoice_entries.create_invoice_payment_journal_entry(session, s.company_id, s.user_id, invoice, "2026-03-20", -12.5, None, None, "1930")
    assert [(a, d, c) for a, d, c, _ in await lines_of(session, loss)] == [("1930", 1137.5, 0), ("1510", 0, 1150), ("7960", 12.5, 0)]

  async def test_refuses_a_foreign_invoice_without_a_rate_and_answers_none_without_a_period(self, session: AsyncSession) -> None:
    s = await seeded(session)
    invoice = await insert_invoice(session, s, total=100, remaining_amount=40, currency="EUR")
    with pytest.raises(invoice_entries.InvoiceFxRateMissingError) as raised:
      await invoice_entries.create_invoice_payment_journal_entry(session, s.company_id, s.user_id, invoice, "2026-03-20", None, None, None, "1930")
    assert str(raised.value) == "Invoice is in EUR but has no exchange rate on file; refusing to post it as if 1 EUR = 1 SEK."
    assert await invoice_entries.create_invoice_payment_journal_entry(session, s.company_id, s.user_id, invoice, "2031-01-01", None, None, None, "1930") is None
