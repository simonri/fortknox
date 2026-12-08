"""The recorded accruals posting (tests/pg/posting-parity-accruals.fixture.json, platform.knowledge.04), the expected
output of the accruals posting-parity test (bookkeeping.tests.06). Accounted has no test of its own for the file; this
pins that the copy is a dump the engine can produce: every entry balances, account numbers are strings and amounts are
decimal strings.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-accruals.fixture.json"


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] for entry in dump["entries"]]


class TestPostingParityAccrualsFixture:
  def test_holds_the_recorded_flows(self) -> None:
    fixture = _load()
    assert set(fixture) == {"dumps", "register"}
    assert len(fixture["dumps"]) == 7
    assert all(dump["flow"] and dump["entries"] for dump in fixture["dumps"])
    assert set(fixture["register"]) == {"schedules", "installments"}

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
