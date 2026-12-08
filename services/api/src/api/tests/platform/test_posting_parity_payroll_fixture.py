"""The recorded payroll postings (tests/pg/posting-parity-payroll.fixture.json, platform.knowledge.07): a salary run of
two employees, a one-employee run approved from a staged operation, an interrupted booking booked again, a booked run
corrected, and the semesterårsavslut, the expected output of the payroll posting-parity test. Accounted has no test of
its own for the file; this pins that the copy is a dump the engine can produce: every entry balances, account numbers
are strings, amounts are decimal strings, the L series runs without gaps, each storno mirrors the verifikat it
reverses, and the salary runs and the vacation year closure point at the verifikat they posted.
"""

import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-payroll.fixture.json"

RUN_VOUCHERS = ("salary_voucher", "avgifter_voucher", "vacation_voucher", "pension_voucher")
RUN_SUFFIXES = ("", ": Arbetsgivaravgifter", ": Semesteravsättning", ": Pensionsavsättning")


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] for entry in dump["entries"]]


def _entry_id(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}-{entry['entry_date']}"


def _total(entry: dict[str, Any], side: str) -> Decimal:
  return sum((Decimal(line[f"{side}_amount"]) for line in entry["lines"]), Decimal(0))


def _by_voucher(series: str) -> dict[int, dict[str, Any]]:
  return {entry["voucher_number"]: entry for entry in _entries() if entry["voucher_series"] == series}


class TestPostingParityPayrollFixture:
  def test_holds_the_recorded_flows(self) -> None:
    fixture = _load()
    assert set(fixture) == {"dumps", "register"}
    assert [dump["flow"].split(":")[0] for dump in fixture["dumps"]] == ["payroll"] * 5
    assert all(set(dump) == {"flow", "entries"} and dump["entries"] for dump in fixture["dumps"])
    assert {entry["source_type"] for entry in _entries()} == {"salary_payment", "storno"}
    assert set(fixture["register"]) == {"runs", "closures"}

  def test_each_series_runs_without_gaps(self) -> None:
    numbers: dict[str, list[int]] = defaultdict(list)
    for entry in _entries():
      numbers[entry["voucher_series"]].append(entry["voucher_number"])
    assert numbers == {"L": list(range(1, 17)), "K": [1]}

  def test_stornos_mirror_the_reversed_verifikat(self) -> None:
    entries = _entries()
    stornos = [entry for entry in entries if entry["source_type"] == "storno"]
    reversed_ = [entry for entry in entries if entry["status"] == "reversed"]
    assert len(stornos) == len(reversed_) == 3
    for original, storno in zip(reversed_, stornos, strict=True):
      assert storno["description"] == f"Makulering: {original['description']}"
      assert storno["entry_date"] == original["entry_date"]
      assert storno["status"] == "posted"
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

  def test_runs_point_at_the_verifikat_they_posted(self) -> None:
    by_voucher = _by_voucher("L")
    runs = _load()["register"]["runs"]
    assert [(run["period_month"], run["status"], run["is_correction"]) for run in runs] == [
      (6, "booked", False),
      (7, "booked", False),
      (8, "booked", False),
      (9, "corrected", False),
      (9, "draft", True),
    ]
    assert all(run["claim_released"] is True for run in runs)
    posted = set()
    for run in runs:
      for field, suffix in zip(RUN_VOUCHERS, RUN_SUFFIXES, strict=True):
        if run[field] is None:
          continue
        entry = by_voucher[run[field]]
        assert entry["source_type"] == "salary_payment"
        assert entry["description"] == f"Lön 2026-{run['period_month']:02d}{suffix}"
        assert entry["entry_date"] == f"2026-{run['period_month']:02d}-25"
        assert entry["status"] == ("reversed" if run["status"] == "corrected" else "posted")
        posted.add(run[field])
    assert posted == {number for number, entry in by_voucher.items() if entry["source_type"] == "salary_payment"}

  def test_the_correction_run_corrects_the_corrected_month(self) -> None:
    correction = _load()["register"]["runs"][-1]
    assert correction["corrects_period_month"] == 9
    assert all(correction[field] is None for field in RUN_VOUCHERS)

  def test_the_closure_points_at_its_adjustment(self) -> None:
    closures = _load()["register"]["closures"]
    assert closures == [{"vacation_year_start": "2025-04-01", "adjustment_voucher": 1}]
    adjustment = _by_voucher("K")[1]
    assert adjustment["description"] == "Semesterårsavslut 2025: justering semesterlöneskuld"
    assert adjustment["entry_date"] == "2026-03-31"
    credited = {line["account_number"]: Decimal(line["credit_amount"]) for line in adjustment["lines"] if Decimal(line["credit_amount"])}
    debited = {line["account_number"]: Decimal(line["debit_amount"]) for line in adjustment["lines"] if Decimal(line["debit_amount"])}
    assert set(credited) == {"2920", "2940"}
    assert credited["2920"] == debited["7090"] + debited["7290"]
    assert credited["2940"] == debited["7519"]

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
