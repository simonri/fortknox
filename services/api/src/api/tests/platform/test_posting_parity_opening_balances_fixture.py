"""The recorded opening-balance postings (tests/pg/posting-parity-opening-balances.fixture.json, platform.knowledge.07):
the IB set from the dashboard and from the v1/MCP door inside a staged approval, and corrected with and without the
cascade into the next year, the expected output of the opening-balances posting-parity test (import_export.tests.03).
Accounted has no test of its own for the file; this pins that the copy is a dump the engine can produce: every entry
balances, account numbers are strings, amounts are decimal strings, each door's outcome is a dumped IB verifikat,
each storno mirrors the IB it reverses, each year's A series runs without gaps, the cascade carries the corrected
year's delta into the next year's IB, and the years point at their posted IB.
"""

import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-opening-balances.fixture.json"


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] for entry in dump["entries"]]


def _entry_id(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}-{entry['entry_date']}"


def _total(entry: dict[str, Any], side: str) -> Decimal:
  return sum((Decimal(line[f"{side}_amount"]) for line in entry["lines"]), Decimal(0))


def _net(lines: list[dict[str, Any]]) -> dict[str, Decimal]:
  net: dict[str, Decimal] = defaultdict(Decimal)
  for line in lines:
    net[line["account_number"]] += Decimal(line["debit_amount"]) - Decimal(line["credit_amount"])
  return {account: amount for account, amount in net.items() if amount}


def _by_voucher(entries: list[dict[str, Any]]) -> dict[tuple[str, int], dict[str, Any]]:
  return {(entry["entry_date"], entry["voucher_number"]): entry for entry in entries}


