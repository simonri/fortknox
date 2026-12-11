"""The recorded supplier payment and bank booking postings (tests/pg/posting-parity-supplier-payments.fixture.json,
platform.knowledge.09): mark-paid, bank match, book, uncategorize and book-direct, the expected output of the supplier
payments posting-parity test (purchasing.tests.04). Accounted has no test of its own for the file; this pins that the
copy is a dump the engine can produce: every entry balances, account numbers are strings, amounts are decimal
strings, the E series runs without gaps, every reversed entry is followed by its storno, payments clear 2440 for what
the register says was paid, and every voucher the register names is in the dumps.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-supplier-payments.fixture.json"


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] for entry in dump["entries"]]


def _voucher(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}"


def _lines(entry: dict[str, Any]) -> list[tuple[str, str, str]]:
  return sorted((line["account_number"], line["debit_amount"], line["credit_amount"]) for line in entry["lines"])


def _swapped(entry: dict[str, Any]) -> list[tuple[str, str, str]]:
  return sorted((line["account_number"], line["credit_amount"], line["debit_amount"]) for line in entry["lines"])


def _by_account(entry: dict[str, Any]) -> dict[str, dict[str, Any]]:
  return {line["account_number"]: line for line in entry["lines"]}


class TestPostingParitySupplierPaymentsFixture:
  def test_holds_the_recorded_flows(self) -> None:
    fixture = _load()
    assert set(fixture) == {"dumps", "register"}
    assert set(fixture["register"]) == {"invoices", "payments", "transactions", "inbox", "documents"}
    dumps = fixture["dumps"]
    assert len(dumps) == 17
    assert all(set(dump) == {"flow", "entries"} for dump in dumps)
    assert all(dump["flow"] and dump["entries"] for dump in dumps)
    assert {dump["flow"].split(" ")[0] for dump in dumps} == {"mark-paid", "bank", "book", "uncategorize", "book-direct"}

  def test_payment_vouchers_run_without_gaps(self) -> None:
    payments = [entry for entry in _entries() if entry["voucher_series"] == "E"]
    assert [entry["voucher_number"] for entry in payments] == list(range(1, 10))
    assert {entry["source_type"] for entry in payments} == {"supplier_invoice_paid", "supplier_invoice_cash_payment"}
    assert [_voucher(entry) for entry in payments if entry["status"] != "posted"] == ["E5"]
    assert next(entry for entry in payments if _voucher(entry) == "E5")["status"] == "cancelled"
    bank = [entry["voucher_number"] for entry in _entries() if entry["voucher_series"] == "A"]
    assert bank == sorted(bank)
    assert len(set(bank)) == len(bank)

  def test_every_reversed_entry_is_followed_by_its_storno(self) -> None:
    entries = _entries()
    reversed_entries = [entry for entry in entries if entry["status"] == "reversed"]
    assert [_voucher(entry) for entry in reversed_entries] == ["A5", "A13"]
    for entry in reversed_entries:
      storno = entries[entries.index(entry) + 1]
      assert storno["source_type"] == "storno"
      assert storno["status"] == "posted"
      assert storno["entry_date"] == entry["entry_date"]
      assert storno["description"] == f"Makulering: {entry['description']}"
      assert _lines(storno) == _swapped(entry)
    stornos = [entry for entry in entries if entry["source_type"] == "storno"]
    assert all(entry["description"].startswith("Makulering: ") for entry in stornos)
    assert [_voucher(entry) for entry in stornos] == ["A2", "A6", "A8", "A10", "A14"]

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
      assert line["amount_in_currency"] is None or isinstance(line["amount_in_currency"], str)

  @pytest.mark.parametrize("entry", [entry for entry in _entries() if entry["voucher_series"] == "E"], ids=_voucher)
  def test_payments_are_paid_from_the_bank(self, entry: dict[str, Any]) -> None:
    lines = _by_account(entry)
    assert Decimal(lines["1930"]["debit_amount"]) == 0
    assert Decimal(lines["1930"]["credit_amount"]) > 0
    if entry["source_type"] == "supplier_invoice_cash_payment":
      assert "2440" not in lines
      assert Decimal(lines["2641"]["debit_amount"]) > 0
    else:
      assert Decimal(lines["2440"]["debit_amount"]) > 0

  def test_register_payments_clear_their_vouchers(self) -> None:
    register = _load()["register"]
    entries = {f"{_voucher(entry)}:{entry['status']}": entry for entry in _entries()}
    invoices = {invoice["supplier_invoice_number"]: invoice for invoice in register["invoices"]}
    assert len(register["payments"]) == 8
    for payment in register["payments"]:
      invoice = invoices[payment["supplier_invoice_number"]]
      assert payment["voucher"] == invoice["payment_voucher"]
      assert payment["currency"] == invoice["currency"]
      assert payment["transaction"] == invoice["transaction"]
      lines = _by_account(entries[payment["voucher"]])
      paid = lines["1930"]["credit_amount"]
      if payment["currency"] == "SEK":
        assert payment["exchange_rate_difference"] == "0"
        settled = lines["2440"]["debit_amount"] if "2440" in lines else paid
        assert settled == payment["amount"]
      else:
        assert Decimal(paid) - Decimal(lines["2440"]["debit_amount"]) == -Decimal(payment["exchange_rate_difference"])
        assert lines["7960"]["debit_amount"] == "11.4"

  def test_invoice_status_follows_its_payments(self) -> None:
    invoices = _load()["register"]["invoices"]
    paid = {row["supplier_invoice_number"]: row for row in _load()["register"]["payments"]}
    for invoice in invoices:
      if invoice["status"] == "paid":
        assert Decimal(invoice["remaining_amount"]) == 0
        assert invoice["paid_at"].startswith(paid[invoice["supplier_invoice_number"]]["payment_date"])
        assert invoice["paid_amount"] == paid[invoice["supplier_invoice_number"]]["amount"]
      elif invoice["status"] == "partially_paid":
        assert invoice["paid_at"] is None
        assert Decimal(invoice["remaining_amount"]) > 0
        assert invoice["paid_amount"] == paid[invoice["supplier_invoice_number"]]["amount"]
      else:
        assert invoice["status"] == "registered"
        assert invoice["supplier_invoice_number"] not in paid
        assert invoice["payment_voucher"] is None
        assert Decimal(invoice["paid_amount"]) == 0

  def test_register_vouchers_are_in_the_dumps(self) -> None:
    register = _load()["register"]
    dumped = {f"{_voucher(entry)}:{entry['status']}" for entry in _entries()}
    named = [
      *(row["payment_voucher"] for row in register["invoices"]),
      *(row["voucher"] for row in register["payments"]),
      *(row["voucher"] for row in register["transactions"]),
      *(row["voucher"] for row in register["inbox"]),
      *(row["voucher"] for row in register["documents"]),
    ]
    assert {voucher for voucher in named if voucher} <= dumped

  def test_transactions_match_their_vouchers(self) -> None:
    register = _load()["register"]
    entries = {f"{_voucher(entry)}:{entry['status']}": entry for entry in _entries()}
    invoices = {invoice["supplier_invoice_number"]: invoice for invoice in register["invoices"]}
    for row in register["transactions"]:
      if row["voucher"] is None:
        assert row["link_basis"] is None
        assert row["supplier_invoice"] is None
        continue
      bank = _by_account(entries[row["voucher"]])["1930"]
      amount = Decimal(row["amount"])
      if row["currency"] == "SEK":
        assert Decimal(bank["credit_amount"]) - Decimal(bank["debit_amount"]) == -amount
      else:
        assert (bank["currency"], Decimal(bank["amount_in_currency"])) == (row["currency"], amount)
      if row["supplier_invoice"]:
        invoice = invoices[row["supplier_invoice"]]
        assert (invoice["payment_voucher"], invoice["transaction"]) == (row["voucher"], row["description"])

  def test_inbox_and_underlag_follow_their_vouchers(self) -> None:
    register = _load()["register"]
    documents = {doc["file_name"]: doc for doc in register["documents"]}
    descriptions = {row["description"] for row in register["transactions"]}
    for item in register["inbox"]:
      assert documents[item["file_name"]]["voucher"] == item["voucher"]
      assert item["matched_transaction"] is None or item["matched_transaction"] in descriptions
    assert all((doc["voucher"] is None) == (doc["link_basis"] is None) for doc in documents.values())
