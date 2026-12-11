"""The recorded invoice postings (tests/pg/posting-parity-invoices.fixture.json, platform.knowledge.05): issue, deferred
booking, self-billing, credit notes, kontantmetoden and the reversal hook, the expected output of the invoices
posting-parity test (invoicing.tests.05). Accounted has no test of its own for the file; this pins that the copy is a
dump the engine can produce: every entry balances, account numbers are strings, amounts are decimal strings, the B and
C series run without gaps, and every invoice, credit note and payment in the register points at a voucher the dumps
hold.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-invoices.fixture.json"


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] for entry in dump["entries"]]


def _voucher(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}"


class TestPostingParityInvoicesFixture:
  def test_holds_the_recorded_flows(self) -> None:
    fixture = _load()
    assert set(fixture) == {"dumps", "register"}
    assert set(fixture["register"]) == {"invoices", "payments", "payoutRequests"}
    dumps = fixture["dumps"]
    assert len(dumps) == 13
    assert all(set(dump) == {"flow", "entries"} for dump in dumps)
    assert all(dump["flow"] and dump["entries"] for dump in dumps)
    assert {dump["flow"].split(":")[0] for dump in dumps} == {
      "issue",
      "booking",
      "self-billing",
      "credit",
      "kontantmetoden",
      "reversal hook",
    }

  def test_vouchers_run_without_gaps(self) -> None:
    entries = _entries()
    assert {entry["voucher_series"] for entry in entries} == {"B", "C"}
    invoices = [entry["voucher_number"] for entry in entries if entry["voucher_series"] == "B"]
    payments = [entry["voucher_number"] for entry in entries if entry["voucher_series"] == "C"]
    assert invoices == list(range(1, 17))
    assert payments == list(range(1, 6))

  def test_every_reversed_entry_is_followed_by_its_storno(self) -> None:
    entries = _entries()
    stornos = [entry for entry in entries if entry["source_type"] == "storno"]
    assert [_voucher(entry) for entry in stornos] == ["C3", "C5"]
    assert all(entry["status"] == "posted" for entry in stornos)
    reversed_entries = [entry for entry in entries if entry["status"] == "reversed"]
    assert [_voucher(entry) for entry in reversed_entries] == ["C2", "C4"]
    for entry in reversed_entries:
      storno = entries[entries.index(entry) + 1]
      assert storno["source_type"] == "storno"
      assert storno["description"] == f"Makulering: {entry['description']}"
      swapped = sorted((line["account_number"], line["credit_amount"], line["debit_amount"]) for line in entry["lines"])
      assert sorted((line["account_number"], line["debit_amount"], line["credit_amount"]) for line in storno["lines"]) == swapped

  @pytest.mark.parametrize("entry", _entries(), ids=_voucher)
  def test_every_entry_balances(self, entry: dict[str, Any]) -> None:
    debit = sum((Decimal(line["debit_amount"]) for line in entry["lines"]), Decimal(0))
    credit = sum((Decimal(line["credit_amount"]) for line in entry["lines"]), Decimal(0))
    assert debit == credit
    assert debit > 0

  @pytest.mark.parametrize("entry", _entries(), ids=_voucher)
  def test_accounts_and_amounts_are_strings(self, entry: dict[str, Any]) -> None:
    for line in entry["lines"]:
      assert isinstance(line["account_number"], str)
      assert line["account_number"].isdigit()
      assert len(line["account_number"]) == 4
      assert isinstance(line["debit_amount"], str)
      assert isinstance(line["credit_amount"], str)

  def test_credit_notes_cancel_their_invoices(self) -> None:
    invoices = {invoice["invoice_number"]: invoice for invoice in _load()["register"]["invoices"]}
    credit_notes = [invoice for invoice in invoices.values() if invoice["credits"]]
    assert [invoice["invoice_number"] for invoice in credit_notes] == ["KR-007", "KR-008", "KR-009", "KR-010"]
    for note in credit_notes:
      original = invoices[note["credits"]]
      assert note["invoice_number"] == f"KR-{original['invoice_number']}"
      assert original["status"] == "credited"
      assert Decimal(note["total"]) == -Decimal(original["total"])
      assert Decimal(original["remaining_amount"]) == 0

  def test_register_vouchers_are_in_the_dumps(self) -> None:
    fixture = _load()
    dumped = {(_voucher(entry), entry["status"]) for entry in _entries()}
    register = fixture["register"]
    linked = [
      (f"{row['voucher_series']}{row['voucher_number']}", row["voucher_status"])
      for key in ("invoices", "payments")
      for row in register[key]
      if row["voucher_series"]
    ]
    assert len(linked) == 17
    assert set(linked) <= dumped
