"""syncCurrencyRevaluationReversals and revaluationReversalLines (src/lib/bookkeeping/currency-revaluation.ts at
f55bc8614, accounted#58): the återföring of a balansdag revaluation on the next year's first day, through the real
engine against the migrated database.

Port of src/lib/bookkeeping/__tests__/currency-revaluation-reversal.test.ts (6 cases; bookkeeping.delta.10), whose
subject is ledger's. The syncCurrencyRevaluationReversals block: posts nothing a second time, resolves no next year
when the year holds no revaluation, stornoes the återföring of a revaluation stornoed since, and the återföring's lines
stand on the opposite side and balance. The two balansdagar on one open EUR receivable: each krona of exchange
difference reaches 3960/7960 once, summed over every verifikat of the years; the TS's in-memory ledger is real rows
here, and the payment the doors would book is inserted as its verifikat and invoice_payments row.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.currency import revaluation, riksbanken
from api.currency.revaluation import revaluation_reversal_lines, sync_currency_revaluation_reversals
from api.models.user import User
from api.money import js_round2
from api.settings import settings
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.ledger.test_currency_revaluation import insert_invoice, insert_payment
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REVALUATION = [("1510", 500, 0), ("3960", 0, 500), ("7960", 120, 0), ("2440", 0, 120)]


class Years:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.resolved = 0

  async def setup(self) -> None:
    self.closed = await insert_period(self.session, self.company, self.user.id, start=date(2024, 1, 1), end=date(2024, 12, 31))
    self.next = await insert_period(self.session, self.company, self.user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))

  async def next_period(self) -> dict[str, Any]:
    self.resolved += 1
    return {"id": str(self.next), "period_start": "2025-01-01"}

  async def revaluation(self) -> UUID:
    entry_id, _ = await insert_entry(
      self.session,
      self.company,
      self.user.id,
      self.closed,
      REVALUATION,
      entry_date=date(2024, 12, 31),
      source_type="currency_revaluation",
      voucher_number=900,  # clear of the engine's own sequence, which starts at 1 for the storno
      description="Omvärdering utländsk valuta 2024-12-31",
    )
    return entry_id

  async def sync(self) -> dict[str, Any]:
    return dict(await sync_currency_revaluation_reversals(self.session, self.company, self.user.id, self.closed, self.next_period))

  async def reversals(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(
      text("""
        SELECT id::text AS id, source_id::text AS source_id, status, entry_date, description FROM journal_entries
        WHERE company_id = :c AND fiscal_period_id = :p AND source_type = 'currency_revaluation'
      """),
      {"c": self.company, "p": self.next},
    )
    return [dict(row) for row in rows.mappings().all()]

  async def events_behind(self, column: str, entry_id: Any) -> list[tuple[str, str | None]]:
    """(kind, evidence.link_basis) of the business events linked to the entries whose `column` is entry_id."""
    rows = await self.session.execute(
      text(f"""
        SELECT be.kind, be.evidence->>'link_basis' FROM business_events be
        JOIN business_event_entries bee ON bee.business_event_id = be.id
        JOIN journal_entries je ON je.id = bee.journal_entry_id
        WHERE be.company_id = :c AND {column} = CAST(:e AS uuid)
      """),
      {"c": self.company, "e": str(entry_id)},
    )
    return [(kind, basis) for kind, basis in rows.all()]


@pytest_asyncio.fixture
async def years(session: AsyncSession, company: UUID, user: User) -> Years:
  y = Years(session, company, user)
  await y.setup()
  return y


class TestSyncCurrencyRevaluationReversals:
  async def test_reads_one_query_and_resolves_no_next_year_when_the_year_holds_no_revaluation(self, years: Years) -> None:
    assert await years.sync() == {"posted": [], "stornoed": []}
    assert years.resolved == 0

  async def test_posts_the_atterforing_on_the_next_years_first_day_naming_the_revaluation(self, years: Years, session: AsyncSession) -> None:
    revaluation = await years.revaluation()

    result = await years.sync()

    (entry,) = result["posted"]
    (row,) = await years.reversals()
    assert (row["id"], row["source_id"], row["status"], row["entry_date"]) == (str(entry["id"]), str(revaluation), "posted", date(2025, 1, 1))
    assert row["description"] == "Återföring omvärdering utländsk valuta 2024-12-31"
    lines = (
      await session.execute(
        text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY account_number"),
        {"e": row["id"]},
      )
    ).all()
    assert [tuple(line) for line in lines] == [
      ("1510", Decimal(0), Decimal(500)),
      ("2440", Decimal(120), Decimal(0)),
      ("3960", Decimal(500), Decimal(0)),
      ("7960", Decimal(0), Decimal(120)),
    ]

  async def test_posts_nothing_a_second_time(self, years: Years) -> None:
    await years.revaluation()
    assert len((await years.sync())["posted"]) == 1

    assert await years.sync() == {"posted": [], "stornoed": []}
    assert len(await years.reversals()) == 1

  async def test_stornoes_the_atterforing_of_a_revaluation_stornoed_since_and_posts_no_new_one(self, years: Years) -> None:
    revaluation = await years.revaluation()
    (posted,) = (await years.sync())["posted"]
    await engine.reverse_entry(years.session, years.company, years.user.id, str(revaluation))

    result = await years.sync()

    assert result == {"posted": [], "stornoed": [str(posted["id"])]}
    statuses = {row["id"]: row["status"] for row in await years.reversals()}
    assert statuses[str(posted["id"])] == "reversed"

  async def test_without_a_link_basis_both_events_carry_the_user_created_default(self, years: Years, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    revaluation = await years.revaluation()
    (posted,) = (await years.sync())["posted"]
    assert await years.events_behind("je.id", posted["id"]) == [("ledger.currency_revaluation", "user_created")]

    await engine.reverse_entry(years.session, years.company, years.user.id, str(revaluation))
    assert (await years.sync())["stornoed"] == [str(posted["id"])]
    ((_, storno_basis),) = await years.events_behind("je.reverses_id", posted["id"])
    assert storno_basis == "user_created"


class TestRevaluationReversalLines:
  async def test_every_line_stands_on_the_opposite_side_and_the_verifikat_balances(self) -> None:
    lines = revaluation_reversal_lines(
      [
        {"account_number": "1510", "debit_amount": "1000.004", "credit_amount": None, "line_description": "Omvärdering kundfordringar"},
        {"account_number": "3960", "debit_amount": 0, "credit_amount": 1000, "line_description": None},
      ]
    )
    assert lines == [
      {"account_number": "1510", "debit_amount": Decimal(0), "credit_amount": Decimal(1000), "line_description": "Återföring: Omvärdering kundfordringar"},
      {"account_number": "3960", "debit_amount": Decimal(1000), "credit_amount": Decimal(0), "line_description": "Återföring:"},
    ]
    assert sum(line["debit_amount"] for line in lines) == sum(line["credit_amount"] for line in lines)


# ── two balansdagar on one open receivable (accounted#58) ──────────────────────────────────────────────────────────

AMOUNT_EUR = 1000
ORIGINAL_RATE = Decimal("11.0")
RATES = {"2025-12-31": Decimal("11.5"), "2026-12-31": Decimal("11.8")}


class Ledger:
  """The TS's in-memory ledger, as real rows: an EUR receivable the invoice booked on 1510 at the original rate, the
  three years, and the real revaluation and återföring through the real engine. Both balansdagar lie in the past
  (today is 2027-03-01), so the as-of reconstruction is the path taken."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def setup(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(revaluation, "today_iso_stockholm", lambda: "2027-03-01")

    async def rate(currency: str, day: Any = None, session: Any = None) -> Any:
      iso = str(day)[:10]
      return None if iso not in RATES else {"currency": currency, "rate": RATES[iso], "date": iso}

    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", rate)
    await self.session.execute(
      text("""
        INSERT INTO company_settings (company_id, accounting_method, defer_invoice_booking) VALUES (:c, 'accrual', false)
        ON CONFLICT (company_id) DO NOTHING
      """),
      {"c": self.company},
    )
    self.fy = {
      year: await insert_period(self.session, self.company, self.user.id, start=date(year, 1, 1), end=date(year, 12, 31)) for year in (2025, 2026, 2027)
    }
    booked = js_round2(AMOUNT_EUR * ORIGINAL_RATE)
    invoice_entry, _ = await insert_entry(
      self.session,
      self.company,
      self.user.id,
      self.fy[2025],
      [("1510", booked, 0), ("3308", 0, booked)],
      entry_date=date(2025, 11, 15),
      source_type="invoice_created",
      voucher_number=900,
    )
    self.invoice = await insert_invoice(
      self.session,
      self.company,
      self.user,
      invoice_date="2025-11-15",
      due_date="2025-12-15",
      currency="EUR",
      exchange_rate=ORIGINAL_RATE,
      total=AMOUNT_EUR,
      remaining_amount=AMOUNT_EUR,
      paid_amount=0,
      status="sent",
      journal_entry_id=invoice_entry,
    )

  def next_of(self, year: int) -> Any:
    async def resolve() -> dict[str, Any]:
      return {"id": str(self.fy[year]), "period_start": f"{year}-01-01"}

    return resolve

  async def execute(self, year: int) -> Any:
    return await revaluation.execute_currency_revaluation(self.session, self.company, f"{year}-12-31", self.fy[year], self.user.id)

  async def sync(self, year: int) -> dict[str, Any]:
    return dict(await sync_currency_revaluation_reversals(self.session, self.company, self.user.id, self.fy[year], self.next_of(year + 1)))

  async def balance(self, account: str, year: int | None = None) -> Decimal:
    """Debit less credit on `account` over the posted ledger (a reversed verifikat still stands), optionally one year."""
    net = await self.session.scalar(
      text("""
        SELECT coalesce(sum(l.debit_amount - l.credit_amount), 0) FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
        WHERE e.company_id = :c AND e.status IN ('posted', 'reversed') AND l.account_number = :a
          AND (CAST(:p AS uuid) IS NULL OR e.fiscal_period_id = CAST(:p AS uuid))
      """),
      {"c": self.company, "a": account, "p": self.fy[year] if year else None},
    )
    return js_round2(Decimal(net))

  async def fx_result(self, year: int | None = None) -> Decimal:
    """The exchange result booked (3960 credit less 7960 debit), optionally one year only."""
    return js_round2(-(await self.balance("3960", year)) - (await self.balance("7960", year)))


