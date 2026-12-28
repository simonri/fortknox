"""Port of src/lib/reports/__tests__/kassaflodesanalys-statement.test.ts (13 cases): the K3 chapter 7 statement over real verifikat
where the TS had an in-memory ledger. Amounts invented."""

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

import pytest
from api.money import from_double, round_ore_double
from api.reports.kassaflodesanalys import generate_kassaflodesanalys_with_statement
from api.reports.kassaflodesanalys_layout import KASSAFLODESANALYS_LAYOUT
from api.tests.reports.cash_flow_books import Line, open_with, pair, post_all, prng
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

SECTIONS = {
  "kassaflode_fore_rorelsekapital": (
    "rorelseresultat",
    "justeringar_ej_kassaflode",
    "erhallen_utdelning",
    "erhallen_ranta",
    "erlagd_ranta",
    "ovriga_finansiella_poster",
    "betald_inkomstskatt",
    "koncernbidrag",
  ),
  "kassaflode_lopande": (
    "kassaflode_fore_rorelsekapital",
    "forandring_varulager",
    "forandring_rorelsefordringar",
    "forandring_rorelseskulder",
    "ovriga_poster",
  ),
  "kassaflode_investering": (
    "investering_immateriella",
    "forsaljning_immateriella",
    "investering_materiella",
    "forsaljning_materiella",
    "investering_finansiella",
    "forsaljning_finansiella",
    "forandring_kortfristiga_placeringar",
    "forandring_sparrade_bankmedel",
  ),
  "kassaflode_finansiering": (
    "upptagna_lan",
    "amortering_lan",
    "forandring_checkrakningskredit",
    "nyemission",
    "erhallna_aktieagartillskott",
    "utbetald_utdelning",
  ),
  "arets_kassaflode": ("kassaflode_lopande", "kassaflode_investering", "kassaflode_finansiering"),
  "likvida_medel_ub": ("likvida_medel_ib", "arets_kassaflode", "kursdifferens_likvida_medel"),
}


async def statement(books: Books, *entries: Sequence[Line], opening: Sequence[Line] = (), **options: Any) -> dict[str, Any]:
  """The 2026 statement over `entries` and the balances carried in."""
  for entry in (*entries, opening):
    assert sum(Decimal(str(debit)) - Decimal(str(credit)) for _, debit, credit in entry) == 0
  await open_with(books, *opening)
  for entry in entries:
    await books.verifikat("2026-06-15", *entry)
  return await generate(books, **options)


async def generate(books: Books, period_id: Any = None, **options: Any) -> dict[str, Any]:
  found = await generate_kassaflodesanalys_with_statement(books.session, books.company_id, period_id or books.period_id, **options)
  return found["statement"]


def assert_consistent(year: Mapping[str, Any]) -> None:
  """Every line, subtotal and total adds up, and the year ties to likvida medel."""
  a = year["amounts"]
  for total, lines in SECTIONS.items():
    assert a[total] == sum(a[line] for line in lines), total
  assert a["justeringar_ej_kassaflode"] == sum(year["justeringar"].values())
  assert (year["reconciliation"]["mismatch_amount"], year["reconciliation"]["is_reconciled"]) == (0, True)
  assert (year["likvida_medel"]["ib"]["total"], year["likvida_medel"]["ub"]["total"]) == (a["likvida_medel_ib"], a["likvida_medel_ub"])
  # Gross lines carry their sign.
  assert all(a[line] <= 0 for line in ("investering_immateriella", "investering_materiella", "investering_finansiella", "amortering_lan"))
  assert all(a[line] >= 0 for line in ("forsaljning_immateriella", "forsaljning_materiella", "forsaljning_finansiella", "upptagna_lan"))


def lines_of(year: Mapping[str, Any], *keys: str) -> dict[str, Any]:
  return {key: year["amounts"][key] for key in keys}


async def test_lays_out_every_amount_key_once_in_sections(books: Books) -> None:
  keys = [row.key for row in KASSAFLODESANALYS_LAYOUT]
  assert len(set(keys)) == len(keys)
  assert set(keys) == set((await statement(books))["current"]["amounts"])
  sections = [row.section for row in KASSAFLODESANALYS_LAYOUT]
  # In statement order, never interleaved.
  assert sections == sorted(sections, key=("lopande", "investering", "finansiering", "likvida_medel").index)
  assert not any(re.search("[\u2013\u2014]", row.label) for row in KASSAFLODESANALYS_LAYOUT)


