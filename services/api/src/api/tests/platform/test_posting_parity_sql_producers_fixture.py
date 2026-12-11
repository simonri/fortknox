"""The recorded SQL-producer postings (tests/pg/posting-parity-sql-producers.fixture.json, platform.knowledge.08): the
verifikat booked by the SQL functions that post on their own (bulk_book_transactions, match_batch_allocate,
link_invoice_to_voucher, link_supplier_invoice_to_voucher, create_expense_payout_batch,
commit_opening_balance_replacement), the expected output of the SQL-producers posting-parity test. Accounted has no test
of its own for the file; this pins that the copy is a dump those producers can produce: every entry balances, account
numbers are strings, amounts are decimal strings, lines and entries are in the dump's order, each outcome names the
verifikat it booked and agrees with the call that booked it, and the IB correction carries its delta into the next year.
"""

import json
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-sql-producers.fixture.json"


def _dumps() -> list[dict[str, Any]]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))["dumps"]


def _by_fn(fn: str) -> list[dict[str, Any]]:
  return [dump for dump in _dumps() if dump["rpc"][0]["fn"] == fn]


def _all_entries() -> list[tuple[str, dict[str, Any]]]:
  return [(dump["flow"], entry) for dump in _dumps() for entry in dump["entries"]]


def _entry_id(item: tuple[str, dict[str, Any]]) -> str:
  flow, entry = item
  return f"{flow}-{entry['voucher_series']}{entry['voucher_number']}-{entry['entry_date'][:4]}"


def _total(entry: dict[str, Any], side: str) -> Decimal:
  return sum((Decimal(line[f"{side}_amount"]) for line in entry["lines"]), Decimal(0))


def _net(*line_sets: list[dict[str, Any]]) -> dict[str, Decimal]:
  net: Counter[str] = Counter()
  for lines in line_sets:
    for line in lines:
      net[line["account_number"]] += Decimal(str(line["debit_amount"])) - Decimal(str(line["credit_amount"]))
  return {account: amount for account, amount in net.items() if amount}


def _sides(lines: list[dict[str, Any]]) -> Counter[tuple[str, Decimal, Decimal, str | None]]:
  return Counter(
    (line["account_number"], Decimal(str(line["debit_amount"])), Decimal(str(line["credit_amount"])), line.get("line_description")) for line in lines
  )


