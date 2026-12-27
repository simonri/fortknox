"""Ports of src/lib/reports/__tests__/kassaflodesanalys.test.ts and kassaflodesanalys-classification.test.ts, over real verifikat
where the TS planted trial balances or an in-memory ledger."""

import re
from collections.abc import Callable
from decimal import Decimal
from uuid import uuid4

import pytest
from api.money import from_double, js_math_round
from api.tests.reports.cash_flow_books import Line, assert_sections_add_up, cash_flow, pair, post_all, report
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


class TestSections:
  async def test_an_empty_period_is_all_zero(self, books: Books) -> None:
    found = await cash_flow(books)
    assert [found[name]["total"] for name in ("lopande", "investerings", "finansierings")] == [0, 0, 0]
    assert found["total_cash_flow"] == 0
    assert found["reconciliation"] == {
      "opening_cash_1xxx": 0,
      "closing_cash_1xxx": 0,
      "delta_actual": 0,
      "delta_calculated": 0,
      "mismatch_amount": 0,
      "is_reconciled": True,
    }

  async def test_avskrivningar_are_added_back_and_are_no_disposal(self, books: Books) -> None:
    found = await cash_flow(books, pair("7832", "1219", 100_000))
    assert (found["lopande"]["resultat_efter_finansiella_poster"], found["lopande"]["avskrivningar"], found["lopande"]["total"]) == (-100_000, 100_000, 0)
    assert (found["investerings"]["avyttring_anlaggningar"], found["investerings"]["total"]) == (0, 0)
    assert_sections_add_up(found)

  async def test_a_paid_customer_invoice_is_operating_cash(self, books: Books) -> None:
    found = await cash_flow(books, pair("1930", "1510", 50_000), opening=pair("1510", "2091", 50_000))
    assert (found["lopande"]["delta_kortfristiga_fordringar"], found["lopande"]["total"]) == (50_000, 50_000)
    cash = found["reconciliation"]
    assert (cash["opening_cash_1xxx"], cash["closing_cash_1xxx"], cash["delta_actual"]) == (0, 50_000, 50_000)
    assert_sections_add_up(found)

  async def test_a_bought_asset_is_an_investment(self, books: Books) -> None:
    found = await cash_flow(books, pair("1220", "1930", 200_000))
    assert found["investerings"] == {"forvarv_anlaggningar": -200_000, "avyttring_anlaggningar": 0, "kortfristiga_placeringar": 0, "total": -200_000}
    assert found["reconciliation"]["delta_actual"] == -200_000
    assert_sections_add_up(found)

  @pytest.mark.parametrize(
    ("entry", "line", "amount"),
    [
      (pair("1930", "2350", 500_000), "delta_lan", 500_000),
      (pair("1930", "2093", 10_000), "erhallna_aktieagartillskott", 10_000),
      ((("1930", 100_000, 0), ("2081", 0, 25_000), ("2097", 0, 75_000)), "nyemission", 100_000),
    ],
    ids=["a loan", "an aktieägartillskott on 2093 (#716)", "an emission with its premium on 2097"],
  )
  async def test_financing(self, books: Books, entry: tuple[Line, ...], line: str, amount: int) -> None:
    found = await cash_flow(books, entry)
    others = dict.fromkeys(("delta_lan", "utdelningar", "nyemission", "erhallna_aktieagartillskott"), 0)
    assert found["finansierings"] == {**others, line: amount, "total": amount}
    assert found["reconciliation"]["delta_actual"] == amount
    assert_sections_add_up(found)

  async def test_an_account_outside_every_range_is_named_not_dropped(self, books: Books) -> None:
    found = await cash_flow(books, pair("1930", "9999", 10_000))
    assert (found["lopande"]["ovriga_poster"], found["unclassified_accounts"]) == (10_000, ["9999"])
    assert_sections_add_up(found)

  async def test_postings_that_do_not_balance_show_as_a_mismatch(self, books: Books) -> None:
    cash = (await cash_flow(books, (("1930", 10_000, 0),)))["reconciliation"]
    assert (cash["delta_actual"], cash["delta_calculated"], cash["mismatch_amount"], cash["is_reconciled"]) == (10_000, 0, 10_000, False)

  async def test_an_unknown_period_raises(self, books: Books) -> None:
    with pytest.raises(LookupError):
      await report(books, str(uuid4()))

  async def test_the_amounts_are_rounded_to_ore(self, books: Books) -> None:
    found = await cash_flow(books, (("1930", "33.337", 0), ("7832", "33.337", 0)))
    lines = found["lopande"]
    assert (lines["resultat_efter_finansiella_poster"], lines["avskrivningar"]) == (Decimal("-33.34"), Decimal("33.34"))
    assert type(lines["total"]) is Decimal


