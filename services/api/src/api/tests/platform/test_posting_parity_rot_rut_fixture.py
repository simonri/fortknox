"""The recorded ROT/RUT postings (tests/pg/posting-parity-rot-rut.fixture.json, platform.knowledge.07): begäran settled in
full and in part, bank rows matched to one and to two begäran, a staged settlement approved, refused shares reclaimed and
one reclaim reversed, and a migrated deduction moved from 1510 to 1513 and one such move reversed, the expected output of
the ROT/RUT posting-parity test. Accounted has no test of its own for the file; this pins that the copy is a dump the
engine can produce: every entry balances, account numbers are strings, amounts are decimal strings, the C series runs
without gaps, each storno mirrors the verifikat it reverses, and the begäran and bank rows point at the verifikat that
settled or reclaimed them.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-rot-rut.fixture.json"


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] for entry in dump["entries"]]


def _entry_id(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}-{entry['entry_date']}"


def _total(entry: dict[str, Any], side: str) -> Decimal:
  return sum((Decimal(line[f"{side}_amount"]) for line in entry["lines"]), Decimal(0))


def _by_ref() -> dict[str, dict[str, Any]]:
  return {f"{entry['voucher_series']}{entry['voucher_number']}:{entry['status']}": entry for entry in _entries()}


def _amount_on(entry: dict[str, Any], account: str, side: str) -> Decimal:
  return sum((Decimal(line[f"{side}_amount"]) for line in entry["lines"] if line["account_number"] == account), Decimal(0))


class TestPostingParityRotRutFixture:
  def test_holds_the_recorded_flows(self) -> None:
    fixture = _load()
    assert set(fixture) == {"dumps", "register"}
    assert len(fixture["dumps"]) == 10
    assert all(set(dump) == {"flow", "entries"} and dump["entries"] for dump in fixture["dumps"])
    assert {entry["source_type"] for entry in _entries()} == {"rot_rut_payout", "rot_rut_reclaim", "rot_rut_reclassification", "storno"}
    assert set(fixture["register"]) == {"invoices", "payoutRequests", "transactions"}

  def test_the_c_series_runs_without_gaps(self) -> None:
    entries = _entries()
    assert {entry["voucher_series"] for entry in entries} == {"C"}
    assert [entry["voucher_number"] for entry in entries] == list(range(1, 13))

  def test_stornos_mirror_the_reversed_verifikat(self) -> None:
    entries = _entries()
    stornos = [entry for entry in entries if entry["source_type"] == "storno"]
    reversed_ = [entry for entry in entries if entry["status"] == "reversed"]
    assert [entry["source_type"] for entry in reversed_] == ["rot_rut_reclaim", "rot_rut_reclassification"]
    assert len(stornos) == len(reversed_)
    for original, storno in zip(reversed_, stornos, strict=True):
      assert storno["voucher_number"] == original["voucher_number"] + 1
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

  def test_payouts_clear_the_decided_share_off_1513(self) -> None:
    by_ref = _by_ref()
    requests = _load()["register"]["payoutRequests"]
    settled: dict[str, Decimal] = {}
    for request in requests:
      if request["settlement_voucher"] is None:
        continue
      assert request["status"] in {"paid", "partially_paid"}
      entry = by_ref[request["settlement_voucher"]]
      assert entry["source_type"] == "rot_rut_payout"
      assert request["name"] in entry["description"]
      legs = [line for line in entry["lines"] if line["account_number"] == "1513" and request["name"] in line["line_description"]]
      assert [Decimal(line["credit_amount"]) for line in legs] == [Decimal(request["decided_total"])]
      settled[request["settlement_voucher"]] = settled.get(request["settlement_voucher"], Decimal(0)) + Decimal(request["decided_total"])
    assert settled == {ref: _amount_on(entry, "1513", "credit") for ref, entry in by_ref.items() if entry["source_type"] == "rot_rut_payout"}
    for ref, total in settled.items():
      bank = [line for line in by_ref[ref]["lines"] if line["account_number"] != "1513"]
      assert len(bank) == 1
      assert bank[0]["account_number"] in {"1930", "1940"}
      assert Decimal(bank[0]["debit_amount"]) == total

  def test_reclaims_move_the_refused_share_back_to_the_customer(self) -> None:
    by_ref = _by_ref()
    invoices = {invoice["invoice_number"]: invoice for invoice in _load()["register"]["invoices"]}
    reclaimed = [request for request in _load()["register"]["payoutRequests"] if request["reclaim_voucher"] is not None]
    assert [request["name"] for request in reclaimed] == ["RUT 2026-07", "RUT 2026-08"]
    for request in reclaimed:
      entry = by_ref[request["reclaim_voucher"]]
      assert entry["source_type"] == "rot_rut_reclaim"
      assert entry["description"] == f"Nekat RUT-avdrag från Skatteverket ({request['name']})"
      [item] = request["items"]
      refused = Decimal(item["requested"]) - Decimal(item["decided"])
      assert Decimal(item["reclaimed"]) == refused
      assert _amount_on(entry, "1510", "debit") == _amount_on(entry, "1513", "credit") == refused
      assert all(line["line_description"] == f"Nekat RUT-avdrag faktura {item['invoice_number']}" for line in entry["lines"])
      assert Decimal(invoices[item["invoice_number"]]["deduction_reclaimed_total"]) == refused

  def test_the_reversed_reclaim_leaves_its_begaran_unreclaimed(self) -> None:
    requests = {request["name"]: request for request in _load()["register"]["payoutRequests"]}
    invoices = {invoice["invoice_number"]: invoice for invoice in _load()["register"]["invoices"]}
    request = requests["RUT 2026-09"]
    assert (request["status"], request["reclaim_voucher"], request["items"][0]["reclaimed"]) == ("rejected", None, None)
    assert invoices["009"]["deduction_reclaimed_total"] == "0.00"
    assert _by_ref()["C8:reversed"]["description"] == "Nekat RUT-avdrag från Skatteverket (RUT 2026-09)"

  def test_reclassifications_move_the_migrated_deduction_to_1513(self) -> None:
    by_ref = _by_ref()
    invoices = {invoice["invoice_number"]: invoice for invoice in _load()["register"]["invoices"]}
    for ref, number in (("C10:posted", "V-9001"), ("C11:reversed", "V-9002")):
      entry = by_ref[ref]
      assert entry["source_type"] == "rot_rut_reclassification"
      assert entry["description"] == f"RUT-avdrag faktura {number}, omföring vid systembyte"
      assert _amount_on(entry, "1510", "credit") == _amount_on(entry, "1513", "debit") == Decimal("3750")
      assert invoices[number]["voucher"] is None
    assert invoices["V-9001"]["deduction_total"] == "3750.00"
    assert invoices["V-9002"]["deduction_total"] == "0.00"
    assert all(item["deduction_type"] is None for item in invoices["V-9002"]["items"])

  def test_invoice_deductions_sum_their_items(self) -> None:
    for invoice in _load()["register"]["invoices"]:
      assert Decimal(invoice["deduction_total"]) == sum((Decimal(item["deduction_amount"]) for item in invoice["items"]), Decimal(0))

  def test_bank_rows_point_at_their_settlement(self) -> None:
    by_ref = _by_ref()
    transactions = _load()["register"]["transactions"]
    assert [row["link_basis"] for row in transactions] == ["user_confirmed", "user_confirmed", "agent_proposed_user_approved"]
    for row in transactions:
      entry = by_ref[row["voucher"]]
      assert entry["source_type"] == "rot_rut_payout"
      assert entry["entry_date"] == row["date"]
      assert _amount_on(entry, "1930", "debit") == Decimal(row["amount"])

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
