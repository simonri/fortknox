"""The recorded SIE import postings (tests/pg/posting-parity-sie-import.fixture.json, platform.knowledge.07): a SIE file
imported as migration verifikat with an opening balance entry, then the import undone, the expected output of the SIE
import posting-parity test. Accounted has no test of its own for the file; this pins that the copy is a dump the engine
can produce: every entry balances, account numbers are strings, amounts are decimal strings, each series runs without
gaps, the undo reverses every imported verifikat with a storno in its own series, and the job records what it booked.
"""

import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-sie-import.fixture.json"


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _all_entries() -> list[tuple[str, dict[str, Any]]]:
  fixture = _load()
  return [(stage, entry) for stage in ("imported", "undone") for entry in fixture[stage]["entries"]]


def _entry_id(item: tuple[str, dict[str, Any]]) -> str:
  stage, entry = item
  return f"{stage}-{entry['voucher_series']}{entry['voucher_number']}"


def _total(entry: dict[str, Any], side: str) -> Decimal:
  return sum((Decimal(line[f"{side}_amount"]) for line in entry["lines"]), Decimal(0))


def _ref(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}"


class TestPostingParitySieImportFixture:
  def test_holds_the_two_stages(self) -> None:
    fixture = _load()
    assert set(fixture) == {"imported", "undone"}
    assert all(set(fixture[stage]) == {"job", "entries"} for stage in fixture)
    assert (fixture["imported"]["job"]["job_state"], fixture["imported"]["job"]["job_phase"]) == ("completed", "finalize")
    assert (fixture["undone"]["job"]["job_state"], fixture["undone"]["job"]["job_phase"]) == ("undone", "undo")
    assert fixture["imported"]["job"]["result"] == fixture["undone"]["job"]["result"]

  def test_the_job_counts_what_it_booked(self) -> None:
    imported = _load()["imported"]
    job = imported["job"]
    transactions = [entry for entry in imported["entries"] if entry["source_type"] == "import"]
    openings = [entry for entry in imported["entries"] if entry["source_type"] == "opening_balance"]
    assert job["error_message"] is None
    assert job["chunks_done"] == job["chunks_total"]
    assert job["result"]["success"] is True
    assert job["transactions_count"] == job["result"]["journalEntriesCreated"] == len(transactions) + len(openings)
    assert job["result"]["opening_balance_entry"] is (len(openings) == 1)

  def test_imported_verifikat_are_migration_commits(self) -> None:
    for entry in _load()["imported"]["entries"]:
      assert entry["status"] == "posted"
      assert entry["source_type"] in {"import", "opening_balance"}
      assert (entry["commit_method"], entry["committed_actor_type"], entry["committed_actor_label"]) == ("migration", "user", "SIE import")
      assert entry["reverses_voucher"] is None
      assert [line["sort_order"] for line in entry["lines"]] == list(range(len(entry["lines"])))

  def test_the_opening_balance_is_its_own_m_series(self) -> None:
    [opening] = [entry for entry in _load()["imported"]["entries"] if entry["source_type"] == "opening_balance"]
    assert (_ref(opening), opening["entry_date"]) == ("M1", "2026-01-01")
    assert opening["description"] == "Ingående balanser från SIE-import"
    assert all(line["line_description"] == opening["description"] for line in opening["lines"])

  @pytest.mark.parametrize("stage", ["imported", "undone"])
  def test_each_series_runs_without_gaps(self, stage: str) -> None:
    numbers: dict[str, list[int]] = defaultdict(list)
    for entry in _load()[stage]["entries"]:
      numbers[entry["voucher_series"]].append(entry["voucher_number"])
    assert all(sorted(series) == list(range(1, len(series) + 1)) for series in numbers.values())

  def test_the_undo_reverses_every_imported_verifikat(self) -> None:
    fixture = _load()
    imported = {_ref(entry): entry for entry in fixture["imported"]["entries"]}
    undone = fixture["undone"]["entries"]
    originals = {_ref(entry): entry for entry in undone if entry["source_type"] != "storno"}
    stornos = [entry for entry in undone if entry["source_type"] == "storno"]
    assert set(originals) == set(imported)
    for ref, original in originals.items():
      assert original["status"] == "reversed"
      assert {key: value for key, value in original.items() if key != "status"} == {key: value for key, value in imported[ref].items() if key != "status"}
    assert sorted(storno["reverses_voucher"] for storno in stornos) == sorted(imported)
    for storno in stornos:
      original = imported[storno["reverses_voucher"]]
      assert storno["voucher_series"] == original["voucher_series"]
      assert storno["status"] == "posted"
      assert storno["entry_date"] == original["entry_date"]
      assert storno["description"] == f"Makulering: {original['description']}"
      assert (storno["commit_method"], storno["committed_actor_type"], storno["committed_actor_label"]) == ("migration", "user", "SIE undo")
      assert [
        (line["sort_order"], line["account_number"], line["debit_amount"], line["credit_amount"], line["line_description"]) for line in storno["lines"]
      ] == [
        (line["sort_order"], line["account_number"], line["credit_amount"], line["debit_amount"], f"Reversal: {line['line_description'] or ''}")
        for line in original["lines"]
      ]

  @pytest.mark.parametrize("item", _all_entries(), ids=_entry_id)
  def test_every_entry_balances(self, item: tuple[str, dict[str, Any]]) -> None:
    _, entry = item
    assert _total(entry, "debit") == _total(entry, "credit")
    assert _total(entry, "debit") > 0

  @pytest.mark.parametrize("item", _all_entries(), ids=_entry_id)
  def test_accounts_and_amounts_are_strings(self, item: tuple[str, dict[str, Any]]) -> None:
    _, entry = item
    for line in entry["lines"]:
      assert isinstance(line["account_number"], str)
      assert line["account_number"].isdigit()
      assert len(line["account_number"]) == 4
      assert isinstance(line["debit_amount"], str)
      assert isinstance(line["credit_amount"], str)
      assert line["currency"] == "SEK"