@pytest_asyncio.fixture
async def ledger(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Ledger:
  ledger = Ledger(session, company, user)
  await ledger.setup(monkeypatch)
  return ledger


class TestTwoBalansdagarOnOneOpenReceivable:
  async def test_books_closing_rate_2_less_original_rate_times_amount_once_and_each_year_only_its_own_part(self, ledger: Ledger) -> None:
    # Year 1: the close values the receivable at 11.5 and turns it back on 1 January.
    await ledger.execute(2025)
    first = await ledger.sync(2025)
    [posted] = first["posted"]
    assert (str(posted["fiscal_period_id"]), str(posted["entry_date"]), posted["source_type"]) == (str(ledger.fy[2026]), "2026-01-01", "currency_revaluation")

    # Year 2: still open, valued at 11.8. Not refused as a second revaluation of the year: the återföring that sits in
    # it is not one.
    second = await ledger.execute(2026)
    assert second is not None
    # Measured from the original rate again, which the återföring made right.
    item = second["preview"]["items"][0]
    assert (Decimal(str(item["original_rate"])), Decimal(str(item["closing_rate"])), Decimal(str(item["difference_sek"]))) == (
      ORIGINAL_RATE,
      Decimal("11.8"),
      Decimal(800),
    )

    assert await ledger.fx_result() == js_round2((RATES["2026-12-31"] - ORIGINAL_RATE) * AMOUNT_EUR)
    # Each year books the difference that arose in it: 500 and then 300.
    assert await ledger.fx_result(2025) == js_round2((RATES["2025-12-31"] - ORIGINAL_RATE) * AMOUNT_EUR)
    assert await ledger.fx_result(2026) == js_round2((RATES["2026-12-31"] - RATES["2025-12-31"]) * AMOUNT_EUR)
    # The receivable stands at the second closing rate, not above it.
    assert await ledger.balance("1510") == js_round2(AMOUNT_EUR * RATES["2026-12-31"])

    # Year 2's close turns back year 2's revaluation only: the återföring of year 1 that sits in year 2 is never
    # turned back again.
    third = await ledger.sync(2026)
    [posted] = third["posted"]
    assert (str(posted["fiscal_period_id"]), str(posted["source_id"])) == (str(ledger.fy[2027]), str(second["entry"]["id"]))
    assert await ledger.fx_result(2027) == -800

  async def test_a_payment_after_the_balansdag_realises_the_whole_difference_once_from_the_original_rate(
    self, ledger: Ledger, session: AsyncSession, user: User
  ) -> None:
    await ledger.execute(2025)
    await ledger.sync(2025)

    # What the payment doors book: 1510 cleared at the original rate, the realised difference against it on 3960.
    paid_rate = Decimal("11.6")
    await insert_entry(
      session,
      ledger.company,
      user.id,
      ledger.fy[2026],
      [
        ("1930", js_round2(AMOUNT_EUR * paid_rate), 0),
        ("1510", 0, js_round2(AMOUNT_EUR * ORIGINAL_RATE)),
        ("3960", 0, js_round2(AMOUNT_EUR * (paid_rate - ORIGINAL_RATE))),
      ],
      entry_date=date(2026, 3, 10),
      source_type="invoice_paid",
      voucher_number=901,
    )
    await session.execute(
      text("UPDATE invoices SET status = 'paid', paid_amount = :a, remaining_amount = 0, paid_at = :t WHERE id = CAST(:id AS uuid)"),
      {"a": AMOUNT_EUR, "t": datetime(2026, 3, 10, tzinfo=UTC), "id": ledger.invoice},
    )
    await insert_payment(session, ledger.company, user, "invoice_payments", "invoice_id", ledger.invoice, AMOUNT_EUR, "2026-03-10")

    # Nothing open on the second balansdag: nothing to value.
    assert await ledger.execute(2026) is None

    assert await ledger.fx_result() == js_round2((paid_rate - ORIGINAL_RATE) * AMOUNT_EUR)
    assert await ledger.fx_result(2026) == js_round2((paid_rate - RATES["2025-12-31"]) * AMOUNT_EUR)
    # No unrealised gain left behind on a paid receivable.
    assert await ledger.balance("1510") == 0
