"""Port of src/lib/reports/__tests__/balansrapport.test.ts: a real company and fiscal year, the trial balance replaced as in the TS."""

from collections.abc import Iterable
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from api.money import round_ore
from api.reports import balansrapport, latest_vouchers
from api.reports.balansrapport import generate_balansrapport
from api.tests.reports.conftest import Books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

type Section = dict[str, Any]
_ZERO = Decimal(0)


def tb(account: str, ib: Any = 0, ub: Any = 0, name: str | None = None, **columns: Any) -> dict[str, Any]:
  """A trial balance row by its opening and closing balance: debit when positive, credit when negative."""
  opening, closing = Decimal(str(ib)), Decimal(str(ub))
  return {
    "account_number": account,
    "account_name": name or f"Konto {account}",
    "account_class": int(account[0]),
    "opening_debit": max(opening, _ZERO),
    "opening_credit": max(-opening, _ZERO),
    "period_debit": _ZERO,
    "period_credit": _ZERO,
    "closing_debit": max(closing, _ZERO),
    "closing_credit": max(-closing, _ZERO),
    **columns,
  }


async def report_of(
  books: Books,
  monkeypatch: pytest.MonkeyPatch,
  *rows: dict[str, Any],
  entity_type: str = "aktiebolag",
  year_opening: dict[str, Any] | None = None,
  **window: str,
) -> dict[str, Any]:
  """Without `year_opening` the range starts on the year's first day, so the year's IB is the rows' opening columns."""
  debit, credit = (sum((row[column] for row in rows), _ZERO) for column in ("closing_debit", "closing_credit"))
  opening = {row["account_number"]: {"debit": row["opening_debit"], "credit": row["opening_credit"]} for row in rows}
  balance = {
    "rows": list(rows),
    "totalDebit": debit,
    "totalCredit": credit,
    "isBalanced": debit == credit,
    "yearOpening": opening if year_opening is None else year_opening,
  }
  monkeypatch.setattr(balansrapport, "generate_trial_balance_with_year_opening", AsyncMock(return_value=balance))
  await books.session.execute(text("UPDATE companies SET entity_type = :t WHERE id = :c"), {"t": entity_type, "c": books.company_id})
  return await generate_balansrapport(books.session, books.company_id, books.period_id, **window)


def all_sections(sections: Iterable[Section]) -> list[Section]:
  return [found for section in sections for found in (section, *all_sections(section["sections"]))]


def account_rows(group: dict[str, Any]) -> list[dict[str, Any]]:
  """Every account row of a class, in report order."""
  return [row for section in all_sections(group["sections"]) for row in section["rows"]]


def outline(group: dict[str, Any]) -> list[str]:
  """ "label: accounts" per section, nested headings as "heading > section"."""

  def walk(sections: Iterable[Section], prefix: str) -> list[str]:
    lines = []
    for section in sections:
      nested = walk(section["sections"], f"{prefix}{section['label']} > ")
      lines += nested or [f"{prefix}{section['label']}: {' '.join(row['account_number'] for row in section['rows'])}"]
    return lines

  return walk(group["sections"], "")


