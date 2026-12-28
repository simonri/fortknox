"""Port of src/lib/reports/__tests__/vat-settlement-account-drift.test.ts: the moms left on 2650/1650 after Skatteverket charged or paid
it. The reads run on stored verifikat, where Accounted's test answered the RPCs."""

from collections.abc import Sequence
from decimal import Decimal
from itertools import count
from typing import Any

import pytest
from api.parties.collation import sv_numeric_key
from api.reports import vat_settlement_account_drift
from api.reports.vat_close_check import settlement_account_drift_blocker
from api.reports.vat_settlement_account_drift import (
  SettlementAccountAging,
  SettlementEntryRow,
  SettlementFloor,
  SettlementFloors,
  compute_settlement_account_drift,
  settlement_account_drift,
)
from api.tests.parity.conftest import load_parity
from api.tests.reports.conftest import Books
from api.tests.reports.test_vat_settlement import fail_reading
from sqlalchemy.ext.asyncio import AsyncSession

_numbers = count(1)


def row(account: str, day: str, debit: int, credit: int, **extra: Any) -> SettlementEntryRow:
  number = next(_numbers)
  stated: Any = {
    "account_number": account,
    "entry_date": day,
    "debit": Decimal(debit),
    "credit": Decimal(credit),
    "journal_entry_id": f"je-{number}",
    "voucher_label": f"A-{number}",
    "opening_balance": False,
    "cancelled": False,
    **extra,
  }
  return stated


def label_number(label: str) -> int:
  """The order of row()'s labels, all of series A."""
  return int(label.removeprefix("A-"))


def credit(account: str, day: str, amount: int, **extra: Any) -> SettlementEntryRow:
  return row(account, day, 0, amount, **extra)


def debit(account: str, day: str, amount: int, **extra: Any) -> SettlementEntryRow:
  return row(account, day, amount, 0, **extra)


def opening_balance(account: str, day: str, amount: int) -> tuple[SettlementEntryRow, SettlementFloor]:
  """An ingående balans verifikat and the floor it gives its account."""
  ib = (credit if account == "2650" else debit)(account, day, amount, opening_balance=True)
  return ib, SettlementFloor(day, [ib["journal_entry_id"]])


def payable(rows: Sequence[SettlementEntryRow], as_of: str, cutover: str | None = None, floors: SettlementFloors | None = None) -> SettlementAccountAging:
  return settlement_account_drift(rows, as_of, cutover, label_number, floors)["payable"]


def receivable(rows: Sequence[SettlementEntryRow], as_of: str, floors: SettlementFloors | None = None) -> SettlementAccountAging:
  return settlement_account_drift(rows, as_of, None, label_number, floors)["receivable"]


def figures(account: SettlementAccountAging, *names: str) -> tuple[Any, ...]:
  read: Any = account
  return tuple(read[name] for name in names)


def counted(account: SettlementAccountAging) -> list[tuple[str, Decimal]]:
  return [(e["entry_date"], e["counted"]) for e in account["entries"]]


def aging(**overrides: Any) -> SettlementAccountAging:
  stated: Any = {
    "account_number": "2650",
    "balance": Decimal(0),
    "counted_from": None,
    "window_start": "2026-05-30",
    "recent": Decimal(0),
    "older": Decimal(0),
    "inherited": Decimal(0),
    "drift": Decimal(0),
    "entries": [],
    "unattributed": Decimal(0),
    **overrides,
  }
  return stated


OCTOBER, NOVEMBER = "2026-10-26", "2026-11-16"


