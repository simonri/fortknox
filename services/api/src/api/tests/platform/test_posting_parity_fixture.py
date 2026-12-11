"""The recorded categorize and ingest postings (tests/pg/posting-parity.fixture.json, platform.knowledge.09): bank rows
categorized by expense and income category, as private, through catalog templates (EU reverse charge, premises rent),
in a foreign currency, as representation with an audit note, before the first fiscal year, and auto-booked by a mapping
rule, the expected output of the posting-parity test. Accounted has no test of its own for the file; this pins that the
copy is a dump the engine can produce: every entry balances, account numbers are strings, amounts are decimal strings,
and series A runs without gaps.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity.fixture.json"


def _load() -> list[dict[str, Any]]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load() for entry in dump["entries"]]


def _id(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}-{entry['entry_date']}"


def _flow(prefix: str) -> dict[str, Any]:
  (dump,) = [dump for dump in _load() if dump["flow"].startswith(prefix)]
  (entry,) = dump["entries"]
  return entry


def _net(entry: dict[str, Any], account: str) -> Decimal:
  return sum(
    (Decimal(line["debit_amount"]) - Decimal(line["credit_amount"]) for line in entry["lines"] if line["account_number"] == account),
    Decimal(0),
  )


class TestPostingParityFixture:
  def test_holds_the_recorded_flows(self) -> None:
    dumps = _load()
    assert len(dumps) == 9
    assert all(set(dump) == {"flow", "entries"} for dump in dumps)
    assert all(dump["flow"].split(":")[0] in ("categorize", "ingest") for dump in dumps)
    assert all(len(dump["entries"]) == 1 for dump in dumps)

  @pytest.mark.parametrize("entry", _entries(), ids=_id)
  def test_every_entry_balances(self, entry: dict[str, Any]) -> None:
    assert entry["status"] == "posted"
    assert entry["source_type"] == "bank_transaction"
    debit = sum((Decimal(line["debit_amount"]) for line in entry["lines"]), Decimal(0))
    credit = sum((Decimal(line["credit_amount"]) for line in entry["lines"]), Decimal(0))
    assert debit == credit
    assert debit > 0

  @pytest.mark.parametrize("entry", _entries(), ids=_id)
  def test_accounts_and_amounts_are_strings(self, entry: dict[str, Any]) -> None:
    for line in entry["lines"]:
      assert isinstance(line["account_number"], str)
      assert len(line["account_number"]) == 4
      assert line["account_number"].isdigit()
      for side in ("debit_amount", "credit_amount"):
        assert isinstance(line[side], str)
        assert Decimal(line[side]) >= 0
    assert [line["sort_order"] for line in entry["lines"]] == list(range(len(entry["lines"])))

  def test_series_a_runs_without_gaps(self) -> None:
    entries = _entries()
    assert {entry["voucher_series"] for entry in entries} == {"A"}
    assert [entry["voucher_number"] for entry in entries] == list(range(1, len(entries) + 1))

  def test_every_entry_moves_money_on_1930(self) -> None:
    assert all(_net(entry, "1930") != 0 for entry in _entries())

  def test_eu_reverse_charge_nets_the_fiktiv_moms_and_basis_pairs(self) -> None:
    entry = _flow("categorize: catalog template, EU reverse charge")
    assert _net(entry, "2645") == -_net(entry, "2614") == Decimal("224.75")
    assert _net(entry, "4535") == -_net(entry, "4598") == Decimal(899)
    assert _net(entry, "1930") == Decimal(-899)

  def test_a_row_before_the_first_fiscal_year_lands_on_its_first_day(self) -> None:
    entry = _flow("categorize: dated before the first fiscal year")
    assert entry["entry_date"] == "2026-01-01"
    assert "Affärshändelse 2025-12-20" in entry["description"]