async def test_interest_and_dividends_are_cash_adjusted_for_accruals(books: Books) -> None:
  """7.14-7.15."""
  current = (
    await statement(
      books,
      pair("1930", "3001", 50_000),
      pair("1930", "8311", 700),  # bank interest received
      pair("1930", "1760", 300),  # last year's accrued interest received
      pair("1760", "8313", 400),  # this year's accrued, not yet received
      pair("8410", "1930", 4_000),  # loan interest paid
      pair("2960", "1930", 1_000),  # last year's accrued interest paid
      pair("8410", "2960", 1_500),  # this year's accrued, not yet paid
      pair("1930", "8012", 2_000),  # dividend from a subsidiary
      opening=(("1930", 100_000, 0), ("1760", 300, 0), ("2960", 0, 1_000), ("2091", 0, 99_300)),
    )
  )["current"]
  assert_consistent(current)
  assert lines_of(current, "rorelseresultat", "erhallen_ranta", "erlagd_ranta", "erhallen_utdelning", "kassaflode_lopande", "arets_kassaflode") == {
    "rorelseresultat": 50_000,
    "erhallen_ranta": 1_000,  # 700 + 300 received; the 400 accrual is not cash
    "erlagd_ranta": -5_000,  # 4 000 + 1 000 paid; the 1 500 accrual is not cash
    "erhallen_utdelning": 2_000,
    "kassaflode_lopande": 48_000,
    "arets_kassaflode": 48_000,
  }


async def test_paid_dividends_are_financing_and_income_tax_a_line_of_its_own(books: Books) -> None:
  """7.16, 7.17 and 7.20."""
  current = (
    await statement(
      books,
      pair("2098", "2898", 100_000),  # dividend decided
      pair("2898", "1930", 100_000),  # and paid
      pair("2512", "1930", 30_000),  # last year's income tax paid
      pair("8910", "2512", 12_000),  # this year's provision, unpaid
      pair("1930", "3001", 60_000),
      opening=(("1930", 500_000, 0), ("2098", 0, 200_000), ("2512", 0, 30_000), ("2091", 0, 270_000)),
    )
  )["current"]
  assert_consistent(current)
  assert lines_of(current, "utbetald_utdelning", "betald_inkomstskatt", "kassaflode_lopande") == {
    "utbetald_utdelning": -100_000,
    "betald_inkomstskatt": -30_000,
    "kassaflode_lopande": 30_000,
  }
  assert current["total_tax_payments"] == -30_000


async def test_borrowing_and_amortisation_are_gross_not_the_net_change(books: Books) -> None:
  """7.11."""
  current = (
    await statement(
      books,
      pair("1930", "2350", 300_000),  # new loan
      pair("2350", "1930", 100_000),  # amortisation
      pair("2350", "2417", 50_000),  # current portion reclassified: no flow
      pair("1930", "2480", 20_000),  # checkräkningskredit drawn: netted (7.12)
      opening=(("1930", 50_000, 0), ("2350", 0, 400_000), ("1110", 400_000, 0), ("2091", 0, 50_000)),
    )
  )["current"]
  assert_consistent(current)
  assert lines_of(current, "upptagna_lan", "amortering_lan", "forandring_checkrakningskredit", "kassaflode_finansiering") == {
    "upptagna_lan": 300_000,
    "amortering_lan": -100_000,
    "forandring_checkrakningskredit": 20_000,
    "kassaflode_finansiering": 220_000,
  }


async def test_a_reversed_borrowing_is_netted_with_its_storno(books: Books) -> None:
  borrowed = await books.verifikat("2026-03-01", *pair("1930", "2350", 300_000), status="reversed")
  await books.verifikat("2026-03-02", *pair("2350", "1930", 300_000), source_type="storno", reverses_id=borrowed)
  current = (await statement(books, pair("1930", "2350", 100_000), pair("2350", "1930", 40_000), opening=(("1930", 100_000, 0), ("2091", 0, 100_000))))[
    "current"
  ]
  assert_consistent(current)
  assert lines_of(current, "upptagna_lan", "amortering_lan") == {"upptagna_lan": 100_000, "amortering_lan": -40_000}


async def test_acquisitions_and_disposals_are_gross_per_kind(books: Books) -> None:
  current = (
    await statement(
      books,
      pair("1010", "1930", 20_000),  # balanserade utgifter acquired
      pair("1220", "1930", 50_000),  # new inventarier
      # Sold for 25 000: cost 30 000 less accumulated 10 000 is a book value of 20 000, so a gain of 5 000.
      (("1930", 25_000, 0), ("1229", 10_000, 0), ("1220", 0, 30_000), ("3973", 0, 5_000)),
      pair("7832", "1229", 8_000),  # depreciation
      pair("7811", "1019", 2_000),
      (("1930", 45_000, 0), ("1310", 0, 40_000), ("8020", 0, 5_000)),  # subsidiary shares sold
      pair("1380", "1930", 15_000),  # loan to another company
      opening=(("1220", 80_000, 0), ("1229", 0, 30_000), ("1930", 200_000, 0), ("1310", 40_000, 0), ("2091", 0, 290_000)),
    )
  )["current"]
  assert_consistent(current)
  expected = {
    "investering_immateriella": -20_000,
    "forsaljning_immateriella": 0,
    "investering_materiella": -50_000,
    "forsaljning_materiella": 25_000,
    "investering_finansiella": -15_000,
    "forsaljning_finansiella": 45_000,
    "rorelseresultat": -5_000,  # the resultaträkning's: the gain is in it, then reversed
  }
  assert lines_of(current, *expected) == expected
  assert (current["justeringar"]["avskrivningar_nedskrivningar"], current["justeringar"]["realisationsresultat"]) == (10_000, -5_000)