class TestSettlementAccountDrift:
  def test_a_quarterly_filer_that_books_every_charge_is_clean_and_a_period_not_yet_charged_recent(self) -> None:
    rows = [
      credit("2650", "2026-03-31", 10_000),  # Q1 momsredovisning
      debit("2650", "2026-05-12", 10_000),  # Skatteverket's charge, booked
      credit("2650", "2026-06-30", 12_000),  # Q2, due 12 August
    ]
    # 26 October: Q2 lies 118 days back, inside the window even if not yet booked as charged.
    assert (payable(rows, OCTOBER)["drift"], receivable(rows, OCTOBER)["drift"]) == (0, 0)
    # 1 December: Q2's charge was due long ago and is still not booked.
    assert payable(rows, "2026-12-01")["drift"] == 12_000

  def test_adds_up_every_period_whose_charge_was_never_booked(self) -> None:
    rows = [credit("2650", "2025-03-31", 8_000), credit("2650", "2025-06-30", 9_000), credit("2650", "2025-09-30", 7_000)]
    assert payable(rows, OCTOBER)["drift"] == 24_000

  def test_takes_the_balance_oldest_first_one_payment_for_two_periods_clears_both(self) -> None:
    rows = [credit("2650", "2025-12-31", 10_000), credit("2650", "2026-03-31", 12_000), debit("2650", "2026-05-12", 22_000)]
    assert payable(rows, OCTOBER)["drift"] == 0

  def test_never_flags_a_company_that_clears_the_momsredovisning_on_the_charge_day(self) -> None:
    assert payable([credit("2650", "2025-08-12", 15_000), debit("2650", "2025-08-12", 15_000)], OCTOBER)["drift"] == 0

  def test_nets_a_verifikat_that_moves_the_period_onto_the_account_and_pays_it(self) -> None:
    # Inside the window: nothing came onto the account, so it hides none of the older moms.
    rows = [credit("2650", "2026-01-31", 5_000), row("2650", "2026-09-30", 9_000, 9_000)]
    assert figures(payable(rows, OCTOBER), "balance", "recent", "drift") == (5_000, 0, 5_000)

  def test_flags_a_refund_that_was_never_booked_as_paid_out(self) -> None:
    rows = [debit("1650", "2025-12-31", 4_300)]
    assert (payable(rows, OCTOBER)["drift"], receivable(rows, OCTOBER)["drift"]) == (0, 4_300)

  def test_reports_what_was_already_stale_at_the_last_imported_verifikat_apart(self) -> None:
    old = credit("2650", "2018-09-01", 50_000)  # opening balance in the old system, never cleared
    since = credit("2650", "2026-03-31", 10_000)  # after the move: Q1, never charged
    assert figures(payable([old, since], OCTOBER, "2025-12-31"), "drift", "inherited") == (10_000, 50_000)
    assert figures(payable([old], OCTOBER, "2025-12-31"), "drift", "inherited") == (0, 50_000)