class TestPostingParityOpeningBalancesFixture:
  def test_holds_the_recorded_flows(self) -> None:
    fixture = _load()
    assert set(fixture) == {"dumps", "register"}
    dumps = fixture["dumps"]
    assert [dump["flow"].split(":")[0] for dump in dumps] == [
      "set",
      "correct",
      "correct with cascade",
      "set inside a staged approval, from the v1 and MCP door (service role)",
      "correct from the v1 and MCP door (service role)",
    ]
    assert all(set(dump) == {"flow", "outcomes", "entries"} for dump in dumps)
    assert all(dump["entries"] and dump["outcomes"] for dump in dumps)
    assert {entry["source_type"] for entry in _entries()} == {"opening_balance", "storno"}
    assert {entry["voucher_series"] for entry in _entries()} == {"A"}

  def test_each_outcome_is_a_dumped_opening_balance(self) -> None:
    for dump in _load()["dumps"]:
      for outcome in dump["outcomes"]:
        assert outcome["ok"] is True
        assert outcome["total_debit"] == outcome["total_credit"]
        matches = [
          entry
          for entry in dump["entries"]
          if entry["source_type"] == "opening_balance"
          and f"A{entry['voucher_number']}" == outcome["voucher"]
          and len(entry["lines"]) == outcome["lines_created"]
          and _total(entry, "debit") == Decimal(outcome["total_debit"])
        ]
        assert matches, outcome

  def test_each_years_a_series_runs_without_gaps(self) -> None:
    numbers: dict[str, set[int]] = defaultdict(set)
    for entry in _entries():
      numbers[entry["entry_date"][:4]].add(entry["voucher_number"])
    assert {year: sorted(found) for year, found in numbers.items()} == {
      "2025": [1],
      "2026": [1, 2, 3],
      "2027": [1, 2, 3],
      "2028": [1, 2, 3],
      "2029": [1, 2, 3],
    }

  def test_stornos_mirror_the_reversed_opening_balance(self) -> None:
    entries = _entries()
    by_voucher = _by_voucher(entries)
    stornos = [entry for entry in entries if entry["source_type"] == "storno"]
    assert [entry["entry_date"][:4] for entry in stornos] == ["2026", "2027", "2028", "2029"]
    for storno in stornos:
      original = by_voucher[(storno["entry_date"], storno["reverses_voucher"])]
      assert original["source_type"] == "opening_balance"
      assert storno["description"] == f"Makulering: {original['description']}"
      assert sorted(
        (line["account_number"], Decimal(line["debit_amount"]), Decimal(line["credit_amount"]), line["line_description"]) for line in storno["lines"]
      ) == sorted(
        (
          line["account_number"],
          Decimal(line["credit_amount"]),
          Decimal(line["debit_amount"]),
          f"Reversal: {line['line_description']}",
        )
        for line in original["lines"]
      )
    for entry in entries:
      if entry["source_type"] != "storno":
        assert entry["reverses_voucher"] is None

  def test_corrected_opening_balances_name_the_one_they_replace(self) -> None:
    corrected = [entry for entry in _entries() if entry["description"].startswith("Ingående balanser (")]
    assert [entry["entry_date"][:4] for entry in corrected] == ["2026", "2027", "2028", "2029"]
    assert {entry["description"] for entry in corrected} == {"Ingående balanser (korrigerade, rättelse av A1)"}
    assert all(entry["status"] == "posted" and entry["voucher_number"] == 2 for entry in corrected)

  def test_cascade_carries_the_delta_into_the_next_year(self) -> None:
    dump = _load()["dumps"][2]
    assert dump["outcomes"][-1]["cascade"] == {
      "corrected": ["2028"],
      "skipped": [["2029", "no_opening_balance"]],
      "failed": False,
    }
    by_voucher = _by_voucher(dump["entries"])
    old, new = by_voucher[("2027-01-01", 1)], by_voucher[("2027-01-01", 2)]
    delta = {
      account: amount
      for account in _net(old["lines"]) | _net(new["lines"])
      if (amount := _net(new["lines"]).get(account, Decimal(0)) - _net(old["lines"]).get(account, Decimal(0)))
    }
    assert delta == {"1930": Decimal(-1500), "2440": Decimal(1500)}
    next_old, next_new = by_voucher[("2028-01-01", 1)], by_voucher[("2028-01-01", 2)]
    assert next_old["status"] == "reversed"
    rattelse = [line for line in next_new["lines"] if line["line_description"].startswith("IB-rättelse ")]
    assert _net(rattelse) == delta
    carried = [line for line in next_new["lines"] if line not in rattelse]
    assert _net(carried) == _net(next_old["lines"])

  def test_years_point_at_their_posted_opening_balance(self) -> None:
    fixture = _load()
    by_voucher = _by_voucher(_entries())
    latest = {(entry["entry_date"], entry["voucher_number"]): entry for dump in fixture["dumps"] for entry in dump["entries"]}
    register = fixture["register"]
    assert [year["name"] for year in register] == ["2025", "2026", "2027", "2028", "2029"]
    for year in register:
      assert year["opening_balances_set"] is True
      assert year["ib_status"] == "posted"
      key = (f"{year['name']}-01-01", year["ib_voucher"])
      assert key in by_voucher
      assert latest[key]["source_type"] == "opening_balance"
      assert latest[key]["status"] == "posted"
      assert year["ib_series"] == latest[key]["voucher_series"]

  @pytest.mark.parametrize("entry", _entries(), ids=_entry_id)
  def test_every_entry_balances(self, entry: dict[str, Any]) -> None:
    assert _total(entry, "debit") == _total(entry, "credit")
    assert _total(entry, "debit") > 0

  @pytest.mark.parametrize("entry", _entries(), ids=_entry_id)
  def test_accounts_and_amounts_are_strings(self, entry: dict[str, Any]) -> None:
    for line in entry["lines"]:
      assert isinstance(line["account_number"], str)
      assert line["account_number"].isdigit()
      assert len(line["account_number"]) == 4
      assert isinstance(line["debit_amount"], str)
      assert isinstance(line["credit_amount"], str)
      assert line["currency"] == "SEK"
