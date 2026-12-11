"""The recorded ledger postings (tests/pg/posting-parity-ledger.fixture.json, platform.knowledge.06): manual vouchers,
drafts, templates, API-key and staged creation, storno, correction, redate, the momsdeklaration basis fix, a
reconciliation residual, a fiscal-year reopen and the sandbox seed, the expected output of the ledger posting-parity
test (reports.tests.02). Accounted has no test of its own for the file; this pins that the copy is a dump the engine
can produce: every entry balances, account numbers are strings, amounts are decimal strings, each storno and
correction points at a reversed voucher, the shared company's A series runs without gaps once the reversed originals
and register vouchers are counted, and the register's vouchers are in the dumps.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-ledger.fixture.json"

SHARED_COMPANY_DUMPS = 18


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] for entry in dump["entries"]]


def _voucher(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}"


def _entry_id(entry: dict[str, Any]) -> str:
  return f"{_voucher(entry)}-{entry['entry_date']}"


def _number(reference: str) -> int:
  return int(reference.split(":")[0].removeprefix("A"))


class TestPostingParityLedgerFixture:
  def test_holds_the_recorded_flows(self) -> None:
    fixture = _load()
    assert set(fixture) == {"dumps", "register"}
    assert set(fixture["register"]) == {"transactions", "links", "inbox", "reopenedCompanyPeriods"}
    dumps = fixture["dumps"]
    assert len(dumps) == 20
    assert all(set(dump) == {"flow", "entries"} for dump in dumps)
    assert all(dump["flow"] and dump["entries"] for dump in dumps)
    assert {dump["flow"].split(":")[0] for dump in dumps} == {
      "dashboard",
      "v1",
      "staged",
      "momsdeklaration",
      "reconciliation",
      "fiscal year reopen",
      "sandbox seed",
    }

  def test_shared_company_a_series_runs_without_gaps(self) -> None:
    fixture = _load()
    entries = [entry for dump in fixture["dumps"][:SHARED_COMPANY_DUMPS] for entry in dump["entries"]]
    a_2026 = [entry for entry in entries if entry["voucher_series"] == "A" and entry["entry_date"].startswith("2026")]
    a_2025 = [entry for entry in entries if entry["voucher_series"] == "A" and entry["entry_date"].startswith("2025")]
    referenced = {_number(entry[key]) for entry in a_2026 + a_2025 for key in ("reverses", "corrects") if entry[key]}
    register = fixture["register"]
    in_register = {_number(row["voucher"]) for row in register["transactions"] + register["links"]}
    numbers = [entry["voucher_number"] for entry in a_2026]
    assert len(numbers) == len(set(numbers))
    assert sorted(set(numbers) | referenced | in_register) == list(range(1, 33))
    assert [entry["voucher_number"] for entry in a_2025] == [1, 2, 3]
    others = sorted(_voucher(entry) for entry in entries if entry["voucher_series"] != "A")
    assert others == ["B1", "L1", "M1"]

  def test_sandbox_seed_runs_without_gaps(self) -> None:
    entries = _load()["dumps"][-1]["entries"]
    assert [_voucher(entry) for entry in entries] == [f"A{number}" for number in range(1, 29)] + ["D1"]

  def test_stornos_and_corrections_point_at_reversed_vouchers(self) -> None:
    entries = _entries()
    for entry in entries:
      if entry["source_type"] == "storno":
        assert entry["reverses"].endswith(":reversed")
        assert entry["corrects"] is None
        assert entry["description"].startswith(("Makulering: ", "Storno: "))
      elif entry["source_type"] == "correction":
        assert entry["corrects"].endswith(":reversed")
        assert entry["reverses"] is None
        assert entry["description"].startswith("Rättelse: ")
      else:
        assert entry["reverses"] is None
        assert entry["corrects"] is None
    assert sum(entry["source_type"] == "storno" for entry in entries) == 14
    assert sum(entry["source_type"] == "correction" for entry in entries) == 7

  def test_a_dumped_reversed_entry_is_followed_by_its_storno(self) -> None:
    entries = _entries()
    reversed_entries = [entry for entry in entries if entry["status"] == "reversed"]
    assert [_voucher(entry) for entry in reversed_entries] == ["A5"]
    original = reversed_entries[0]
    storno = entries[entries.index(original) + 1]
    assert storno["reverses"] == "A5:reversed"
    assert storno["description"] == f"Makulering: {original['description']}"
    swapped = sorted((line["account_number"], line["credit_amount"], line["debit_amount"]) for line in original["lines"])
    assert sorted((line["account_number"], line["debit_amount"], line["credit_amount"]) for line in storno["lines"]) == swapped

  @pytest.mark.parametrize("entry", _entries(), ids=_entry_id)
  def test_every_entry_balances(self, entry: dict[str, Any]) -> None:
    debit = sum((Decimal(line["debit_amount"]) for line in entry["lines"]), Decimal(0))
    credit = sum((Decimal(line["credit_amount"]) for line in entry["lines"]), Decimal(0))
    assert debit == credit
    assert debit > 0

  @pytest.mark.parametrize("entry", _entries(), ids=_entry_id)
  def test_accounts_and_amounts_are_strings(self, entry: dict[str, Any]) -> None:
    for line in entry["lines"]:
      assert isinstance(line["account_number"], str)
      assert line["account_number"].isdigit()
      assert len(line["account_number"]) == 4
      assert isinstance(line["debit_amount"], str)
      assert isinstance(line["credit_amount"], str)

  def test_register_vouchers_are_in_the_dumps(self) -> None:
    register = _load()["register"]
    dumped = {f"{_voucher(entry)}:{entry['status']}" for entry in _load()["dumps"][SHARED_COMPANY_DUMPS - 1]["entries"]}
    assert [link["voucher"] for link in register["links"]] == ["A32:posted"]
    assert {link["voucher"] for link in register["links"]} <= dumped
    assert [row["voucher"] for row in register["transactions"]] == ["A31:posted"]
    assert [row["voucher"] for row in register["inbox"]] == [None]

  def test_reopened_years_are_open(self) -> None:
    periods = _load()["register"]["reopenedCompanyPeriods"]
    assert [period["name"] for period in periods] == ["2025", "2026"]
    for period in periods:
      assert period["is_closed"] is False
      assert period["locked"] is False
      assert period["closing_entry"] is None
      assert period["opening_balance_entry"] is None