class TestTheBalanceIsTheHuvudboksCountedFromTheIngaendeBalans:
  def test_counts_a_year_the_ingaende_balans_restates_once(self) -> None:
    """crm#1924: last year left 1 000 kr to get back on 1650, rolled into this year's IB. This year: 400 more in April, 950 paid out in
    May, and a refund in September still inside the window."""
    ib, floor = opening_balance("1650", "2026-01-01", 1_000)
    rows = [debit("1650", "2025-11-30", 1_000), ib, debit("1650", "2026-04-30", 400), credit("1650", "2026-05-20", 950), debit("1650", "2026-09-30", 200)]
    account = receivable(rows, NOVEMBER, SettlementFloors(as_of={"1650": floor}))
    # Huvudboken: IB 1 000 + 400 - 950 + 200 = 650, of which 200 is recent.
    assert figures(account, "balance", "counted_from", "recent", "older", "drift") == (650, "2026-01-01", 200, 450, 450)
    # April's 400, then 50 of what the ingående balans carried in.
    assert [(e["entry_date"], e["counted"], e["opening_balance"]) for e in account["entries"]] == [("2026-04-30", 400, False), ("2026-01-01", 50, True)]
    # Without the floor every posting is summed and last year counts twice: more than the account holds.
    assert receivable(rows, NOVEMBER)["drift"] == 1_450

  def test_is_the_same_on_every_date_an_ingaende_balans_lies_behind(self) -> None:
    """Q4 moved onto 2650 on 31 December, carried by the IB, charged and booked in February: a paid year never comes back."""
    ib, floor = opening_balance("2650", "2026-01-01", 10_000)
    rows = [credit("2650", "2025-12-31", 10_000), ib, debit("2650", "2026-02-12", 10_000)]
    floors = SettlementFloors(as_of={"2650": floor})
    assert [payable(rows, day, None, floors)["drift"] for day in ("2026-02-01", "2026-03-01", "2026-06-15", NOVEMBER)] == [0, 0, 0, 0]
    # Summed over all history the IB's 10 000 stood there again from its 150th day.
    assert payable(rows, NOVEMBER)["drift"] == 10_000

  def test_lets_the_verifikat_before_an_ingaende_balans_say_how_old_it_is(self) -> None:
    # 6 000 from March was never charged; Q4 (9 000) is not due yet. The IB carries both.
    ib, floor = opening_balance("2650", "2026-01-01", 15_000)
    march = credit("2650", "2025-03-31", 6_000)
    account = payable([march, credit("2650", "2025-12-31", 9_000), ib], "2026-02-01", None, SettlementFloors(as_of={"2650": floor}))
    assert figures(account, "balance", "recent", "drift", "unattributed") == (15_000, 9_000, 6_000, 0)
    assert account["entries"] == [
      {
        "journal_entry_id": march["journal_entry_id"],
        "voucher_label": march["voucher_label"],
        "entry_date": "2025-03-31",
        "amount": 6_000,
        "counted": 6_000,
        "opening_balance": False,
      }
    ]

  def test_counts_an_ingaende_balans_with_nothing_before_it_as_moved_on_at_its_date(self) -> None:
    """A migrated balance is not drift."""
    ib, floor = opening_balance("2650", "2026-01-01", 8_000)
    floors = SettlementFloors(as_of={"2650": floor})
    assert figures(payable([ib], "2026-03-01", None, floors), "balance", "recent", "drift") == (8_000, 8_000, 0)
    # Still there 150 days on: now it is older moms, named as the ingående balans.
    later = payable([ib], NOVEMBER, None, floors)
    assert later["drift"] == 8_000
    assert [(e["opening_balance"], e["entry_date"], e["counted"]) for e in later["entries"]] == [(True, "2026-01-01", 8_000)]

  def test_takes_what_was_stale_at_the_last_import_from_the_ingaende_balans_that_stood_then(self) -> None:
    # Imported year 2025: its IB carries 50 000 the old system never cleared, rolled into 2026, where Q1 was never charged.
    imported, imported_floor = opening_balance("2650", "2025-01-01", 50_000)
    rolled, rolled_floor = opening_balance("2650", "2026-01-01", 50_000)
    floors = SettlementFloors(as_of={"2650": rolled_floor}, cutover={"2650": imported_floor})
    account = payable([imported, rolled, credit("2650", "2026-03-31", 10_000)], OCTOBER, "2025-12-31", floors)
    assert figures(account, "balance", "older", "inherited", "drift") == (60_000, 60_000, 50_000, 10_000)


