"""The recorded block postings (tests/pg/posting-parity-blocks.fixture.json, platform.knowledge.04): expenses, mileage,
kassa and webbshop, the expected output of the blocks posting-parity test (platform.tests.10). Accounted has no test of
its own for the file; this pins that the copy is a dump the engine can produce: every entry balances, account numbers
are strings, amounts are decimal strings and voucher numbers run without gaps.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-blocks.fixture.json"


def _load() -> list[dict[str, Any]]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load() for entry in dump["entries"]]


class TestPostingParityBlocksFixture:
  def test_holds_the_recorded_flows(self) -> None:
    dumps = _load()
    assert len(dumps) == 14
    assert all(set(dump) == {"flow", "entries"} for dump in dumps)
    assert all(dump["flow"] and dump["entries"] for dump in dumps)
    assert {dump["flow"].split(":")[0] for dump in dumps} == {"expenses", "mileage", "kassa", "webbshop"}

  def test_voucher_numbers_run_without_gaps(self) -> None:
    entries = _entries()
    assert {entry["voucher_series"] for entry in entries} == {"A"}
    assert [entry["voucher_number"] for entry in entries] == list(range(1, len(entries) + 1))

  @pytest.mark.parametrize("entry", _entries(), ids=lambda e: f"{e['voucher_series']}{e['voucher_number']}")
  def test_every_entry_balances(self, entry: dict[str, Any]) -> None:
    debit = sum((Decimal(line["debit_amount"]) for line in entry["lines"]), Decimal(0))
    credit = sum((Decimal(line["credit_amount"]) for line in entry["lines"]), Decimal(0))
    assert debit == credit
    assert debit > 0

  @pytest.mark.parametrize("entry", _entries(), ids=lambda e: f"{e['voucher_series']}{e['voucher_number']}")
  def test_accounts_and_amounts_are_strings(self, entry: dict[str, Any]) -> None:
    for line in entry["lines"]:
      assert isinstance(line["account_number"], str)
      assert line["account_number"].isdigit()
      assert len(line["account_number"]) == 4
      assert isinstance(line["debit_amount"], str)
      assert isinstance(line["credit_amount"], str)