class TestBalansrapport:
  async def test_groups_into_assets_and_equity_and_liabilities(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = tb("1510", 10000, 12500), tb("1930", 50000, 75000, "Bank"), tb("2099", -52000, -72500, "Årets resultat"), tb("2440", -8000, -15000)
    report = await report_of(books, monkeypatch, *rows)
    assets, equity = report["groups"]
    assert (assets["class"], equity["class"]) == (1, 2)
    assert [row["account_number"] for row in account_rows(assets)] == ["1510", "1930"]
    assert account_rows(assets)[1] == {"account_number": "1930", "account_name": "Bank", "year_ib": 50000, "ib": 50000, "ub": 75000, "period_change": 25000}
    assert (assets["subtotal_ib"], assets["subtotal_ub"]) == (60000, 87500)
    # Class 2 is debit-negative.
    result = {"account_number": "2099", "account_name": "Årets resultat", "year_ib": -52000, "ib": -52000, "ub": -72500, "period_change": -20500}
    assert account_rows(equity)[0] == result
    assert equity["subtotal_ub"] == -87500
    assert (report["total_assets_ub"], report["total_equity_liabilities_ub"]) == (87500, -87500)
    # 2099 already holds the result.
    assert (report["beraknat_resultat"], report["is_balanced"]) == (0, True)
    assert report["period"] == {"start": "2026-01-01", "end": "2026-12-31"}

  async def test_the_running_years_result_is_assets_less_equity_and_liabilities(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    report = await report_of(books, monkeypatch, tb("1930", 0, 80000), tb("2440", 0, -30000), tb("3001", 0, -70000), tb("5010", 0, 20000))
    assert [report[key] for key in ("total_assets_ub", "total_equity_liabilities_ub", "beraknat_resultat", "differens")] == [80000, -30000, 50000, 0]
    assert report["is_balanced"] is True

  async def test_class_2_renders_negative_and_an_imbalance_is_differens(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    report = await report_of(books, monkeypatch, tb("1930", 100000, 120000), tb("2350", -30000, -25000), tb("2440", -40000, -50000))
    equity = report["groups"][1]
    assert all(row["ib"] < 0 and row["ub"] < 0 for row in account_rows(equity))
    assert (equity["subtotal_ib"], equity["subtotal_ub"], report["total_equity_liabilities_ub"]) == (-70000, -75000, -75000)
    # No result accounts and 45 000 short: differens, not a result.
    assert (report["beraknat_resultat"], report["differens"]) == (0, 45000)

  async def test_an_unbalanced_ib_is_not_part_of_the_result(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    """An earlier year's 20 000 profit was never moved to equity; this year's result is 50 000."""
    report = await report_of(books, monkeypatch, tb("1930", 20000, 100000), tb("2440", 0, -30000), tb("3001", 0, -70000), tb("5010", 0, 20000))
    assert [report[key] for key in ("total_assets_ub", "total_equity_liabilities_ub", "beraknat_resultat", "differens")] == [100000, -30000, 50000, 20000]
    assert report["is_balanced"] is False

  async def test_says_so_when_the_trial_balance_does_not_balance(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    report = await report_of(books, monkeypatch, tb("1930", 0, 1097), tb("2440", 0, -1000))
    assert report["is_balanced"] is False
    assert report["imbalance_diagnosis"]["differens"] == 97

  async def test_carries_no_diagnosis_when_it_balances(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "imbalance_diagnosis" not in await report_of(books, monkeypatch, tb("1930", 0, 1000), tb("2440", 0, -1000))

  async def test_ignores_result_accounts(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    report = await report_of(books, monkeypatch, tb("1930", 0, 10000), tb("3001", 0, -50000), tb("5010", 0, 8000), tb("8410", 0, 100))
    [assets] = report["groups"]
    assert [row["account_number"] for row in account_rows(assets)] == ["1930"]

  async def test_drops_accounts_that_were_and_are_zero(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    [assets] = (await report_of(books, monkeypatch, tb("1930", 0, 10000), tb("1940")))["groups"]
    assert [row["account_number"] for row in account_rows(assets)] == ["1930"]

  async def test_keeps_an_account_emptied_during_the_period(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    emptied = tb("1510", 10000, 0, closing_debit=Decimal(10000), closing_credit=Decimal(10000))
    [assets] = (await report_of(books, monkeypatch, emptied))["groups"]
    [row] = account_rows(assets)
    assert [row[key] for key in ("year_ib", "ib", "ub", "period_change")] == [10000, 10000, 0, -10000]

  async def test_raises_for_a_year_that_is_not_the_companys(self, books: Books) -> None:
    with pytest.raises(LookupError, match="Fiscal period not found"):
      await generate_balansrapport(books.session, books.company_id, uuid4())

  async def test_no_groups_without_balance_accounts(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    report = await report_of(books, monkeypatch)
    assert report["groups"] == []
    assert [report[key] for key in ("total_assets_ub", "total_equity_liabilities_ub", "beraknat_resultat", "is_balanced")] == [0, 0, 0, True]


class TestLatestVouchers:
  async def test_carries_the_last_posted_voucher_per_series(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    for series, number in (("A", 213), ("A", 214), ("B", 37)):
      await books.verifikat("2026-02-01", voucher_series=series, voucher_number=number)
    assert (await report_of(books, monkeypatch))["latest_vouchers"] == [{"series": "A", "last_number": 214}, {"series": "B", "last_number": 37}]

  async def test_leaves_the_field_out_without_vouchers(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "latest_vouchers" not in await report_of(books, monkeypatch)

  async def test_a_failed_lookup_never_fails_the_report(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(latest_vouchers, "latest_posted_vouchers", AsyncMock(side_effect=RuntimeError("boom")))
    report = await report_of(books, monkeypatch)
    assert "latest_vouchers" not in report
    assert report["is_balanced"] is True

  async def test_has_no_lower_bound_when_the_report_starts_later(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    for day, number in (("2026-01-10", 1), ("2026-04-01", 2)):
      await books.verifikat(day, voucher_number=number)
    report = await report_of(books, monkeypatch, from_date="2026-02-01", to_date="2026-03-31")
    assert report["latest_vouchers"] == [{"series": "A", "last_number": 1}]
    assert report["period"] == {"start": "2026-02-01", "end": "2026-03-31"}


def balance(account: str, ub: int) -> dict[str, Any]:
  """IB is 80 % of UB."""
  return tb(account, round(ub * 0.8), ub)


# An aktiebolag's books shaped like the customer's example report.
AB_ROWS = [
  balance(account, ub)
  for account, ub in {
    "1070": 50_000,
    "1079": -10_000,
    "1220": 80_000,
    "1229": -20_000,
    "1383": 15_000,
    "1460": 30_000,
    "1510": 40_000,
    "1630": 2_000,
    "1686": 500,
    "1710": 3_000,
    "1790": 1_000,
    "1910": 1_500,
    "1930": 120_000,
    "2081": -25_000,
    "2091": -100_000,
    "2099": -60_000,
    "2110": -20_000,
    "2350": -50_000,
    "2440": -30_000,
    "2641": 4_000,
    "2710": -8_000,
    "2991": -24_000,
  }.items()
]
# 1200 is a BAS group header, 2010 an enskild firma owner account.
UNPLACED = [balance("1200", 700), balance("2010", -900)]


class TestSections:
  """The headings of ÅRL bilaga 1."""

  async def test_an_aktiebolag_in_uppstallningsform_order(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    assets, equity = (await report_of(books, monkeypatch, *AB_ROWS))["groups"]
    assert outline(assets) == [
      "Anläggningstillgångar > Immateriella anläggningstillgångar: 1070 1079",
      "Anläggningstillgångar > Materiella anläggningstillgångar: 1220 1229",
      "Anläggningstillgångar > Finansiella anläggningstillgångar: 1383",
      "Omsättningstillgångar > Varulager m.m.: 1460",
      "Omsättningstillgångar > Kortfristiga fordringar: 1510 1630 1686 1710 1790",
      "Omsättningstillgångar > Kassa och bank: 1910 1930",
    ]
    assert outline(equity) == [
      "Eget kapital > Bundet eget kapital: 2081",
      "Eget kapital > Fritt eget kapital: 2091 2099",
      "Obeskattade reserver: 2110",
      "Långfristiga skulder: 2350",
      "Kortfristiga skulder: 2440 2641 2710 2991",
    ]

  async def test_subtotals_per_section_and_heading(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = (await report_of(books, monkeypatch, *AB_ROWS))["groups"][0]["sections"][0]
    tangible = fixed["sections"][1]
    assert (fixed["key"], fixed["total_label"]) == ("anlaggningstillgangar", "Summa anläggningstillgångar")
    assert (tangible["key"], tangible["total_label"]) == ("materiellaAnlaggningstillgangar", "Summa materiella anläggningstillgångar")
    assert [tangible[key] for key in ("subtotal_ib", "subtotal_change", "subtotal_ub")] == [48_000, 12_000, 60_000]
    assert [fixed[key] for key in ("subtotal_ib", "subtotal_change", "subtotal_ub")] == [92_000, 23_000, 115_000]

  async def test_nothing_is_lost_or_counted_twice(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    report = await report_of(books, monkeypatch, *AB_ROWS, *UNPLACED)
    assert [len(account_rows(group)) for group in report["groups"]] == [14, 10]
    columns = {"subtotal_year_ib": "year_ib", "subtotal_ib": "ib", "subtotal_ub": "ub", "subtotal_change": "period_change"}
    for group in report["groups"]:
      for subtotal, column in columns.items():
        assert group[subtotal] == round_ore(sum(row[column] for row in account_rows(group)))
        assert group[subtotal] == round_ore(sum(section[subtotal] for section in group["sections"]))
        for section in all_sections(group["sections"]):
          assert not (section["rows"] and section["sections"])
          parts = [child[subtotal] for child in section["sections"]] or [row[column] for row in section["rows"]]
          assert section[subtotal] == round_ore(sum(parts)), section["key"]
    assert [report["total_assets_ub"], report["total_equity_liabilities_ub"]] == [group["subtotal_ub"] for group in report["groups"]]

  async def test_unplaceable_accounts_come_apart_last_in_their_class(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    groups = (await report_of(books, monkeypatch, *AB_ROWS, *UNPLACED))["groups"]
    assets, equity = (group["sections"][-1] for group in groups)
    assert (assets["key"], assets["label"], assets["subtotal_ub"]) == ("unclassified", "Ej klassificerade konton", 700)
    assert "Flytta saldot till ett BAS-konto" in assets["note"]
    assert [row["account_number"] for row in assets["rows"]] == ["1200"]
    assert (equity["key"], equity["total_label"], equity["note"]) == ("unclassified", "Summa ej klassificerade konton", assets["note"])
    assert [row["account_number"] for row in equity["rows"]] == ["2010"]
    assert [section["key"] for group in groups for section in all_sections(group["sections"]) if "note" in section] == ["unclassified"] * 2

  async def test_an_account_whose_heading_is_the_other_class_is_unclassified_not_lost(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    [group] = (await report_of(books, monkeypatch, tb("2440", ub=500, account_class=1)))["groups"]
    assert (group["class"], outline(group), group["subtotal_ub"]) == (1, ["Ej klassificerade konton: 2440"], 500)

  async def test_a_credit_1630_and_a_debit_2641_stay_where_they_were_booked(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = balance("1630", -5_000), balance("1930", 20_000), balance("2440", -18_000), balance("2641", 3_000)
    assets, equity = (await report_of(books, monkeypatch, *rows))["groups"]
    assert outline(assets) == ["Omsättningstillgångar > Kortfristiga fordringar: 1630", "Omsättningstillgångar > Kassa och bank: 1930"]
    assert outline(equity) == ["Kortfristiga skulder: 2440 2641"]
    assert (account_rows(assets)[0]["ub"], account_rows(equity)[1]["ub"]) == (-5_000, 3_000)

  async def test_an_enskild_firma_has_one_eget_kapital(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = balance("1930", 40_000), balance("2010", -50_000), balance("2013", 20_000), balance("2018", -5_000), balance("2440", -5_000)
    equity = (await report_of(books, monkeypatch, *rows, entity_type="enskild_firma"))["groups"][1]
    assert outline(equity) == ["Eget kapital: 2010 2013 2018", "Kortfristiga skulder: 2440"]
    assert [equity["sections"][0][key] for key in ("key", "total_label", "subtotal_ub")] == ["egetKapital", "Summa eget kapital", -35_000]

  async def test_an_ideell_forening_has_one_eget_kapital(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = balance("1930", 10_000), balance("2067", -8_000), balance("2069", -2_000)
    assert outline((await report_of(books, monkeypatch, *rows, entity_type="ideell_forening"))["groups"][1]) == ["Eget kapital: 2067 2069"]

  async def test_an_ekonomisk_forening_splits_its_equity_and_sets_share_capital_apart(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    equity = {"2081": -1_000, "2083": -200_000, "2084": -50_000, "2086": -20_000, "2091": -9_000, "2099": -20_000}
    rows = balance("1930", 300_000), *(balance(account, ub) for account, ub in equity.items())
    assert outline((await report_of(books, monkeypatch, *rows, entity_type="ekonomisk_forening"))["groups"][1]) == [
      "Eget kapital > Bundet eget kapital: 2083 2084 2086",
      "Eget kapital > Fritt eget kapital: 2091 2099",
      "Ej klassificerade konton: 2081",
    ]


class TestARangeThatStartsAfterTheYear:
  """April to June: the year opened with 1 000 in the bank and a 400 supplier debt. In the first quarter the debt was paid, 250 came
  in and a 300 receivable arose, so the year's ingående balans and the ingående saldo on 1 April differ."""

  @staticmethod
  async def april_to_june(books: Books, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    settled = {column: Decimal(400) for column in ("opening_debit", "opening_credit", "closing_debit", "closing_credit")}
    return await report_of(
      books,
      monkeypatch,
      tb("1510", 300, 300),
      tb("1930", 1250, 1200),
      tb("2440", **settled),
      year_opening={"1930": {"debit": Decimal(1000), "credit": _ZERO}, "2440": {"debit": _ZERO, "credit": Decimal(400)}},
      from_date="2026-04-01",
      to_date="2026-06-30",
    )

  async def test_reads_both_openings_from_one_trial_balance(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.april_to_june(books, monkeypatch)
    read: Any = balansrapport.generate_trial_balance_with_year_opening
    read.assert_awaited_once_with(books.session, books.company_id, books.period_id, closing_entry="include", from_date="2026-04-01", to_date="2026-06-30")

  async def test_shows_each_accounts_two_openings(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    """The receivable opens at 0 for the year; the debt settled before the range is kept for its ingående balans."""
    report = await self.april_to_june(books, monkeypatch)
    rows = {row["account_number"]: [row[key] for key in ("year_ib", "ib", "ub", "period_change")] for group in report["groups"] for row in account_rows(group)}
    assert rows == {"1510": [0, 300, 300, 0], "1930": [1000, 1250, 1200, -50], "2440": [-400, 0, 0, 0]}

  async def test_sums_each_opening_column_on_its_own(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    groups = (await self.april_to_june(books, monkeypatch))["groups"]
    subtotals = [[group[f"subtotal_{key}"] for key in ("year_ib", "ib", "change", "ub")] for group in groups]
    assert subtotals == [[1000, 1550, -50, 1500], [-400, 0, 0, 0]]