class TestTheVerifikatTheDriftComesFrom:
  def test_names_the_latest_verifikat_before_the_window_as_far_back_as_the_amount_reaches(self) -> None:
    rows = [
      credit("2650", "2026-01-31", 3_000),
      credit("2650", "2026-02-28", 4_000),
      debit("2650", "2026-03-12", 3_000),  # January's charge, booked
      credit("2650", "2026-03-31", 5_000),
      credit("2650", "2026-09-30", 2_000),  # inside the window
    ]
    account = payable(rows, OCTOBER)
    assert figures(account, "balance", "recent", "drift", "unattributed") == (11_000, 2_000, 9_000, 0)
    assert [(e["entry_date"], e["amount"], e["counted"]) for e in account["entries"]] == [("2026-03-31", 5_000, 5_000), ("2026-02-28", 4_000, 4_000)]

  def test_takes_only_part_of_the_oldest_verifikat_it_reaches(self) -> None:
    rows = [credit("2650", "2026-01-31", 3_000), credit("2650", "2026-02-28", 4_000), debit("2650", "2026-03-12", 2_000)]
    entries = payable(rows, OCTOBER)["entries"]
    assert [(e["entry_date"], e["amount"], e["counted"]) for e in entries] == [("2026-02-28", 4_000, 4_000), ("2026-01-31", 3_000, 1_000)]

  def test_never_names_a_stornerad_verifikat_or_a_storno(self) -> None:
    rows = [credit("2650", "2026-01-31", 3_000), credit("2650", "2026-02-28", 4_000, cancelled=True), debit("2650", "2026-03-02", 4_000, cancelled=True)]
    account = payable(rows, OCTOBER)
    assert (account["drift"], [e["entry_date"] for e in account["entries"]]) == (3_000, ["2026-01-31"])

  def test_stops_at_an_ingaende_balans(self) -> None:
    ib, floor = opening_balance("2650", "2026-01-01", 5_000)
    rows = [credit("2650", "2025-06-30", 5_000), ib, credit("2650", "2026-02-28", 1_000)]
    account = payable(rows, OCTOBER, None, SettlementFloors(as_of={"2650": floor}))
    assert figures(account, "balance", "drift", "unattributed") == (6_000, 6_000, 0)
    assert [(e["entry_date"], e["counted"], e["opening_balance"]) for e in account["entries"]] == [("2026-02-28", 1_000, False), ("2026-01-01", 5_000, True)]
    # Also when the balance is not counted from it.
    unfloored = payable(rows, OCTOBER)
    assert (counted(unfloored), unfloored["unattributed"]) == ([("2026-02-28", 1_000), ("2026-01-01", 5_000)], 5_000)

  def test_never_looks_for_sources_before_the_ingaende_balans_the_balance_is_counted_from(self) -> None:
    # The account stood the other way at the year start, and the one verifikat since then is stornerad with a storno dated after
    # as_of: nothing of this year can be named, and last year's verifikat are not this balance.
    ib = debit("2650", "2026-01-01", 500, opening_balance=True)
    rows = [credit("2650", "2025-06-30", 4_000), ib, credit("2650", "2026-02-28", 3_000, cancelled=True)]
    floors = SettlementFloors(as_of={"2650": SettlementFloor("2026-01-01", [ib["journal_entry_id"]])})
    assert figures(payable(rows, OCTOBER, None, floors), "balance", "drift", "entries", "unattributed") == (2_500, 2_500, [], 2_500)

  def test_says_what_no_verifikat_accounts_for(self) -> None:
    """The ingående balans holds more than the verifikat before it moved on."""
    ib, floor = opening_balance("2650", "2026-01-01", 7_000)
    drift = settlement_account_drift([credit("2650", "2025-03-31", 5_000), ib], "2026-02-01", None, label_number, SettlementFloors(as_of={"2650": floor}))
    assert figures(drift["payable"], "balance", "drift", "unattributed") == (7_000, 7_000, 2_000)
    assert counted(drift["payable"]) == [("2025-03-31", 5_000)]
    blocker = settlement_account_drift_blocker(drift)
    assert blocker is not None
    assert "2\xa0000\xa0kr som inget verifikat på kontot förklarar" in blocker["message"]


