"""src/lib/reconciliation/__tests__/bank-balance-check.test.ts on real rows (api.reconciliation.bank_balance_check). The
company, its fiscal years and its bank rows are in the database, so get_bank_balance_facts answers for itself; the
trial balance is replaced, as in the TS."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.reconciliation import bank_balance_check as checks
from api.reconciliation.bank_balance_check import bank_balance_day, booked_balance_on_day, check_bank_balance, day_end_balance, get_bank_balance_facts
from api.reports import service as reports
from api.tests.fixtures.pg import Seeded, as_user, seed_company
from api.tests.reconciliation.rows import bank_lines, cash_account, entry, failing_statements, fiscal_year, transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

D = Decimal
REFUSED_BALANCE = {"check": None, "refusal": "NO_BANK_BALANCE"}


class TrialBalance:
  """The trial balance answers 1930 = `balances[to_date]` for the fiscal period it is asked about."""

  def __init__(self) -> None:
    self.balances: dict[str, Any] = {}
    self.calls: list[tuple[str, dict[str, Any]]] = []

  async def __call__(self, session: AsyncSession, company_id: Any, period_id: str, **options: Any) -> dict[str, Any]:
    self.calls.append((period_id, options))
    amount = D(str(self.balances[options["to_date"]]))
    return {"rows": [{"account_number": "1930", "closing_debit": max(amount, D(0)), "closing_credit": max(-amount, D(0))}]}


@pytest.fixture
def booked(monkeypatch: pytest.MonkeyPatch) -> TrialBalance:
  fake = TrialBalance()
  monkeypatch.setattr(reports, "generate_trial_balance", fake)
  return fake


class Books:
  def __init__(self, session: AsyncSession, seeded: Seeded, cash: UUID, year_2025: UUID) -> None:
    self.session, self.seeded, self.cash, self.year_2025 = session, seeded, cash, year_2025
    self.company = seeded.company_id

  def account(self, **overrides: Any) -> dict[str, Any]:
    return {
      "id": str(self.cash),
      "ledger_account": "1930",
      "currency": "SEK",
      "is_primary": True,
      "balance": D(1000),
      "balance_updated_at": "2026-10-26T10:00:00Z",
      "balance_reference": None,
      **overrides,
    }

  async def row(self, on: str, amount: Any, balance_after: Any = None, **kwargs: Any) -> UUID:
    tx = await transaction(self.session, self.seeded, amount, date.fromisoformat(on), cash_account_id=self.cash, **kwargs)
    if balance_after is not None:
      await self.session.execute(text("UPDATE transactions SET balance_after = :b WHERE id = :t"), {"b": D(str(balance_after)), "t": tx})
    return tx

  async def booked_row(self, on: str, amount: Any, number: int, fiscal_period_id: UUID | None = None) -> UUID:
    je = await entry(self.session, self.seeded, number, bank_lines(amount), on=date.fromisoformat(on), fiscal_period_id=fiscal_period_id)
    return await self.row(on, amount, journal_entry_id=je)


@pytest_asyncio.fixture
async def books(session: AsyncSession, booked: TrialBalance) -> Books:
  seeded = await seed_company(session)
  year = await fiscal_year(session, seeded, 2025)
  return Books(session, seeded, await cash_account(session, seeded.company_id, "1930", is_primary=True), year)


@pytest.mark.asyncio
class TestCheckBankBalance:
  async def test_refuses_without_a_balance_from_the_bank(self, session: AsyncSession, books: Books) -> None:
    assert await check_bank_balance(session, books.company, books.account(balance=None)) == REFUSED_BALANCE
    assert await check_bank_balance(session, books.company, books.account(balance_updated_at=None)) == REFUSED_BALANCE

  async def test_refuses_an_account_kept_in_another_currency_than_the_ledger(self, session: AsyncSession, books: Books, booked: TrialBalance) -> None:
    assert await check_bank_balance(session, books.company, books.account(currency="EUR")) == {"check": None, "refusal": "FOREIGN_CURRENCY_ACCOUNT"}
    assert booked.calls == []

  async def test_refuses_when_no_fiscal_year_holds_the_bank_day(self, session: AsyncSession, books: Books) -> None:
    account = books.account(balance_updated_at="2027-10-26T10:00:00Z")
    assert await check_bank_balance(session, books.company, account) == {"check": None, "refusal": "NO_FISCAL_PERIOD"}

  async def test_splits_the_difference_into_unbooked_rows_the_bank_before_its_history_and_the_rest_to_the_ore(
    self, session: AsyncSession, books: Books, booked: TrialBalance
  ) -> None:
    await books.booked_row("2026-06-01", 450, 1)
    await books.row("2026-07-01", 100)
    await books.row("2026-07-02", 50)
    await books.row("2026-05-01", -50, is_ignored=True)
    # After the bank's day: in no sum.
    await books.row("2026-10-27", 999)
    booked.balances = {"2026-10-26": 700, "2026-05-31": 300}

    result = await check_bank_balance(session, books.company, books.account())

    assert result == {
      "refusal": None,
      "check": {
        "as_of": "2026-10-26",
        "fetched_at": "2026-10-26T10:00:00Z",
        "balance_type": None,
        "bank_balance": D(1000),
        "booked_balance": D(700),
        "difference": D(300),
        "unbooked": {"count": 2, "total": D(150)},
        # The bank held 1000 - 600 = 400 before its first row; the books 300.
        "before_history": {"history_start": "2026-06-01", "bank_balance": D(400), "booked_balance": D(300), "difference": D(100)},
        "ignored": {"count": 1, "total": D(-50)},
        "rest": D(50),
      },
    }
    # Both sides as the balance sheet reads them: the period holding each day.
    fy = str(books.seeded.fiscal_period_id)
    assert booked.calls == [(fy, {"closing_entry": "include", "to_date": "2026-10-26"}), (fy, {"closing_entry": "include", "to_date": "2026-05-31"})]

  async def test_reads_both_sides_on_the_stockholm_day_of_the_fetch(self, session: AsyncSession, books: Books, booked: TrialBalance) -> None:
    # 23:30 UTC on 25 October is 00:30 on the 26th in Stockholm (CET).
    booked.balances = {"2026-10-26": 1000}
    check = (await check_bank_balance(session, books.company, books.account(balance_updated_at="2026-10-25T23:30:00Z")))["check"]
    assert check is not None
    assert (check["as_of"], check["difference"]) == ("2026-10-26", D(0))

  async def test_reads_both_sides_on_the_banks_own_day_when_it_gave_one_with_this_balance(
    self, session: AsyncSession, books: Books, booked: TrialBalance
  ) -> None:
    # The bank's closingBooked figure is the close of the 25th; a row on the 26th is not in it.
    await books.row("2026-10-26", 300)
    booked.balances = {"2026-10-25": 1000}
    reference = {"date": "2026-10-25", "type": "closingBooked", "fetched_at": "2026-10-26T10:00:00+00:00"}
    check = (await check_bank_balance(session, books.company, books.account(balance_reference=reference)))["check"]
    assert check is not None
    assert (check["as_of"], check["fetched_at"], check["balance_type"]) == ("2026-10-25", "2026-10-26T10:00:00Z", "closingBooked")
    assert (check["difference"], check["unbooked"]["count"]) == (D(0), 0)

  async def test_counts_nothing_booked_before_the_first_fiscal_year(self, session: AsyncSession, books: Books, booked: TrialBalance) -> None:
    await books.booked_row("2025-01-01", 800, 1, books.year_2025)
    booked.balances = {"2026-10-26": 800}
    check = (await check_bank_balance(session, books.company, books.account()))["check"]
    assert check is not None
    assert check["before_history"] == {"history_start": "2025-01-01", "bank_balance": D(200), "booked_balance": D(0), "difference": D(200)}
    assert check["rest"] == 0

  async def test_has_no_history_part_without_a_bank_row_and_the_rest_is_the_whole_difference(
    self, session: AsyncSession, books: Books, booked: TrialBalance
  ) -> None:
    # Not the primary account, so a row with no cash account is not its own.
    await transaction(session, books.seeded, 75, date(2026, 3, 1))
    booked.balances = {"2026-10-26": 0}
    check = (await check_bank_balance(session, books.company, books.account(balance=D(25000), is_primary=False)))["check"]
    assert check is not None
    assert (check["difference"], check["before_history"], check["rest"]) == (D(25000), None, D(25000))

  async def test_rounds_every_part_to_the_ore(self, session: AsyncSession, books: Books, booked: TrialBalance) -> None:
    await books.row("2026-02-01", "0.1")
    await books.booked_row("2026-02-02", "0.2", 1)
    booked.balances = {"2026-10-26": "0.2", "2026-01-31": 0}
    check = (await check_bank_balance(session, books.company, books.account(balance="0.70")))["check"]
    assert check is not None and check["before_history"] is not None
    assert (check["bank_balance"], check["difference"], check["unbooked"]) == (D("0.7"), D("0.5"), {"count": 1, "total": D("0.1")})
    before = check["before_history"]
    assert (before["bank_balance"], before["booked_balance"], before["difference"], check["rest"]) == (D("0.4"), 0, D("0.4"), 0)

  async def test_raises_when_a_read_fails_rather_than_reporting_a_difference(self, session: AsyncSession, books: Books) -> None:
    async with failing_statements(session, "open_bank_rows", "permission denied", "42501"):
      with pytest.raises(RuntimeError, match="Kunde inte läsa bankens transaktioner"):
        await check_bank_balance(session, books.company, books.account())

  async def test_reads_nothing_of_a_company_the_signed_in_user_is_no_member_of(self, session: AsyncSession, books: Books) -> None:
    # Not in the TS: the function was SECURITY INVOKER, so RLS answered.
    await books.row("2026-06-01", 100)
    outsider = await seed_company(session)
    read = (session, books.company, str(books.cash), True, "SEK", "2026-10-26")
    async with as_user(session, books.seeded.user_id):
      assert (await get_bank_balance_facts(*read))["rows_count"] == 1
    async with as_user(session, outsider.user_id):
      assert (await get_bank_balance_facts(*read))["rows_count"] == 0


# (day, amount, balance_after): out of order on the 31st, 1 000 at the start of the month, 1 500 after the 30th, 1 250 at
# the end of the 31st.
ROWS: tuple[tuple[str, int, int | None], ...] = (
  ("2026-10-31", 50, 1250),
  ("2026-10-30", 500, 1500),
  ("2026-10-31", -300, 1200),
  ("2026-11-03", 100, 1350),
)


async def lay(books: Books, rows: Sequence[tuple[str, int, int | None]]) -> None:
  for on, amount, after in rows:
    await books.row(on, amount, after)


@pytest.mark.asyncio
class TestCheckBankBalanceOnAGivenDay:
  async def test_reads_the_bank_at_the_end_of_the_day_from_the_balance_after_its_last_row(
    self, session: AsyncSession, books: Books, booked: TrialBalance
  ) -> None:
    await lay(books, ROWS)
    booked.balances = {"2026-10-31": 1250, "2026-10-29": 1000}
    result = await check_bank_balance(session, books.company, books.account(), on="2026-10-31")
    check = result["check"]
    assert result["refusal"] is None and check is not None
    assert (check["as_of"], check["fetched_at"], check["balance_type"]) == ("2026-10-31", None, None)
    assert (check["bank_balance"], check["booked_balance"], check["difference"]) == (D(1250), D(1250), 0)
    assert check["unbooked"]["count"] == 3

  async def test_carries_the_last_day_with_rows_over_a_quiet_day_once_the_history_reaches_past_it(
    self, session: AsyncSession, books: Books, booked: TrialBalance
  ) -> None:
    await lay(books, ROWS)
    booked.balances = {"2026-11-01": 1000, "2026-10-29": 1000}
    check = (await check_bank_balance(session, books.company, books.account(), on="2026-11-01"))["check"]
    assert check is not None
    assert (check["as_of"], check["bank_balance"], check["booked_balance"], check["difference"]) == ("2026-11-01", D(1250), D(1000), D(250))

  async def test_has_no_balance_for_a_day_the_history_has_not_reached_yet(self, session: AsyncSession, books: Books, booked: TrialBalance) -> None:
    # The feed stops on the 31st and the bank reported no later balance: rows still to come could move the 2nd.
    await lay(books, ROWS[:3])
    assert await check_bank_balance(session, books.company, books.account(balance=None), on="2026-11-02") == REFUSED_BALANCE
    assert booked.calls == []

  async def test_has_no_balance_when_the_days_rows_carry_none_or_before_the_first_row(self, session: AsyncSession, books: Books) -> None:
    await lay(books, [("2026-10-31", 50, None), *ROWS[1:]])
    assert await check_bank_balance(session, books.company, books.account(), on="2026-10-31") == REFUSED_BALANCE
    assert await check_bank_balance(session, books.company, books.account(), on="2026-10-01") == REFUSED_BALANCE

  async def test_takes_the_balance_the_bank_reported_when_it_is_for_that_very_day_without_reading_rows(
    self, session: AsyncSession, books: Books, booked: TrialBalance, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def never(*args: Any) -> None:
      raise AssertionError("the bank rows were read for a day the bank reported")

    monkeypatch.setattr(checks, "_row_balance_on", never)
    booked.balances = {"2026-10-26": 1000}
    check = (await check_bank_balance(session, books.company, books.account(), on="2026-10-26"))["check"]
    assert check is not None
    assert (check["as_of"], check["fetched_at"], check["bank_balance"]) == ("2026-10-26", "2026-10-26T10:00:00Z", D(1000))

  async def test_ends_a_day_that_nets_to_zero_where_the_day_before_it_ended(self, session: AsyncSession, books: Books, booked: TrialBalance) -> None:
    # The 4th: +200 and -200 from 1 350 (the 3rd's end), which its rows alone cannot place.
    await lay(books, [*ROWS, ("2026-11-04", -200, 1350), ("2026-11-04", 200, 1550), ("2026-11-05", 10, 1360)])
    booked.balances = {"2026-11-04": 1350, "2026-10-29": 1000}
    check = (await check_bank_balance(session, books.company, books.account(), on="2026-11-04"))["check"]
    assert check is not None
    assert (check["as_of"], check["bank_balance"], check["booked_balance"], check["difference"]) == ("2026-11-04", D(1350), D(1350), 0)

  async def test_has_no_balance_for_a_day_that_nets_to_zero_when_the_day_before_cannot_have_been_its_start(self, session: AsyncSession, books: Books) -> None:
    # The 3rd ended on 1 350, but the 4th's rows start from 1 550 or 1 750: a row is missing.
    await lay(books, [*ROWS, ("2026-11-04", 200, 1750), ("2026-11-04", -200, 1550), ("2026-11-05", 10, 1560)])
    assert await check_bank_balance(session, books.company, books.account(), on="2026-11-04") == REFUSED_BALANCE

  async def test_the_booked_balance_on_a_day_reads_the_year_that_holds_it(self, session: AsyncSession, books: Books, booked: TrialBalance) -> None:
    # Not in the TS file: bookedBalanceOnDay, which the sign-off reads for a day the bank has no balance for.
    booked.balances = {"2025-12-31": -40}
    assert await booked_balance_on_day(session, books.company, "1930", "2025-12-31") == D(-40)
    assert booked.calls[0][0] == str(books.year_2025)
    assert await booked_balance_on_day(session, books.company, "1940", "2025-12-31") == 0
    assert await booked_balance_on_day(session, books.company, "1930", "2024-12-31") == 0
    assert await booked_balance_on_day(session, books.company, "1930", "2027-01-01") is None
    assert await booked_balance_on_day(session, uuid4(), "1930", "2026-01-01") is None


def day_row(amount: Any, balance_after: Any) -> dict[str, Any]:
  return {"amount": amount, "balance_after": balance_after}


class TestDayEndBalance:
  def test_finds_the_end_of_the_day_whatever_order_the_rows_come_in(self) -> None:
    rows = [day_row(50, 1250), day_row(-300, 1200), day_row(100, 1500)]
    assert day_end_balance(rows) == 1250
    assert day_end_balance(rows[::-1]) == 1250
    assert day_end_balance([day_row("12.10", "1000.10")]) == D("1000.1")

  def test_counts_a_row_the_feed_delivered_twice_once(self) -> None:
    assert day_end_balance([day_row(100, 1100), day_row(100, 1100)]) == 1100

  def test_gives_no_balance_when_a_row_has_none_when_the_chain_breaks_or_when_the_day_nets_to_zero(self) -> None:
    assert day_end_balance([]) is None
    assert day_end_balance([day_row(100, 1100), day_row(50, None)]) is None
    # Two rows that start from nothing on the day: a row is missing between them.
    assert day_end_balance([day_row(100, 1100), day_row(50, 2050)]) is None
    # +100 and -100: either row could be the last.
    assert day_end_balance([day_row(100, 1100), day_row(-100, 1000)]) is None


AT = "2026-10-26T10:00:00.123Z"


def ref(**overrides: Any) -> dict[str, Any]:
  return {"date": "2026-10-23", "type": "CLBD", "fetched_at": "2026-10-26T10:00:00.123+00:00", **overrides}


class TestBankBalanceDay:
  def test_takes_the_banks_day_and_type_when_the_reference_came_with_this_balance(self) -> None:
    assert bank_balance_day(AT, ref()) == ("2026-10-23", "CLBD")
    assert bank_balance_day(AT, ref(date="2026-10-26", type=None)) == ("2026-10-26", None)

  @pytest.mark.parametrize(
    "reference",
    [
      pytest.param(None, id="no reference"),
      pytest.param(ref(fetched_at="2026-10-25T10:00:00+00:00"), id="a reference from an earlier balance"),
      pytest.param(ref(date="2026-10-27"), id="a day after the fetch"),
      pytest.param(ref(date="2026-02-30"), id="an impossible day"),
      pytest.param(ref(date="2026-10-23T00:00:00Z"), id="a timestamp for a day"),
      pytest.param(ref(fetched_at=None), id="no stamp"),
      pytest.param("2026-10-23", id="a bare string"),
    ],
  )
  def test_falls_back_to_the_stockholm_day_of_the_fetch(self, reference: Any) -> None:
    assert bank_balance_day(AT, reference) == ("2026-10-26", None)
