"""Port of src/lib/salary/__tests__/tax-tables.test.ts (34 cases): the bracket lookup, the whole-krona percentage
taxes, the API fetch with its fallback, and the kommun rates. `globalThis.fetch` mocks become a replaced
api.common.fetch.fetch (tests/salary/conftest.py starts every test offline)."""

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from api.common import fetch as fetch_module
from api.salary.tax_tables import (
  TaxTableUnavailableError,
  calculate_jamkning_tax,
  calculate_sidoinkomst_tax,
  clear_tax_table_cache,
  fetch_all_tax_table_rates_for_run,
  fetch_kommun_tax_rates,
  fetch_tax_table_rates,
  lookup_tax_amount,
)
from api.tests.salary.payroll_fixtures import skatteverket_fetch

pytestmark = pytest.mark.asyncio


def rate(table: int, column: int, frm: int, to: int, kind: str, value: float) -> dict[str, Any]:
  out: dict[str, Any] = {"tableYear": 2026, "tableNumber": table, "columnNumber": column, "incomeFrom": frm, "incomeTo": to, "kind": kind}
  out["taxAmount" if kind == "amount" else "taxPercent"] = value
  return out


SAMPLE = [
  rate(33, 1, 0, 2200, "amount", 0),
  rate(33, 1, 2201, 20000, "amount", 2800),
  rate(33, 1, 20001, 30000, "amount", 5600),
  rate(33, 1, 30001, 40000, "amount", 8900),
  rate(33, 1, 40001, 50000, "amount", 12500),
  rate(33, 1, 50001, 60000, "amount", 16800),
]
# The real structure of table 31 for 2026: krona brackets up to 80 000 kr/month, percent brackets above, open top.
TABLE31 = [
  rate(31, 1, 0, 79800, "amount", 25192),
  rate(31, 1, 79801, 80000, "amount", 25294),
  rate(31, 1, 80001, 80600, "percent", 32),
  rate(31, 1, 80601, 99800, "percent", 34),
  rate(31, 1, 99801, 100000, "percent", 35),
  rate(31, 1, 100001, 9999999, "percent", 50),
]


class TestLookupTaxAmount:
  async def test_returns_0_for_income_below_minimum_bracket(self) -> None:
    assert lookup_tax_amount(33, 1, 1500, SAMPLE) == 0

  async def test_matches_correct_bracket_for_mid_range_income(self) -> None:
    assert lookup_tax_amount(33, 1, 25000, SAMPLE) == 5600

  async def test_matches_bracket_boundary_exactly(self) -> None:
    assert lookup_tax_amount(33, 1, 20001, SAMPLE) == 5600
    assert lookup_tax_amount(33, 1, 30000, SAMPLE) == 5600

  async def test_applies_percent_of_the_whole_income_above_the_last_krona_bracket(self) -> None:
    assert lookup_tax_amount(31, 1, 100000, TABLE31) == 35000

  async def test_switches_from_krona_amount_to_percent_exactly_at_the_80000_80001_boundary(self) -> None:
    assert lookup_tax_amount(31, 1, 80000, TABLE31) == 25294
    assert lookup_tax_amount(31, 1, 80001, TABLE31) == 25600

  async def test_drops_ore_when_the_percent_of_income_is_not_a_whole_krona_amount(self) -> None:
    assert lookup_tax_amount(31, 1, 80123, TABLE31) == 25639

  async def test_applies_the_open_ended_top_percent_bracket_to_arbitrarily_high_incomes(self) -> None:
    assert lookup_tax_amount(31, 1, 2000000, TABLE31) == 1000000

  async def test_clamps_to_the_last_loaded_bracket_only_as_a_last_resort_when_percent_rows_are_missing(self) -> None:
    assert lookup_tax_amount(33, 1, 100000, SAMPLE) == 16800

  async def test_throws_when_no_matching_rates_exist(self) -> None:
    with pytest.raises(TaxTableUnavailableError, match="table 99"):
      lookup_tax_amount(99, 1, 40000, SAMPLE)

  async def test_throws_when_the_loaded_brackets_have_a_gap(self) -> None:
    gappy = [rate(33, 1, 1, 20000, "amount", 2800), rate(33, 1, 30000, 9999999, "percent", 35)]
    with pytest.raises(TaxTableUnavailableError, match="gap"):
      lookup_tax_amount(33, 1, 25000, gappy)
    assert lookup_tax_amount(33, 1, 0, gappy) == 0

  async def test_filters_by_correct_column(self) -> None:
    assert lookup_tax_amount(33, 2, 30000, [*SAMPLE, rate(33, 2, 0, 50000, "amount", 999)]) == 999