class TestSettlementAccountDriftBlocker:
  def blocker(self, amount: int) -> Any:
    owed = {name: Decimal(amount) for name in ("balance", "older", "drift")}
    return settlement_account_drift_blocker({"as_of": OCTOBER, "payable": aging(**owed), "receivable": aging(account_number="1650")})

  def test_stays_quiet_below_100_kr(self) -> None:
    """Öre rounding on 2650 is not a finding."""
    assert self.blocker(99) is None

  def test_names_the_amount_the_account_and_the_fix_as_a_medium_finding(self) -> None:
    found = self.blocker(53_775)
    assert (found["kind"], found["severity"], found["count"]) == ("earlier_vat_on_settlement_account", "medium", 1)
    assert "53\xa0775" in found["message"]
    assert "2650" in found["message"]
    assert "Skattekonto" in found["hint"]

  def test_says_which_day_it_describes_the_balance_and_the_verifikat_it_comes_from(self) -> None:
    april = debit("1650", "2026-04-30", 520)
    rows = [debit("1650", "2026-03-31", 300), april, credit("1650", "2026-05-20", 300), debit("1650", "2026-09-30", 190), credit("1650", "2026-10-20", 190)]
    found: Any = settlement_account_drift_blocker(settlement_account_drift(rows, NOVEMBER, None, label_number))
    # Balance 520 with 190 moved on inside the window: 330 is older, part of the 520 the huvudbok shows.
    assert found["as_of"] == NOVEMBER
    assert "per 2026-11-16, oavsett vilken period kontrollen gäller" in found["message"]
    assert "330\xa0kr av saldot 520\xa0kr på 1650" in found["message"]
    assert f"{april['voucher_label']} 2026-04-30: 330\xa0kr av 520\xa0kr" in found["message"]
    assert "aldrig ett eget belopp att boka bort" in found["hint"]
    [account] = found["settlement_accounts"]
    named = ("account_number", "balance", "recent", "older", "drift", "window_start", "entry_count")
    assert figures(account, *named) == ("1650", 520, 190, 330, 330, "2026-06-20", 1)
    [source] = account["entries"]
    assert (source["journal_entry_id"], source["entry_date"], source["amount"], source["counted"]) == (april["journal_entry_id"], "2026-04-30", 520, 330)

  def test_names_five_verifikat_in_the_sentence_and_every_one_in_settlement_accounts(self) -> None:
    rows = [credit("2650", f"2025-0{month}-28", 1_000) for month in range(1, 9)]
    found: Any = settlement_account_drift_blocker(settlement_account_drift(rows, OCTOBER, None, label_number))
    assert "3 verifikat till" in found["message"]
    assert (found["settlement_accounts"][0]["entry_count"], len(found["settlement_accounts"][0]["entries"])) == (8, 8)


