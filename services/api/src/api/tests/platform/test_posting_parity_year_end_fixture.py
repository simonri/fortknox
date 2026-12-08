"""The recorded year-end postings (tests/pg/posting-parity-year-end.fixture.json, platform.knowledge.09): the
aktiebolag bokslutsdispositioner and year-end close, the enskild firma kontantmetod cut-off and close, and a migrated
aktiebolag's historical omföring, the expected output of the year-end posting-parity test. Accounted has no test of its
own for the file; this pins that the copy is a dump the engine can produce: every entry balances, account numbers are
strings, amounts are decimal strings, the bokslutsverifikation zeroes the result into equity, the ingående balans
carries it forward, and the register's periods, cut-off markers and invoice links name vouchers in the dumps.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-year-end.fixture.json"
COMPANIES = ("aktiebolag", "enskild firma", "migrated aktiebolag")


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] for entry in dump["entries"]]


def _voucher(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}"


def _id(entry: dict[str, Any]) -> str:
  return f"{_voucher(entry)}-{entry['entry_date']}-{entry['source_type']}"


def _dump(company: str) -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] if dump["flow"].startswith(f"{company}:") for entry in dump["entries"]]


def _find(company: str, source_type: str) -> dict[str, Any]:
  (entry,) = [entry for entry in _dump(company) if entry["source_type"] == source_type]
  return entry


def _close(company: str) -> dict[str, Any]:
  (entry,) = [entry for entry in _dump(company) if entry["description"] == "Årsbokslut 2025"]
  return entry


def _net(entry: dict[str, Any], account: str) -> Decimal:
  return sum(
    (Decimal(line["debit_amount"]) - Decimal(line["credit_amount"]) for line in entry["lines"] if line["account_number"] == account),
    Decimal(0),
  )


def _accounts(entry: dict[str, Any]) -> set[str]:
  return {line["account_number"] for line in entry["lines"]}


class TestPostingParityYearEndFixture:
  def test_holds_the_recorded_flows(self) -> None:
    fixture = _load()
    assert set(fixture) == {"dumps", "register"}
    assert set(fixture["register"]) == {"periods", "cutoffMarkers", "invoiceLinks", "operations"}
    dumps = fixture["dumps"]
    assert len(dumps) == 5
    assert all(set(dump) == {"flow", "entries"} for dump in dumps)
    assert all(dump["flow"] and dump["entries"] for dump in dumps)
    assert {dump["flow"].split(":")[0] for dump in dumps} == set(COMPANIES)

  @pytest.mark.parametrize("entry", _entries(), ids=_id)
  def test_every_entry_balances(self, entry: dict[str, Any]) -> None:
    assert entry["status"] == "posted"
    debit = sum((Decimal(line["debit_amount"]) for line in entry["lines"]), Decimal(0))
    credit = sum((Decimal(line["credit_amount"]) for line in entry["lines"]), Decimal(0))
    assert debit == credit
    assert debit > 0

  @pytest.mark.parametrize("entry", _entries(), ids=_id)
  def test_accounts_and_amounts_are_strings(self, entry: dict[str, Any]) -> None:
    for line in entry["lines"]:
      assert isinstance(line["account_number"], str)
      assert line["account_number"].isdigit()
      assert len(line["account_number"]) == 4
      assert isinstance(line["debit_amount"], str)
      assert isinstance(line["credit_amount"], str)

  def test_year_end_entries_are_dated_on_the_balance_day(self) -> None:
    for entry in _entries():
      if entry["source_type"] == "year_end":
        assert entry["entry_date"] == "2025-12-31"
        assert entry["voucher_series"] == "I"
      if entry["source_type"] in {"opening_balance", "result_appropriation"}:
        assert entry["entry_date"] == "2026-01-01"

  def test_aktiebolag_dispositions_feed_the_close(self) -> None:
    dispositions = [entry for entry in _dump("aktiebolag") if entry["description"].startswith("Bokslutsdisposition")]
    assert [_voucher(entry) for entry in dispositions] == ["I1", "I2"]
    fund, tax = dispositions
    assert _net(fund, "8811") == -_net(fund, "2125") > 0
    assert _net(tax, "8910") == -_net(tax, "2512") > 0
    close = _close("aktiebolag")
    assert _net(close, "8811") == -_net(fund, "8811")
    assert _net(close, "8910") == -_net(tax, "8910")

  @pytest.mark.parametrize(("company", "equity"), [("aktiebolag", "2099"), ("enskild firma", "2010")])
  def test_close_zeroes_the_result_into_equity(self, company: str, equity: str) -> None:
    close = _close(company)
    assert _voucher(close) == "I3"
    results = {account for account in _accounts(close) if account[0] in "345678"}
    assert _accounts(close) == results | {equity}
    assert _net(close, equity) == -sum((_net(close, account) for account in results), Decimal(0))
    opening = _find(company, "opening_balance")
    assert _net(opening, equity) == _net(close, equity)
    assert all(account[0] in "12" for account in _accounts(opening))

  def test_aktiebolag_omforing_moves_2099_to_2098(self) -> None:
    for company in ("aktiebolag", "migrated aktiebolag"):
      omforing = _find(company, "result_appropriation")
      assert _accounts(omforing) == {"2098", "2099"}
      assert _net(omforing, "2099") == -_net(omforing, "2098") > 0
    opening = _find("aktiebolag", "opening_balance")
    assert _net(_find("aktiebolag", "result_appropriation"), "2099") == -_net(opening, "2099")
    assert not [entry for entry in _dump("enskild firma") if entry["source_type"] == "result_appropriation"]

  def test_currency_revaluation_is_reversed_on_the_first_day(self) -> None:
    revaluation, reversal = sorted(
      (entry for entry in _dump("aktiebolag") if entry["source_type"] == "currency_revaluation"), key=lambda entry: entry["entry_date"]
    )
    assert (revaluation["entry_date"], reversal["entry_date"]) == ("2025-12-31", "2026-01-01")
    assert reversal["description"] == f"Återföring omvärdering utländsk valuta {revaluation['entry_date']}"
    assert _accounts(reversal) == _accounts(revaluation)
    for account in _accounts(revaluation):
      assert _net(reversal, account) == -_net(revaluation, account)

  def test_register_names_dumped_vouchers(self) -> None:
    register = _load()["register"]
    vouchers = {company: {_voucher(entry) for entry in _dump(company)} for company in COMPANIES}
    companies = {"aktiebolag": "aktiebolag", "enskild firma": "enskild firma", "migrated": "migrated aktiebolag"}
    for period in register["periods"]:
      dumped = vouchers[companies[period["company"]]]
      assert period["is_closed"] == period["locked"] == (period["name"] == "2025")
      assert period["closing_voucher"] is None or period["closing_voucher"] in dumped
      if period["company"] == "migrated":
        assert period["opening_voucher"] not in dumped
      else:
        assert period["opening_voucher"] is None or period["opening_voucher"] in dumped
    for row in [*register["cutoffMarkers"], *register["invoiceLinks"]]:
      assert row["voucher"] in vouchers["enskild firma"]
    assert {row["operation_type"] for row in register["operations"]} == {"post_kontantmetod_cutoff", "run_year_end"}
    assert all(row["status"] == "committed" for row in register["operations"])

  def test_kontantmetod_carries_book_the_unpaid_invoices(self) -> None:
    links = {row["voucher"]: row for row in _load()["register"]["invoiceLinks"]}
    carries = [entry for entry in _dump("enskild firma") if "(kontantmetoden)" in entry["description"]]
    assert [_voucher(entry) for entry in carries] == ["I1", "I2"]
    for entry in carries:
      link = links[_voucher(entry)]
      assert link["reference"] in entry["description"]
      if link["side"] == "customer":
        assert _net(entry, "1510") > 0
      else:
        assert _net(entry, "2440") < 0