# One or more accounts from every BAS range the report classifies, and 9999, which no range covers. The unspecified 89xx accounts
# are left out: the tax bridge refuses those by design (test_kassaflodesanalys_tax.py).
POOL = """
  1010 1019 1110 1119 1180 1220 1229 1288 1310 1318 1350 1370 1380 1385 1389 1460 1510 1630 1640 1650 1660 1682 1685 1690
  1710 1790 1810 1890 1910 1930 1950 2013 2081 2086 2091 2092 2093 2097 2098 2099 2126 2153 2220 2240 2330 2350 2393 2417
  2420 2440 2480 2510 2512 2514 2518 2611 2641 2650 2710 2731 2841 2862 2893 2898 2920 2990 3001 3911 3973 4010 5010 6072
  6996 7010 7412 7510 7533 7732 7832 7973 8012 8020 8222 8272 8282 8311 8350 8370 8410 8811 8820 8830 8853 8910 8930 8940
  8999 9999
""".split()


def prng(seed: int) -> Callable[[], float]:
  """The TS test's generator (mulberry32), so the ledgers are the ones it drew."""
  mask = 0xFFFFFFFF

  def draw() -> float:
    nonlocal seed
    seed = (seed + 0x6D2B79F5) & mask
    t = ((seed ^ (seed >> 15)) * (1 | seed)) & mask
    t = ((t + (((t ^ (t >> 7)) * (61 | t)) & mask)) & mask) ^ t
    return (t ^ (t >> 14)) / 4294967296

  return draw