class TestCalculateJamkningTax:
  async def test_calculates_tax_using_custom_percentage(self) -> None:
    assert calculate_jamkning_tax(40000, 20) == 8000

  async def test_drops_ore_so_the_withheld_amount_is_whole_kronor(self) -> None:
    assert calculate_jamkning_tax(33333, 15.5) == 5166
    assert calculate_jamkning_tax(41999.99, 25) == 10499

  async def test_is_immune_to_float_noise_on_exact_krona_results(self) -> None:
    assert calculate_jamkning_tax(1000, 0.7) == 7
    assert calculate_jamkning_tax(5000, 0.7) == 35

  async def test_truncates_toward_zero_for_negative_taxable_income(self) -> None:
    assert calculate_jamkning_tax(-3500.25, 15.5) == -542
    assert calculate_sidoinkomst_tax(-100.01) == -30
    assert calculate_sidoinkomst_tax(-0.01) == 0


class TestCalculateSidoinkomstTax:
  async def test_calculates_flat_30_percent(self) -> None:
    assert calculate_sidoinkomst_tax(40000) == 12000

  async def test_drops_ore_so_the_withheld_amount_is_whole_kronor(self) -> None:
    assert calculate_sidoinkomst_tax(33333) == 9999
    assert calculate_sidoinkomst_tax(30123.45) == 9037

  async def test_returns_exact_whole_kronor_when_the_product_is_a_whole_krona_amount(self) -> None:
    assert calculate_sidoinkomst_tax(41300) == 12390


def api_row(frm: str, to: str, col1: str) -> dict[str, str]:
  return {
    "år": "2026",
    "tabellnr": "33",
    "inkomst fr.o.m.": frm,
    "inkomst t.o.m.": to,
    "kolumn 1": col1,
    "kolumn 2": "0",
    "kolumn 3": "2500",
    "kolumn 4": "100",
    "kolumn 5": "2800",
    "kolumn 6": "3000",
  }


PERCENT = quote("30%", safe="")


def serve(monkeypatch: pytest.MonkeyPatch, answer: Callable[[str], httpx.Response]) -> list[str]:
  calls: list[str] = []

  async def fake(url: str, init: Any = None) -> httpx.Response:
    calls.append(url)
    return answer(url)

  monkeypatch.setattr(fetch_module, "fetch", fake)
  return calls


def ok(body: Any) -> httpx.Response:
  return httpx.Response(200, json=body)