async def test_the_exchange_difference_on_likvida_medel_is_outside_the_categories(books: Books) -> None:
  """7.13."""
  current = (
    await statement(
      books,
      pair("1980", "8331", 3_000),  # currency account revalued at balansdagen
      (("1930", 20_500, 0), ("1980", 0, 20_000), ("3960", 0, 500)),  # currency exchanged at a gain
      pair("1930", "3001", 10_000),
      opening=(("1980", 100_000, 0), ("1930", 50_000, 0), ("2091", 0, 150_000)),
    )
  )["current"]
  assert_consistent(current)
  assert lines_of(current, "kursdifferens_likvida_medel", "rorelseresultat", "forandring_rorelsefordringar", "arets_kassaflode") == {
    "kursdifferens_likvida_medel": 3_500,
    "rorelseresultat": 10_500,
    "forandring_rorelsefordringar": 0,
    "arets_kassaflode": 10_000,
  }
  assert current["justeringar"]["orealiserade_kursdifferenser"] == -500


async def test_a_revalued_receivable_stays_in_working_capital(books: Books) -> None:
  current = (
    await statement(
      books,
      pair("1510", "3960", 400),
      (("1930", 10_400, 0), ("1510", 0, 10_400)),
      opening=(("1510", 10_000, 0), ("1930", 5_000, 0), ("2091", 0, 15_000)),
    )
  )["current"]
  assert_consistent(current)
  assert lines_of(current, "kursdifferens_likvida_medel", "kassaflode_lopande") == {"kursdifferens_likvida_medel": 0, "kassaflode_lopande": 10_400}


@pytest.mark.parametrize("year", [2026, 2025])
async def test_sparrade_bankmedel_are_left_out_and_a_koncernkonto_counts_from_2026(books: Books, year: int) -> None:
  """7.4."""
  period = books.period_id if year == 2026 else await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
  before = await books.insert("fiscal_periods", name="before", period_start=f"{year - 1}-01-01", period_end=f"{year - 1}-12-31")
  await books.verifikat(f"{year - 1}-06-01", ("1930", 100_000, 0), ("1960", 40_000, 0), ("2091", 0, 140_000), fiscal_period_id=before)
  for entry in (pair("1974", "1930", 25_000), pair("1960", "1930", 10_000)):
    await books.verifikat(f"{year}-06-15", *entry, fiscal_period_id=period)
  current = (await generate(books, period))["current"]
  assert_consistent(current)
  assert current["likvida_medel"]["definition"]["koncernkonto_included"] is (year == 2026)
  assert current["amounts"]["forandring_sparrade_bankmedel"] == -25_000
  if year == 2026:
    assert current["amounts"]["forandring_rorelsefordringar"] == 0
    assert current["likvida_medel"]["ub"] == {"kassamedel": 0, "bank": 65_000, "kortfristiga_placeringar": 0, "koncernkonto": 50_000, "total": 115_000}
  else:
    assert lines_of(current, "likvida_medel_ib", "forandring_rorelsefordringar") == {"likvida_medel_ib": 100_000, "forandring_rorelsefordringar": -10_000}


async def test_an_account_the_caller_adds_is_likvida_medel(books: Books) -> None:
  """A klientmedelskonto (38.16)."""
  current = (
    await statement(
      books,
      pair("1689", "1930", 5_000),
      pair("1689", "3001", 2_000),
      opening=(("1930", 10_000, 0), ("1689", 90_000, 0), ("2091", 0, 100_000)),
      extra_likvida_medel_accounts=["1689"],
    )
  )["current"]
  assert_consistent(current)
  assert lines_of(current, "likvida_medel_ib", "likvida_medel_ub", "forandring_rorelsefordringar") == {
    "likvida_medel_ib": 100_000,
    "likvida_medel_ub": 102_000,
    "forandring_rorelsefordringar": 0,
  }


