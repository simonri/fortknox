"""The recorded invoice-payment postings (tests/pg/posting-parity-invoice-payments.fixture.json, platform.knowledge.05):
mark-paid, bank match, kontantfaktura and the reversal hook, the expected output of the invoice-payments posting-parity
test (invoicing.tests.05). Accounted has no test of its own for the file; this pins that the copy is a dump the engine
can produce: every entry balances, account numbers are strings, amounts are decimal strings, the C series runs without
gaps, and every payment and transaction in the register points at a voucher the dumps hold.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-invoice-payments.fixture.json"


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] for entry in dump["entries"]]


def _voucher(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}"


class TestPostingParityInvoicePaymentsFixture:
  def test_holds_the_recorded_flows(self) -> None:
    fixture = _load()
    assert set(fixture) == {"dumps", "register"}
    dumps = fixture["dumps"]
    assert len(dumps) == 24
    assert all(set(dump) == {"flow", "entries"} for dump in dumps)
    assert all(dump["flow"] and dump["entries"] for dump in dumps)
    assert {dump["flow"].split(":")[0] for dump in dumps} == {
      "mark-paid (dashboard)",
      "mark-paid (v1)",
      "mark-paid (staged)",
      "bank match (dashboard)",
      "bank match (v1)",
      "bank match (staged)",
      "kontantfaktura",
      "reversal hook",
    }

  def test_payment_vouchers_run_without_gaps(self) -> None:
    entries = _entries()
    assert {entry["voucher_series"] for entry in entries} == {"A", "C"}
    payments = [entry["voucher_number"] for entry in entries if entry["voucher_series"] == "C"]
    assert payments == list(range(1, len(payments) + 1))
    assert len(payments) == 27

  def test_every_reversed_entry_is_followed_by_its_storno(self) -> None:
    entries = _entries()
    stornos = [entry for entry in entries if entry["source_type"] == "storno"]
    assert [_voucher(entry) for entry in stornos] == ["A2", "A4", "A6", "C23", "C25", "C27"]
    assert all(entry["status"] == "posted" for entry in stornos)
    reversed_entries = [entry for entry in entries if entry["status"] == "reversed"]
    assert [_voucher(entry) for entry in reversed_entries] == ["C22", "C24", "C26"]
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

  def test_register_invoices_add_up(self) -> None:
    invoices = _load()["register"]["invoices"]
    assert [invoice["invoice_number"] for invoice in invoices] == [f"{n:03d}" for n in range(1, 25)]
    for invoice in invoices:
      total = Decimal(invoice["total"])
      assert Decimal(invoice["paid_amount"]) + Decimal(invoice["remaining_amount"]) == total
      expected = "paid" if invoice["remaining_amount"] == "0" else "sent" if invoice["paid_amount"] == "0" else "partially_paid"
      assert invoice["status"] == expected
      assert (invoice["paid_at"] is not None) == (invoice["status"] == "paid")

  def test_register_vouchers_are_in_the_dumps(self) -> None:
    fixture = _load()
    dumped = {f"{_voucher(entry)}:{entry['status']}" for entry in _entries()}
    register = fixture["register"]
    linked = [row["voucher"] for key in ("payments", "transactions") for row in register[key] if row["voucher"]]
    assert linked
    assert set(linked) <= dumped