class TestFetchTaxTableRatesFallback:
  async def test_falls_back_to_local_data_when_the_api_fails_for_a_supported_year(self) -> None:
    result = await fetch_tax_table_rates(2026, 33, 1)
    assert result["source"] == "fallback"
    assert result["rates"]
    assert all((r["tableYear"], r["tableNumber"], r["columnNumber"]) == (2026, 33, 1) for r in result["rates"])
    assert any(r["kind"] == "amount" for r in result["rates"])
    assert any(r["kind"] == "percent" for r in result["rates"])

  async def test_resolves_the_reported_bug_through_the_fallback_data(self) -> None:
    result = await fetch_tax_table_rates(2026, 31, 1)
    assert result["source"] == "fallback"
    assert lookup_tax_amount(31, 1, 100000, result["rates"]) == 35000
    assert lookup_tax_amount(31, 1, 80000, result["rates"]) == 25294

  async def test_marks_source_as_api_and_combines_krona_and_percent_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(
      monkeypatch,
      lambda url: ok({"resultCount": 1, "results": [api_row("80001", "", "32")] if PERCENT in url else [api_row("20001", "20100", "2800")]}),
    )
    result = await fetch_tax_table_rates(2026, 33, 1)
    assert result["source"] == "api"
    assert {"kind": "amount", "incomeFrom": 20001, "incomeTo": 20100, "taxAmount": 2800} | {"tableYear": 2026, "tableNumber": 33, "columnNumber": 1} in result[
      "rates"
    ]
    percent = next(r for r in result["rates"] if r["kind"] == "percent")
    assert (percent["incomeFrom"], percent["incomeTo"], percent["taxPercent"]) == (80001, 9999999, 32)

  async def test_falls_back_when_the_api_serves_krona_rows_but_no_percent_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(
      monkeypatch,
      lambda url: ok({"resultCount": 0, "results": []} if PERCENT in url else {"resultCount": 1, "results": [api_row("20001", "20100", "2800")]}),
    )
    result = await fetch_tax_table_rates(2026, 33, 1)
    assert result["source"] == "fallback"
    assert any(r["kind"] == "percent" for r in result["rates"])

  async def test_falls_back_when_a_pagination_page_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(url: str) -> httpx.Response:
      if "_offset=500" in url:
        return httpx.Response(502)
      if PERCENT in url:
        return ok({"resultCount": 1, "results": [api_row("80001", "", "32")]})
      return ok({"resultCount": 600, "results": [api_row(str(i * 100 + 1), str((i + 1) * 100), "1000") for i in range(500)]})

    serve(monkeypatch, answer)
    assert (await fetch_tax_table_rates(2026, 33, 1))["source"] == "fallback"

  async def test_falls_back_when_the_api_returns_a_malformed_income_boundary(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(
      monkeypatch,
      lambda url: ok({"resultCount": 1, "results": [api_row("80001", "", "32")] if PERCENT in url else [api_row("20001", "20100abc", "2800")]}),
    )
    assert (await fetch_tax_table_rates(2026, 33, 1))["source"] == "fallback"

  async def test_falls_back_when_the_api_returns_a_malformed_kolumn_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(
      monkeypatch,
      lambda url: ok({"resultCount": 1, "results": [api_row("80001", "", "N/A")] if PERCENT in url else [api_row("20001", "20100", "2800")]}),
    )
    assert (await fetch_tax_table_rates(2026, 33, 1))["source"] == "fallback"

  async def test_throws_when_the_api_fails_and_the_year_has_no_fallback(self) -> None:
    with pytest.raises(TaxTableUnavailableError, match="2020"):
      await fetch_tax_table_rates(2020, 33, 1)

  async def test_caches_the_fallback_result_so_repeat_calls_do_not_retrigger_the_failed_api(self, monkeypatch: pytest.MonkeyPatch) -> None:
    def down(url: str) -> httpx.Response:
      raise OSError("network down")

    calls = serve(monkeypatch, down)
    await fetch_tax_table_rates(2026, 33, 1)
    await fetch_tax_table_rates(2026, 33, 1)
    # One API attempt (the 30B and 30% section queries) despite two calls.
    assert len(calls) == 2


class TestFetchAllTaxTableRatesForRun:
  async def test_fetches_each_table_once_for_all_its_columns_and_returns_every_pair_in_table_then_column_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []

    async def fetch(url: str, init: Any = None) -> httpx.Response:
      urls.append(url)
      return await skatteverket_fetch(url, init)

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    result = await fetch_all_tax_table_rates_for_run(2026, [33, 30], [1, 2])

    # Two section requests (30B + 30%) per table, not per table and column.
    assert len(urls) == 4
    assert result["source"] == "api"
    rates = result["rates"]
    assert list(dict.fromkeys((r["tableNumber"], r["columnNumber"]) for r in rates)) == [(33, 1), (33, 2), (30, 1), (30, 2)]
    # Each column carries its own figures from the shared rows.
    assert lookup_tax_amount(33, 1, 30000, rates) != lookup_tax_amount(33, 2, 30000, rates)
    clear_tax_table_cache()
    single = await fetch_tax_table_rates(2026, 33, 2)
    assert [r for r in rates if (r["tableNumber"], r["columnNumber"]) == (33, 2)] == single["rates"]

  async def test_still_parses_and_falls_back_per_column_an_unparsable_column_falls_back_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fetch(url: str, init: Any = None) -> httpx.Response:
      body = (await skatteverket_fetch(url, init)).json()
      return ok({**body, "results": [{**row, "kolumn 2": "n/a"} for row in body["results"]]})

    monkeypatch.setattr(fetch_module, "fetch", fetch)
    result = await fetch_all_tax_table_rates_for_run(2026, [33], [1, 2])

    assert result["source"] == "mixed"
    assert {r["columnNumber"] for r in result["rates"]} == {1, 2}

  async def test_reports_the_first_unavailable_table_in_table_order_whichever_request_failed_first(self) -> None:
    with pytest.raises(TaxTableUnavailableError, match="skattetabell 34 kolumn 1"):
      await fetch_all_tax_table_rates_for_run(2020, [34, 30], [1])


def kommun(name: str, rate_: str) -> dict[str, str]:
  return {"kommun": name, "summa, exkl. kyrkoavgift": rate_}


class TestFetchKommunTaxRates:
  async def test_pages_through_every_forsamling_row_and_dedupes_to_one_entry_per_kommun(self, monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [
      {"resultCount": 503, "results": [kommun("STOCKHOLM", "30.62") for _ in range(500)]},
      {"resultCount": 503, "results": [kommun("GÖTEBORG", "32.892"), kommun("GÖTEBORG", "33.50"), kommun("UPPLANDS VÄSBY", "32.042")]},
    ]
    calls = serve(monkeypatch, lambda url: ok(pages[len(calls) - 1]))
    result = await fetch_kommun_tax_rates(2026)
    assert len(calls) == 2
    assert "_offset=500" in calls[1]
    goteborg = next(r for r in result if r["kommun"] == "Göteborg")
    assert (goteborg["totalRate"], goteborg["tableNumber"]) == (32.892, 33)
    assert [r["tableNumber"] for r in result if r["kommun"] == "Stockholm"] == [31]

  async def test_picks_the_lower_table_at_exactly_50_and_the_higher_from_51(self, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [kommun("LÅGKÖPING", "32.49"), kommun("MITTKÖPING", "32.50"), kommun("HÖGKÖPING", "32.51")]
    serve(monkeypatch, lambda url: ok({"resultCount": 3, "results": rows}))
    by_name = {r["kommun"]: r["tableNumber"] for r in await fetch_kommun_tax_rates(2026)}
    assert (by_name["Lågköping"], by_name["Mittköping"], by_name["Högköping"]) == (32, 32, 33)

  async def test_normalizes_skatteverket_uppercase_names_to_title_case(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, lambda url: ok({"resultCount": 2, "results": [kommun("UPPLANDS VÄSBY", "32.042"), kommun("MALMÖ", "32.10")]}))
    names = [r["kommun"] for r in await fetch_kommun_tax_rates(2026)]
    assert "Upplands Väsby" in names
    assert "Malmö" in names

  async def test_throws_when_the_api_returns_a_non_ok_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, lambda url: httpx.Response(502))
    with pytest.raises(RuntimeError, match="502"):
      await fetch_kommun_tax_rates(2026)