class TestPostingParitySqlProducersFixture:
  def test_holds_one_call_and_one_outcome_per_flow(self) -> None:
    dumps = _dumps()
    assert len(dumps) == 12
    assert len({dump["flow"] for dump in dumps}) == len(dumps)
    for dump in dumps:
      assert set(dump) == {"flow", "outcomes", "entries", "rpc"}
      assert len(dump["outcomes"]) == len(dump["rpc"]) == 1
      assert dump["outcomes"][0]["ok"] is True
      body = dump["rpc"][0]["body"]
      assert (body["p_company_id"], body["p_user_id"], body["p_actor_type"], body["p_actor_label"]) == ("<company>", "<user>", "user", None)

  def test_entries_and_lines_are_in_dump_order(self) -> None:
    for dump in _dumps():
      keys = [(entry["voucher_series"], entry["voucher_number"]) for entry in dump["entries"]]
      assert keys == sorted(keys)
      for entry in dump["entries"]:
        order = [
          (line["account_number"], Decimal(line["debit_amount"]), Decimal(line["credit_amount"]), line["line_description"] or "") for line in entry["lines"]
        ]
        assert order == sorted(order)

  def test_bulk_book_creates_the_lines_it_was_given(self) -> None:
    for dump in _by_fn("bulk_book_transactions"):
      [outcome] = dump["outcomes"]
      body = dump["rpc"][0]["body"]
      assert body["p_commit_method"] == "bulk_accept"
      assert outcome["linked_tx_count"] == len(body["p_tx_ids"])
      assert outcome["docs_linked"] == 0
      if outcome["mode"] == "link_existing":
        assert dump["entries"] == []
        assert body["p_new_entry"] is None
        assert body["p_existing_journal_entry_id"] is not None
        continue
      assert outcome["mode"] == "create_new"
      assert body["p_existing_journal_entry_id"] is None
      [entry] = dump["entries"]
      assert (entry["voucher_series"], entry["voucher_number"]) == (outcome["voucher_series"], outcome["voucher_number"])
      assert (entry["source_type"], entry["description"]) == ("manual", body["p_new_entry"]["description"])
      assert _sides(entry["lines"]) == _sides(body["p_new_entry"]["lines"])
      assert Decimal(str(outcome["tx_sum"])) == _net(entry["lines"])["1930"]

  def test_match_batch_books_what_it_allocated(self) -> None:
    for dump in _by_fn("match_batch_allocate"):
      [outcome] = dump["outcomes"]
      [entry] = dump["entries"]
      allocations = dump["rpc"][0]["body"]["p_allocations"]
      assert (entry["voucher_series"], entry["voucher_number"]) == (outcome["voucher_series"], outcome["voucher_number"])
      assert outcome["leftover"] == 0
      assert Counter((a["kind"], a["amount"]) for a in outcome["allocations"]) == Counter((a["kind"], a["amount"]) for a in allocations)
      assert all(a["status"] == "paid" and a["remaining_amount"] == 0 for a in outcome["allocations"])
      assert outcome["total_allocated"] == sum(a["amount"] for a in allocations)
      supplier = allocations[0]["kind"] == "supplier_invoice"
      assert (entry["voucher_series"], entry["source_type"]) == (("E", "supplier_invoice_paid") if supplier else ("C", "invoice_paid"))
      assert _net(entry["lines"])["1930"] == (-1 if supplier else 1) * Decimal(outcome["total_allocated"])

  @pytest.mark.parametrize("fn", ["link_invoice_to_voucher", "link_supplier_invoice_to_voucher"])
  def test_voucher_links_book_only_the_kursdifferens(self, fn: str) -> None:
    supplier = fn == "link_supplier_invoice_to_voucher"
    for dump in _by_fn(fn):
      [outcome] = dump["outcomes"]
      assert (outcome["invoiceStatus"], outcome["remainingAmount"], outcome["voucherRemaining"]) == ("paid", 0, 0)
      assert outcome["paidAmount"] == outcome["paymentAmount"]
      if "EUR" not in dump["flow"]:
        assert dump["entries"] == []
        continue
      [entry] = dump["entries"]
      assert entry["description"].startswith("Valutakursdifferens ")
      assert entry["source_type"] == ("supplier_invoice_paid" if supplier else "invoice_paid")
      assert set(_net(entry["lines"])) == ({"2440", "3960"} if supplier else {"1510", "7960"})

  def test_utlagg_payouts_clear_2893_against_the_cash_account(self) -> None:
    for dump in _by_fn("create_expense_payout_batch"):
      [outcome] = dump["outcomes"]
      [entry] = dump["entries"]
      body = dump["rpc"][0]["body"]
      assert entry["voucher_number"] == outcome["voucher_number"]
      assert (entry["source_type"], entry["entry_date"]) == ("expense_payout", body["p_payout_date"])
      assert outcome["claim_count"] == len(body["p_claim_ids"])
      assert entry["description"].endswith(f"({outcome['claim_count']} st)")
      total = Decimal(outcome["total_sek"])
      assert _net(entry["lines"]) == {"2893": total, body["p_cash_account"]: -total}

  def test_the_ib_correction_carries_its_delta_into_the_next_year(self) -> None:
    [dump] = _by_fn("commit_opening_balance_replacement")
    [outcome] = dump["outcomes"]
    body = dump["rpc"][0]["body"]
    entries = {(entry["entry_date"][:4], entry["voucher_number"]): entry for entry in dump["entries"]}
    new_2026, storno_2026 = entries[("2026", 12)], entries[("2026", 13)]
    new_2027, storno_2027 = entries[("2027", 2)], entries[("2027", 3)]
    assert (outcome["voucher_series"], outcome["voucher_number"]) == ("A", 12)
    assert outcome["lines_created"] == len(new_2026["lines"])
    assert outcome["total_debit"] == outcome["total_credit"] == _total(new_2026, "debit")
    assert outcome["cascade"] == {"corrected": ["2027"], "skipped": 0}
    for new, storno, old_number in ((new_2026, storno_2026, 11), (new_2027, storno_2027, 1)):
      assert (new["source_type"], storno["source_type"]) == ("opening_balance", "storno")
      assert new["description"].endswith(f"rättelse av A{old_number})")
      assert storno["reverses_voucher"] == old_number
      assert storno["description"] == "Makulering: Ingående balanser"
      assert storno["entry_date"] == new["entry_date"]
      assert all(line["line_description"].startswith("Reversal: IB ") for line in storno["lines"])
    rattelse = [line for line in new_2027["lines"] if line["line_description"].startswith("IB-rättelse ")]
    carried = [line for line in new_2027["lines"] if not line["line_description"].startswith("IB-rättelse ")]
    assert rattelse
    assert _net(rattelse) == _net(new_2026["lines"], storno_2026["lines"])
    assert _net(carried, storno_2027["lines"]) == {}
    assert (body["p_description"], body["p_entry_date"], body["p_voucher_series"]) == (new_2027["description"], new_2027["entry_date"], "A")
    assert _sides(new_2027["lines"]) == _sides(body["p_lines"])

  @pytest.mark.parametrize("item", _all_entries(), ids=_entry_id)
  def test_every_entry_balances(self, item: tuple[str, dict[str, Any]]) -> None:
    _, entry = item
    assert entry["status"] == "posted"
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
      assert line["dimensions"] == {}
