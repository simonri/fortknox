"""Port of src/lib/transactions/__tests__/skattekonto-tax-double.test.ts (22), beside the early port of its subject
(api.transactions.skattekonto_tax_double, banking.delta.11). Issue #50: a skattekonto row booked first (D 2650 / K 1630),
then the bank payment categorised straight to the tax account (D 2650 / K 1930) clears the moms twice.

The detector reads real verifikat. The accounts case compares with the TS constant's values: skattekonto-account.ts is
the skatteverket module's and is not ported yet.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.cash_world import hidden
from api.tests.banking.conftest import replica
from api.tests.banking.test_booking_duplicate_detection import World, no_queries
from api.transactions.skattekonto_tax_accounts import SKATTEKONTO_LEDGER_ACCOUNT_SET
from api.transactions.skattekonto_tax_double import (
  BookingCounterLine,
  calendar_month_of,
  detect_kontering_booking_duplicate,
  detect_skattekonto_tax_double,
  direct_tax_counter_lines,
  is_skattekonto_tax_candidate_for,
  is_skattekonto_tax_double,
  pick_skattekonto_tax_twin,
  skattekonto_tax_double_agent_message,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def kontering(*lines: tuple[str, float]) -> list[BookingCounterLine]:
  return [{"account_number": account, "net": net} for account, net in lines]


# The bank payment categorised straight to 2650.
DIRECT = kontering(("2650", 12225), ("1930", -12225))
PROBES = kontering(("2650", 12225))


def entry_lines(entry_id: str, day: str, *lines: tuple[str, float, float], **over: Any) -> list[dict[str, Any]]:
  entry = {
    "id": entry_id,
    "entry_date": day,
    "description": f"Verifikat {entry_id}",
    "voucher_series": "A",
    "voucher_number": 12,
    "source_type": "system",
    "reverses_id": None,
    **over,
  }
  return [{"account_number": a, "debit_amount": d, "credit_amount": c, "journal_entry": entry} for a, d, c in lines]


# The skattekonto row "Moms juni" booked through 1630.
MOMS = entry_lines("je-moms", "2026-07-12", ("2650", 12225, 0), ("1630", 0, 12225))


def picked(day: str, probes: list[BookingCounterLine], lines: list[dict[str, Any]], excluded: set[str] | None = None) -> str | None:
  pick = pick_skattekonto_tax_twin(day, probes, lines, excluded or set())
  return pick.entry["id"] if pick else None


class TestDirectTaxCounterLines:
  def test_keeps_a_tax_account_on_the_cash_legs_other_side(self) -> None:
    assert direct_tax_counter_lines(-12225, DIRECT) == kontering(("2650", 12225))

  def test_is_empty_when_the_kontering_goes_through_the_skattekonto(self) -> None:
    assert direct_tax_counter_lines(-12225, kontering(("1630", 12225), ("1930", -12225))) == []
    assert direct_tax_counter_lines(-500, kontering(("2012", 500), ("2650", 0.01), ("1930", -500.01))) == []

  def test_ignores_a_salary_payout_that_withholds_tax_on_2710(self) -> None:
    assert direct_tax_counter_lines(-42049, kontering(("7210", 55000), ("2710", -12951), ("1930", -42049))) == []

  def test_nets_a_split_per_account_and_keeps_several_tax_accounts(self) -> None:
    agi = kontering(("2710", 6000), ("2710", 6951), ("2731", 17281), ("1930", -30232))
    assert direct_tax_counter_lines(-30232, agi) == kontering(("2710", 12951), ("2731", 17281))

  def test_takes_money_in_the_other_way(self) -> None:
    assert direct_tax_counter_lines(800, kontering(("1930", 800), ("2650", -800))) == kontering(("2650", -800))

  def test_leaves_out_f_skatt_on_2013_and_an_ordinary_cost(self) -> None:
    assert direct_tax_counter_lines(-3000, kontering(("2013", 3000), ("1930", -3000))) == []
    assert direct_tax_counter_lines(-300, kontering(("6200", 300), ("1930", -300))) == []


class TestPickSkattekontoTaxTwin:
  def test_finds_the_skattekonto_verifikat_that_clears_the_same_tax_by_the_same_amount(self) -> None:
    pick = pick_skattekonto_tax_twin("2026-07-10", PROBES, MOMS)
    assert pick is not None
    assert (pick.entry["id"], pick.skattekonto_account) == ("je-moms", "1630")

  def test_needs_the_skattekonto_line(self) -> None:
    bank = entry_lines("je-bank", "2026-07-10", ("2650", 12225, 0), ("1930", 0, 12225), source_type="bank_transaction")
    assert picked("2026-07-10", PROBES, bank) is None

  def test_needs_the_exact_amount_and_side(self) -> None:
    assert picked("2026-07-10", kontering(("2650", 12224)), MOMS) is None
    assert picked("2026-07-10", kontering(("2650", -12225)), MOMS) is None

  def test_skips_a_storno_the_opening_balance_and_the_excluded_verifikat(self) -> None:
    legs = (("2650", 12225, 0), ("1630", 0, 12225))
    assert picked("2026-07-10", PROBES, entry_lines("je-storno", "2026-07-20", *legs, reverses_id="je-x", source_type="storno")) is None
    assert picked("2026-07-10", PROBES, entry_lines("je-ib", "2026-07-01", *legs, source_type="opening_balance")) is None
    assert picked("2026-07-10", PROBES, MOMS, {"je-moms"}) is None

  def test_skips_an_imported_annulment_pair(self) -> None:
    annul = entry_lines("je-annul", "2026-07-12", ("2650", 0, 12225), ("1630", 12225, 0), source_type="import")
    assert picked("2026-07-10", PROBES, [*MOMS, *annul]) is None

  def test_treats_2510_and_2518_as_the_same_f_skatt_whichever_side_was_booked_first(self) -> None:
    on_2510 = entry_lines("je-fskatt", "2026-11-12", ("2510", 1779, 0), ("1630", 0, 1779))
    on_2518 = entry_lines("je-fskatt", "2026-11-12", ("2518", 1779, 0), ("1630", 0, 1779))
    assert picked("2026-11-12", kontering(("2518", 1779)), on_2510) == "je-fskatt"
    assert picked("2026-11-12", kontering(("2510", 1779)), on_2518) == "je-fskatt"
    assert picked("2026-11-12", kontering(("2650", 1779)), on_2510) is None

  def test_picks_the_nearest_date_then_the_lowest_id(self) -> None:
    legs = (("2650", 12225, 0), ("1630", 0, 12225))
    lines = [*entry_lines("je-b", "2026-07-01", *legs), *entry_lines("je-c", "2026-07-12", *legs), *entry_lines("je-a", "2026-07-12", *legs)]
    assert picked("2026-07-11", PROBES, lines) == "je-a"


def test_calendar_month_of_returns_the_first_and_last_day() -> None:
  assert calendar_month_of("2026-02-14") == ("2026-02-01", "2026-02-28")
  assert calendar_month_of("2028-02-01") == ("2028-02-01", "2028-02-29")
  assert calendar_month_of("2026-12-31") == ("2026-12-01", "2026-12-31")
  assert calendar_month_of("nope") is None


def test_the_skattekonto_accounts_are_the_ones_the_skattekonto_may_run_on() -> None:
  assert sorted(SKATTEKONTO_LEDGER_ACCOUNT_SET) == ["1630", "2012"]


@pytest.fixture
def w(session: AsyncSession, company: UUID, user: User) -> World:
  return World(session, company, user)


async def moms(w: World, *, day: date = date(2026, 7, 12), skattekonto: str = "1630", number: int | None = None) -> str:
  return await w.entry([("2650", 12225, 0), (skattekonto, 0, 12225)], entry_date=day, voucher_number=number, description="Moms juni")


def bank_row(lines: list[BookingCounterLine] | None = DIRECT) -> dict[str, Any]:
  return {"id": str(uuid4()), "date": "2026-07-10", "amount": -12225, "currency": "SEK", "cash_account_id": None, "counter_lines": lines}


@pytest.mark.asyncio
class TestDetectSkattekontoTaxDouble:
  async def test_returns_the_skattekonto_verifikat_as_a_candidate_read_over_the_calendar_month_only(self, w: World) -> None:
    # The neighbouring months' verifikat (a fixed monthly amount recurs) never count.
    await moms(w, day=date(2026, 6, 30))
    await moms(w, day=date(2026, 8, 1))
    assert await detect_skattekonto_tax_double(w.session, w.company, bank_row()) is None
    je = await moms(w, number=12)
    candidate = await detect_skattekonto_tax_double(w.session, w.company, bank_row())
    assert candidate == {
      "transaction_id": None,
      "journal_entry_id": je,
      "voucher_label": "A12",
      "entry_date": "2026-07-12",
      "description": "Moms juni",
      "amount": 12225,
      "account_number": None,
      "currency": None,
      "amount_in_currency": None,
      "amount_verified": True,
      "unverified_reason": None,
      "skattekonto": {"tax_account": "2650", "skattekonto_account": "1630"},
    }
    assert is_skattekonto_tax_double(candidate)
    # The door that knows its kontering reaches it through the bank-line halves.
    assert await detect_kontering_booking_duplicate(w.session, w.company, bank_row()) == candidate

  async def test_reads_nothing_for_a_kontering_through_the_skattekonto_or_without_counter_lines(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await moms(w)
    no_queries(monkeypatch, w.session)
    assert await detect_skattekonto_tax_double(w.session, w.company, bank_row(kontering(("1630", 12225), ("1930", -12225)))) is None
    assert await detect_skattekonto_tax_double(w.session, w.company, bank_row(None)) is None

  async def test_stays_silent_when_the_read_fails(self, w: World) -> None:
    await moms(w)
    async with hidden(w.session, "journal_entry_lines"):
      assert await detect_skattekonto_tax_double(w.session, w.company, bank_row()) is None

  async def test_tells_the_agent_to_book_on_the_skattekonto_account_and_keeps_allow_duplicate_as_the_way_past(self, w: World) -> None:
    await moms(w, number=12)
    candidate = await detect_skattekonto_tax_double(w.session, w.company, bank_row())
    assert candidate is not None
    assert skattekonto_tax_double_agent_message(candidate) == (
      "Möjlig dubbelbokförd skatt: verifikat A12 (2026-07-12) bokför redan 12\u00a0225,00 kr på 2650 mot skattekontot (1630) samma månad. "
      + "En betalning till Skatteverket bokförs mot 1630, inte direkt mot 2650: bokför transaktionen mot 1630 i stället. "
      + "Kör om med allow_duplicate=true bara om betalningen verkligen avser en annan skatt."
    )


@pytest.mark.asyncio
class TestIsSkattekontoTaxCandidateFor:
  async def ask(self, w: World, je: str) -> bool:
    return await is_skattekonto_tax_candidate_for(w.session, w.company, "2026-07-10", je)

  async def test_accepts_a_live_skattekonto_verifikat_of_the_month_with_a_tax_line(self, w: World) -> None:
    assert await self.ask(w, await moms(w)) is True

  async def test_refuses_another_month_a_storno_a_reversed_one_one_without_the_skattekonto_and_a_missing_one(self, w: World) -> None:
    assert await self.ask(w, await moms(w, day=date(2026, 8, 12))) is False
    storno, reversed_ = await moms(w), await moms(w)
    async with replica(w.session):
      await w.session.execute(text("UPDATE journal_entries SET reverses_id = :o WHERE id = :id"), {"o": uuid4(), "id": UUID(storno)})
      await w.session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": UUID(reversed_)})
    assert await self.ask(w, storno) is False
    assert await self.ask(w, reversed_) is False
    assert await self.ask(w, await moms(w, skattekonto="1930")) is False
    assert await self.ask(w, str(uuid4())) is False