async def test_the_previous_year_is_the_comparative_column(books: Books) -> None:
  """3.5."""
  first = await books.insert("fiscal_periods", name="2024", period_start="2024-01-01", period_end="2024-12-31")
  previous = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
  await books.verifikat("2024-06-01", *pair("1930", "2091", 10_000), fiscal_period_id=first)
  await books.verifikat("2025-06-01", *pair("1930", "3001", 70_000), fiscal_period_id=previous)
  await books.verifikat("2025-06-02", *pair("5010", "1930", 20_000), fiscal_period_id=previous)
  found = await statement(books, pair("1930", "3001", 30_000), include_previous_year=True)
  assert found["previous_status"] == "included"
  assert_consistent(found["previous"])
  assert found["previous"]["period_start"] == "2025-01-01"
  assert lines_of(found["previous"], "rorelseresultat", "likvida_medel_ub") == {"rorelseresultat": 50_000, "likvida_medel_ub": 60_000}
  assert found["current"]["amounts"]["likvida_medel_ib"] == 60_000


async def test_says_why_there_is_no_comparative_column(books: Books) -> None:
  assert (await generate(books))["previous_status"] == "not_requested"
  assert (await generate(books, include_previous_year=True))["previous_status"] == "no_previous_period"
  # A year holding only its opening balance.
  previous = await books.insert("fiscal_periods", name="2025", period_start="2025-01-01", period_end="2025-12-31")
  entry = await books.verifikat("2025-01-01", *pair("1930", "2091", 10_000), fiscal_period_id=previous, source_type="opening_balance")
  await books.session.execute(text("UPDATE fiscal_periods SET opening_balance_entry_id = :e WHERE id = :p"), {"e": entry, "p": previous})
  found = await generate(books, include_previous_year=True)
  assert (found["previous_status"], found["previous"]) == ("no_activity", None)


POOL = """
  1010 1019 1110 1119 1180 1220 1229 1310 1318 1370 1380 1389 1460 1510 1630 1640 1660 1690 1740 1760 1810 1910 1930 1950 1960 1974
  1980 2081 2091 2093 2098 2099 2126 2220 2240 2330 2350 2417 2440 2480 2510 2512 2611 2641 2841 2862 2898 2960 3001 3960 3973 5010
  6996 7010 7732 7832 7960 7973 8012 8016 8020 8222 8255 8311 8331 8350 8390 8410 8412 8436 8480 8811 8820 8910 8940 8999 9999
""".split()


async def test_adds_up_to_the_change_in_likvida_medel_for_any_balanced_ledger(books: Books) -> None:
  draw = prng(20261026)

  def pick() -> str:
    return POOL[int(draw() * len(POOL))]

  def amount() -> Decimal:
    return max(Decimal("0.01"), from_double(round_ore_double(draw() * 100_000)))

  def balancing(account: str, net: Decimal) -> Line:
    return account, max(-net, Decimal(0)), max(net, Decimal(0))

  def net_of(lines: Sequence[Line]) -> Decimal:
    return sum((debit - credit for _, debit, credit in lines), Decimal(0))

  # Each ledger is a räkenskapsår of its own with an opening balance entry. The TS drew every other one in 2025, before koncernkonto
  # counts: here half of the years start after 2025.
  verifikat: list[tuple[str, str, list[Line]]] = []
  openings: dict[str, int] = {}
  for iteration in range(150):
    year = 2100 + iteration if iteration % 2 == 0 else 1700 + iteration
    period = await books.insert("fiscal_periods", name=str(year), period_start=f"{year}-01-01", period_end=f"{year}-12-31")
    opening: list[Line] = []
    for _ in range(int(draw() * 6)):
      account = pick()
      if re.match("[12]", account):
        opening.append((account, amount(), 0) if draw() < 0.5 else (account, 0, amount()))
    if net := net_of(opening):
      opening.append(balancing("2091", net))
    openings[period] = len(verifikat)
    verifikat.append((period, f"{year}-01-01", opening))
    for _ in range(1 + int(draw() * 20)):
      # The side, the account and the amount are drawn in this order.
      entry: list[Line] = [(pick(), amount(), 0) if draw() < 0.5 else (pick(), 0, amount()) for _ in range(1 + int(draw() * 3))]
      if net := net_of(entry):
        verifikat.append((period, f"{year}-06-15", [*entry, balancing(pick(), net)]))
  ids = await post_all(books, verifikat)
  await books.session.execute(
    text("UPDATE fiscal_periods SET opening_balance_entry_id = :entry WHERE id = :period"),
    [{"period": period, "entry": ids[index]} for period, index in openings.items()],
  )
  for period in openings:
    current = (await generate(books, period))["current"]
    assert_consistent(current)
    assert set(current["unclassified_accounts"]) <= {"9999"}
