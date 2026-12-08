"""The recorded supplier invoice postings (tests/pg/posting-parity-supplier-invoices.fixture.json,
platform.knowledge.08): registration, deferred booking, inbox conversion, credit notes, uncredit and the failed-link
rollbacks, the expected output of the supplier invoices posting-parity test. Accounted has no test of its own for the
file; this pins that the copy is a dump the engine can produce: every entry balances, account numbers are strings,
amounts are decimal strings, the D series runs without gaps, every reversed entry is followed by its storno, and every
supplier invoice and underlag in the register points at a voucher the dumps hold.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-supplier-invoices.fixture.json"


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] for entry in dump["entries"]]


def _voucher(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}"


def _swapped(entry: dict[str, Any]) -> list[tuple[str, str, str]]:
  return sorted((line["account_number"], line["credit_amount"], line["debit_amount"]) for line in entry["lines"])


def _lines(entry: dict[str, Any]) -> list[tuple[str, str, str]]:
  return sorted((line["account_number"], line["debit_amount"], line["credit_amount"]) for line in entry["lines"])


class TestPostingParitySupplierInvoicesFixture:
  def test_holds_the_recorded_flows(self) -> None:
    fixture = _load()
    assert set(fixture) == {"dumps", "register"}
    assert set(fixture["register"]) == {"invoices", "documents", "inbox"}
    dumps = fixture["dumps"]
    assert len(dumps) == 11
    assert all(set(dump) == {"flow", "entries"} for dump in dumps)
    assert all(dump["flow"] and dump["entries"] for dump in dumps)
    assert {dump["flow"].split(":")[0] for dump in dumps} == {
      "registration",
      "booking",
      "inbox",
      "credit",
      "uncredit",
      "registration whose invoice link fails",
      "credit whose credit note link fails",
    }

  def test_vouchers_run_without_gaps(self) -> None:
    entries = _entries()
    assert {entry["voucher_series"] for entry in entries} == {"D"}
    assert [entry["voucher_number"] for entry in entries] == list(range(1, 19))

  def test_every_reversed_entry_is_followed_by_its_storno(self) -> None:
    entries = _entries()
    stornos = [entry for entry in entries if entry["source_type"] == "storno"]
    assert [_voucher(entry) for entry in stornos] == ["D13", "D15", "D18"]
    assert all(entry["status"] == "posted" for entry in stornos)
    reversed_entries = [entry for entry in entries if entry["status"] == "reversed"]
    assert [_voucher(entry) for entry in reversed_entries] == ["D12", "D14", "D17"]
    for entry in reversed_entries:
      storno = entries[entries.index(entry) + 1]
      assert storno["source_type"] == "storno"
      assert storno["entry_date"] == entry["entry_date"]
      assert storno["description"] == f"Makulering: {entry['description']}"
      assert _lines(storno) == _swapped(entry)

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

  @pytest.mark.parametrize("entry", _entries(), ids=_voucher)
  def test_entries_book_the_supplier_ledger(self, entry: dict[str, Any]) -> None:
    payables = [line for line in entry["lines"] if line["account_number"] == "2440"]
    assert len(payables) == 1
    side = "debit_amount" if entry["source_type"] == "supplier_credit_note" else "credit_amount"
    if entry["source_type"] == "storno":
      side = "debit_amount" if Decimal(payables[0]["debit_amount"]) else "credit_amount"
    assert Decimal(payables[0][side]) > 0

  def test_reverse_charge_self_assesses_its_moms(self) -> None:
    entry = next(entry for entry in _entries() if _voucher(entry) == "D2")
    payable = next(line for line in entry["lines"] if line["account_number"] == "2440")
    assert (payable["currency"], payable["amount_in_currency"], payable["exchange_rate"]) == ("EUR", "200", "11.5")
    assert Decimal(payable["amount_in_currency"]) * Decimal(payable["exchange_rate"]) == Decimal(payable["credit_amount"])
    lines = {line["account_number"]: line for line in entry["lines"]}
    assert lines["2614"]["credit_amount"] == lines["2645"]["debit_amount"] == "575"
    assert lines["4535"]["debit_amount"] == lines["4598"]["credit_amount"] == "2300"
    assert all(line["currency"] == "SEK" for number, line in lines.items() if number != "2440")

  def test_credit_notes_cancel_their_invoices(self) -> None:
    invoices = {invoice["supplier_invoice_number"]: invoice for invoice in _load()["register"]["invoices"]}
    entries = {_voucher(entry): entry for entry in _entries()}
    notes = [invoice for invoice in invoices.values() if invoice["is_credit_note"]]
    assert [note["supplier_invoice_number"] for note in notes] == ["KF-1007", "KF-1008", "KF-1009", "KF-1011"]
    for note in notes:
      original = invoices[note["credits"]]
      assert note["supplier_invoice_number"] == f"K{original['supplier_invoice_number']}"
      assert note["total"] == original["total"]
      assert Decimal(note["remaining_amount"]) == 0
      if note["status"] == "credited":
        assert original["status"] == "credited"
        assert Decimal(original["remaining_amount"]) == 0
      else:
        assert note["status"] == "reversed"
        assert original["status"] == "registered"
        assert original["remaining_amount"] == original["total"]
      if note["registration_series"]:
        credit = entries[f"{note['registration_series']}{note['registration_voucher']}"]
        registration = entries[f"{original['registration_series']}{original['registration_voucher']}"]
        assert credit["source_type"] == "supplier_credit_note"
        assert _lines(credit) == _swapped(registration)

  def test_register_vouchers_are_in_the_dumps(self) -> None:
    register = _load()["register"]
    dumped = {(_voucher(entry), entry["status"]) for entry in _entries()}
    linked = [
      (f"{row['registration_series']}{row['registration_voucher']}", row["registration_status"]) for row in register["invoices"] if row["registration_series"]
    ]
    assert len(linked) == 13
    assert set(linked) <= dumped
    unlinked = [row["supplier_invoice_number"] for row in register["invoices"] if not row["registration_series"]]
    assert unlinked == ["F-1010", "KF-1011"]
    assert all(row["status"] == "reversed" for row in register["invoices"] if not row["registration_series"])
    vouchers = {_voucher(entry) for entry in _entries()}
    assert {f"{doc['voucher_series']}{doc['voucher_number']}" for doc in register["documents"]} <= vouchers

  def test_underlag_and_inbox_follow_their_invoices(self) -> None:
    register = _load()["register"]
    invoices = {invoice["supplier_invoice_number"]: invoice for invoice in register["invoices"]}
    by_file = {doc["file_name"]: doc for doc in register["documents"]}
    for invoice in invoices.values():
      if invoice["document"]:
        doc = by_file[invoice["document"]]
        assert (doc["voucher_series"], doc["voucher_number"]) == (
          invoice["registration_series"],
          invoice["registration_voucher"],
        )
    for item in register["inbox"]:
      assert invoices[item["converted_to"]]["document"] == item["file_name"]
    assert {doc["link_basis"] for doc in register["documents"]} <= {
      "user_created",
      "system_derived",
      "agent_proposed_user_approved",
    }