@pytest.mark.asyncio
class TestComputeSettlementAccountDrift:
  async def test_reads_every_verifikat_and_floors_each_account_at_its_ingaende_balans(self, books: Books, accounted_sql: None) -> None:
    await books.verifikat("2025-11-30", ("1650", 1000, 0), ("2999", 0, 1000))
    await books.verifikat("2026-01-01", ("1650", 1000, 0), ("2999", 0, 1000), source_type="opening_balance")
    april = await books.verifikat("2026-04-30", ("1650", 400, 0), ("1650", 60, 0), ("2999", 0, 460))
    await books.verifikat("2026-05-20", ("1650", 0, 1000), ("2999", 1000, 0))
    await books.verifikat("2026-04-30", ("1650", 0, 7000), ("2999", 7000, 0), status="draft", voucher_number=0)
    await books.verifikat("2026-11-17", ("1650", 0, 460), ("2999", 460, 0))
    drift = await compute_settlement_account_drift(books.session, books.company_id, NOVEMBER)
    # IB 1 000 + 460 - 1 000: the huvudbok balance, not the 1 460 all history sums to.
    assert figures(drift["receivable"], "balance", "counted_from", "drift") == (460, "2026-01-01", 460)
    source = {"journal_entry_id": april, "voucher_label": "A-3", "entry_date": "2026-04-30"}
    assert drift["receivable"]["entries"] == [{**source, "amount": 460, "counted": 460, "opening_balance": False}]
    assert figures(drift["payable"], "balance", "counted_from", "drift") == (0, None, 0)

  async def test_asks_for_the_floor_at_the_last_import_only_when_an_ingaende_balans_lies_after_it(
    self, books: Books, accounted_sql: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books.verifikat("2025-01-01", ("2650", 0, 50_000), ("2999", 50_000, 0), source_type="opening_balance")
    await books.verifikat("2025-12-31", ("1510", 10, 0), ("2999", 0, 10), source_type="import")
    await books.verifikat("2026-01-01", ("2650", 0, 50_000), ("2999", 50_000, 0), source_type="opening_balance")
    await books.verifikat("2026-03-31", ("2650", 0, 10_000), ("2999", 10_000, 0))
    find, asked = vat_settlement_account_drift.find_opening_balance_floor, []

    async def floor(session: Any, company_id: Any, account: str, day: str) -> Any:
      asked.append((account, day))
      return await find(session, company_id, account, day)

    monkeypatch.setattr(vat_settlement_account_drift, "find_opening_balance_floor", floor)
    drift = await compute_settlement_account_drift(books.session, books.company_id, OCTOBER)
    assert figures(drift["payable"], "balance", "inherited", "drift") == (60_000, 50_000, 10_000)
    # Both accounts on as_of; on the cutover only 2650, whose IB is newer than the import.
    assert asked == [("2650", OCTOBER), ("1650", OCTOBER), ("2650", "2025-12-31")]

  async def test_marks_a_stornerad_verifikat_and_its_storno_so_neither_is_named(self, books: Books, accounted_sql: None) -> None:
    january = await books.verifikat("2026-01-31", ("2650", 0, 3000), ("2999", 3000, 0))
    reversed_ = await books.verifikat("2026-02-28", ("2650", 0, 4000), ("2999", 4000, 0), status="reversed")
    await books.verifikat("2026-03-02", ("2650", 4000, 0), ("2999", 0, 4000), reverses_id=reversed_)
    account = (await compute_settlement_account_drift(books.session, books.company_id, OCTOBER))["payable"]
    assert (account["drift"], [e["journal_entry_id"] for e in account["entries"]]) == (3000, [january])

  @pytest.mark.parametrize(("lower", "higher"), [("2", "10"), ("A2", "A10"), ("Å", "Ä")])
  async def test_walks_one_days_verifikat_by_label_as_the_swedish_collation_reads_it(self, books: Books, accounted_sql: None, lower: str, higher: str) -> None:
    """Not in the original suite: a SIE import keeps the file's own series, digits and Swedish letters included."""
    await books.verifikat("2025-12-31", ("2650", 0, 4000), ("2999", 4000, 0), voucher_series=lower, voucher_number=7)
    await books.verifikat("2025-12-31", ("2650", 0, 5000), ("2999", 5000, 0), voucher_series=higher, voucher_number=5)
    await books.verifikat("2026-02-12", ("2650", 3000, 0), ("2999", 0, 3000))
    account = (await compute_settlement_account_drift(books.session, books.company_id, OCTOBER))["payable"]
    assert [(e["voucher_label"], e["counted"]) for e in account["entries"]] == [(f"{higher}-5", 5000), (f"{lower}-7", 1000)]

  async def test_orders_voucher_labels_as_node_does(self, session: AsyncSession) -> None:
    (order,) = load_parity("reports/voucher_label_order.expected.json.gz").cases
    label_key = await sv_numeric_key(order.args[0], session)
    ranks = [{label_key(label) for label in equal} for equal in order.result]
    assert ranks == [{rank} for rank in range(1, len(ranks) + 1)]

  @pytest.mark.parametrize("read", ["journal_entry_lines", "source_type = 'import'"])
  async def test_throws_when_the_verifikat_cannot_be_read(self, books: Books, accounted_sql: None, monkeypatch: pytest.MonkeyPatch, read: str) -> None:
    """So the close check leaves the finding out instead of guessing."""
    fail_reading(monkeypatch, books, read)
    with pytest.raises(Exception, match="boom"):
      await compute_settlement_account_drift(books.session, books.company_id, OCTOBER)