class TestEveryAccountIsClassified:
  async def test_adds_up_to_the_change_in_19xx_for_any_balanced_ledger(self, books: Books) -> None:
    draw = prng(20260928)

    def pick() -> str:
      return POOL[int(draw() * len(POOL))]

    def line(account: str | None = None) -> Line:
      # The side, the account and the amount are drawn in this order.
      debit = draw() < 0.5
      account = account or pick()
      amount = max(Decimal("0.01"), from_double(js_math_round(draw() * 100_000 * 100) / 100))
      return (account, amount, 0) if debit else (account, 0, amount)

    def balancing(account: str, net: Decimal) -> Line:
      return account, max(-net, Decimal(0)), max(net, Decimal(0))

    def net_of(lines: list[Line]) -> Decimal:
      return sum((debit - credit for _, debit, credit in lines), Decimal(0))

    # Each ledger is a räkenskapsår of its own with an opening balance entry, so none carries into the next.
    verifikat: list[tuple[str, str, list[Line]]] = []
    openings: dict[str, int] = {}
    for year in range(1700, 1900):
      period = await books.insert("fiscal_periods", name=str(year), period_start=f"{year}-01-01", period_end=f"{year}-12-31")
      opening = [line(account) for account in (pick() for _ in range(int(draw() * 6))) if re.match("[12]", account)]
      if net := net_of(opening):
        opening.append(balancing("2091", net))
      openings[period] = len(verifikat)
      verifikat.append((period, f"{year}-01-01", opening))
      for _ in range(1 + int(draw() * 20)):
        entry = [line() for _ in range(1 + int(draw() * 3))]
        if net := net_of(entry):
          verifikat.append((period, f"{year}-06-15", [*entry, balancing(pick(), net)]))
    ids = await post_all(books, verifikat)
    await books.session.execute(
      text("UPDATE fiscal_periods SET opening_balance_entry_id = :entry WHERE id = :period"),
      [{"period": period, "entry": ids[index]} for period, index in openings.items()],
    )

    for period in openings:
      found = await report(books, period)
      assert_sections_add_up(found)
      assert found["investerings"]["forvarv_anlaggningar"] <= 0 <= found["investerings"]["avyttring_anlaggningar"]
      assert set(found["unclassified_accounts"]) <= {"9999"}

  async def test_disposals_show_their_proceeds_and_loans_and_a_group_debt_are_repaid(self, books: Books) -> None:
    """Opening: a building and inventarier with accumulated depreciation, a bank loan and its current portion, a debt to a subsidiary."""
    found = await cash_flow(
      books,
      pair("7821", "1119", 20_000),  # Depreciation up to the sale.
      pair("7832", "1229", 5_000),
      # The building sold for 900 000: the gain is the proceeds less the book value of 780 000.
      (("1930", 900_000, 0), ("1119", 220_000, 0), ("1110", 0, 1_000_000), ("3972", 0, 120_000)),
      # Inventarier sold for 10 000 and moms, at a loss against the book value of 25 000.
      (("1930", 12_500, 0), ("1229", 25_000, 0), ("7973", 15_000, 0), ("1220", 0, 50_000), ("2611", 0, 2_500)),
      pair("2611", "1930", 2_500),
      pair("2862", "1930", 60_000),
      pair("2350", "1930", 400_000),
      pair("2417", "1930", 20_000),
      pair("1710", "1930", 9_000),  # Rent paid in advance.
      pair("1660", "8820", 30_000),  # Koncernbidrag, then settled.
      pair("1930", "1660", 30_000),
      pair("1380", "1930", 40_000),  # A loan made, then written down.
      pair("8272", "1389", 40_000),
      pair("1930", "3911", 50_000),
      pair("8410", "1930", 10_000),
      pair("8999", "2099", 110_000),  # A result transfer imported with the year.
      opening=(
        ("1110", 1_000_000, 0),
        ("1119", 0, 200_000),
        ("1220", 50_000, 0),
        ("1229", 0, 20_000),
        ("1930", 100_000, 0),
        ("2350", 0, 400_000),
        ("2417", 0, 20_000),
        ("2862", 0, 60_000),
        ("2091", 0, 450_000),
      ),
    )
    assert_sections_add_up(found)
    assert found["reconciliation"]["delta_actual"] == 451_000
    assert found["lopande"] == {
      "resultat_efter_finansiella_poster": 80_000,
      "avskrivningar": 25_000,
      # The written-down loan is added back; the gain of 120 000 and the loss of 15 000 leave for investering.
      "ovriga_ej_kassaflodesposter": -65_000,
      "delta_kortfristiga_fordringar": -9_000,
      "delta_varulager": 0,
      "delta_kortfristiga_skulder": -60_000,
      "skatt_betald": 0,
      "koncernbidrag": 30_000,
      "ovriga_poster": 0,
      "total": 1_000,
    }
    assert found["investerings"] == {
      "forvarv_anlaggningar": -40_000,
      "avyttring_anlaggningar": 910_000,
      "kortfristiga_placeringar": 0,
      "total": 870_000,
    }
    assert found["finansierings"] == {
      "delta_lan": -420_000,
      "utdelningar": 0,  # 8999 against 2099 is no cash flow.
      "nyemission": 0,
      "erhallna_aktieagartillskott": 0,
      "total": -420_000,
    }
    assert found["unclassified_accounts"] == []

  async def test_a_result_transfer_through_8990_is_equity_as_one_through_8999(self, books: Books) -> None:
    found = await cash_flow(books, pair("1930", "3001", 100_000), pair("8990", "2099", 100_000))
    assert_sections_add_up(found)
    assert (found["lopande"]["resultat_efter_finansiella_poster"], found["lopande"]["skatt_betald"]) == (100_000, 0)
    assert (found["finansierings"]["utdelningar"], found["unclassified_accounts"]) == (0, [])

  async def test_a_loan_receivable_pension_tax_the_owner_account_and_a_recovered_write_down(self, books: Books) -> None:
    found = await cash_flow(
      books,
      pair("1682", "1930", 100_000),  # Kortfristig lånefordran.
      pair("7412", "1930", 20_000),  # Pension premium paid.
      pair("7533", "2514", 4_852),  # Särskild löneskatt accrued, unpaid.
      pair("6570", "2893", 1_000),  # The owner paid a cost privately
      pair("2893", "1930", 5_000),  # and was repaid.
      pair("1389", "8282", 30_000),  # The written-down receivable recovered.
      pair("1930", "1380", 30_000),
      (("1930", 15_000, 0), ("1310", 0, 10_000), ("8020", 0, 5_000)),  # Subsidiary shares sold at a gain.
      pair("5010", "1710", 6_000),  # Prepaid rent used.
      opening=(
        ("1310", 10_000, 0),
        ("1380", 30_000, 0),
        ("1389", 0, 30_000),
        ("1710", 6_000, 0),
        ("1930", 200_000, 0),
        ("2893", 0, 8_000),
        ("2091", 0, 208_000),
      ),
    )
    assert_sections_add_up(found)
    operating = found["lopande"]
    assert found["reconciliation"]["delta_actual"] == -80_000
    assert operating["resultat_efter_finansiella_poster"] == 3_148
    assert operating["ovriga_ej_kassaflodesposter"] == -35_000
    assert operating["delta_kortfristiga_fordringar"] == -94_000
    # 2893 repaid net 4 000; the unpaid 2514 accrual keeps its expense neutral.
    assert operating["delta_kortfristiga_skulder"] == 852
    assert operating["total"] == -125_000
    assert (found["investerings"]["avyttring_anlaggningar"], found["investerings"]["forvarv_anlaggningar"]) == (45_000, 0)
    assert found["finansierings"]["total"] == 0

  async def test_bokslutsdispositioner_provisions_and_deferred_tax_are_no_cash(self, books: Books) -> None:
    found = await cash_flow(
      books,
      pair("1930", "3001", 100_000),
      pair("8811", "2126", 25_000),  # Periodiseringsfond.
      pair("8853", "2153", 10_000),  # Överavskrivningar.
      pair("6990", "2220", 5_000),  # Avsättning för garantier.
      pair("8940", "2240", 2_000),  # Uppskjuten skatt.
    )
    assert_sections_add_up(found)
    operating = found["lopande"]
    assert (operating["resultat_efter_finansiella_poster"], operating["ovriga_ej_kassaflodesposter"], operating["total"]) == (95_000, 5_000, 100_000)
    assert (found["investerings"]["total"], found["finansierings"]["total"]) == (0, 0)

  async def test_loans_the_overdraft_an_emission_and_a_paid_dividend_are_financing(self, books: Books) -> None:
    found = await cash_flow(
      books,
      pair("1930", "2480", 50_000),  # Kontokredit drawn.
      pair("2350", "2841", 30_000),  # The current portion moved,
      pair("2841", "1930", 30_000),  # and repaid.
      pair("1690", "2081", 25_000),  # An emission subscribed,
      pair("1930", "1690", 25_000),  # and paid in.
      pair("2098", "2898", 40_000),  # A dividend decided,
      pair("2898", "1930", 40_000),  # and paid.
    )
    assert_sections_add_up(found)
    assert found["finansierings"] == {"delta_lan": 20_000, "utdelningar": -40_000, "nyemission": 25_000, "erhallna_aktieagartillskott": 0, "total": 5_000}
    assert found["lopande"]["total"] == 0

  async def test_a_dividend_decided_but_unpaid_is_no_cash_flow(self, books: Books) -> None:
    found = await cash_flow(books, pair("2098", "2898", 40_000))
    assert_sections_add_up(found)
    assert (found["finansierings"]["utdelningar"], found["lopande"]["delta_kortfristiga_skulder"]) == (0, 0)

  async def test_a_short_term_placement_with_its_result_is_investing(self, books: Books) -> None:
    found = await cash_flow(books, pair("1810", "1930", 20_000), (("1930", 26_000, 0), ("1810", 0, 20_000), ("8350", 0, 6_000)))
    assert_sections_add_up(found)
    assert (found["investerings"]["kortfristiga_placeringar"], found["lopande"]["total"]) == (6_000, 0)

  async def test_a_finished_project_moved_off_pagaende_is_no_second_acquisition(self, books: Books) -> None:
    found = await cash_flow(
      books,
      pair("1110", "1180", 300_000),
      pair("1180", "1930", 50_000),
      opening=(("1180", 300_000, 0), ("1930", 100_000, 0), ("2091", 0, 400_000)),
    )
    assert_sections_add_up(found)
    assert (found["investerings"]["forvarv_anlaggningar"], found["investerings"]["avyttring_anlaggningar"]) == (-50_000, 0)

  async def test_the_accounts_outside_every_range_are_named_in_order(self, books: Books) -> None:
    found = await cash_flow(books, pair("1930", "9999", 10_000), pair("1930", "2519", 500))
    assert_sections_add_up(found)
    assert (found["lopande"]["ovriga_poster"], found["unclassified_accounts"]) == (10_500, ["2519", "9999"])
