"""The recorded VAT, skattekonto and asset postings (tests/pg/posting-parity-tax-assets.fixture.json,
platform.knowledge.09): the quarterly momsredovisning, skattekonto rows, the enskild firma skattekonto transfer, planenlig
avskrivning and disposals, the expected output of the tax and assets posting-parity test. Accounted has no test of its
own for the file; this pins that the copy is a dump the engine can produce: every entry balances, account numbers are
strings, amounts are decimal strings, posted A vouchers rise without repeats, drafts carry no number, and the register's
skattekonto rows, schedules and disposals name the vouchers in the dumps.
"""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).parent.parent / "fixtures" / "posting-parity-tax-assets.fixture.json"


def _load() -> dict[str, Any]:
  return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _entries() -> list[dict[str, Any]]:
  return [entry for dump in _load()["dumps"] for entry in dump["entries"]]


def _voucher(entry: dict[str, Any]) -> str:
  return f"{entry['voucher_series']}{entry['voucher_number']}-{entry['status']}-{entry['entry_date']}"


def _posted() -> dict[int, dict[str, Any]]:
  return {entry["voucher_number"]: entry for entry in _entries() if entry["status"] == "posted"}


def _net(entry: dict[str, Any], account: str) -> Decimal:
  return sum(
    (Decimal(line["debit_amount"]) - Decimal(line["credit_amount"]) for line in entry["lines"] if line["account_number"] == account),
    Decimal(0),
  )


class TestPostingParityTaxAssetsFixture:
  def test_holds_the_recorded_flows(self) -> None:
    fixture = _load()
    assert set(fixture) == {"dumps", "register"}
    assert set(fixture["register"]) == {"skattekonto", "schedules", "assets"}
    dumps = fixture["dumps"]
    assert len(dumps) == 10
    assert all(set(dump) == {"flow", "entries"} for dump in dumps)
    assert all(dump["flow"] and dump["entries"] for dump in dumps)
    assert {dump["flow"].split(":")[0] for dump in dumps} == {"vat", "skattekonto", "skattekonto account", "assets"}

  def test_posted_vouchers_rise_and_drafts_have_no_number(self) -> None:
    entries = _entries()
    assert {entry["voucher_series"] for entry in entries} == {"A"}
    assert {entry["status"] for entry in entries} == {"posted", "draft"}
    posted = [entry["voucher_number"] for entry in entries if entry["status"] == "posted"]
    assert posted == sorted(posted)
    assert len(set(posted)) == len(posted)
    assert all(entry["voucher_number"] == 0 for entry in entries if entry["status"] == "draft")

  @pytest.mark.parametrize("entry", _entries(), ids=_voucher)
  def test_every_entry_balances(self, entry: dict[str, Any]) -> None:
    debit = sum((Decimal(line["debit_amount"]) for line in entry["lines"]), Decimal(0))
    credit = sum((Decimal(line["credit_amount"]) for line in entry["lines"]), Decimal(0))
    assert debit == credit
    assert debit > 0

  @pytest.mark.parametrize("entry", _entries(), ids=_voucher)
  def test_accounts_and_amounts_are_strings(self, entry: dict[str, Any]) -> None:
    assert [line["sort_order"] for line in entry["lines"]] == list(range(len(entry["lines"])))
    for line in entry["lines"]:
      assert isinstance(line["account_number"], str)
      assert line["account_number"].isdigit()
      assert len(line["account_number"]) == 4
      assert isinstance(line["debit_amount"], str)
      assert isinstance(line["credit_amount"], str)
      assert line["currency"] == "SEK"

  def test_vat_settlements_clear_the_vat_accounts(self) -> None:
    settlements = [entry for entry in _entries() if entry["source_type"] == "vat_settlement"]
    assert [entry["description"] for entry in settlements] == ["Momsredovisning Kvartal 1 2026", "Momsredovisning Kvartal 2 2026"]
    for entry in settlements:
      assert _net(entry, "2611") > 0
      assert _net(entry, "2641") < 0
      outcome = _net(entry, "2650") + _net(entry, "1650")
      assert outcome == -(_net(entry, "2611") + _net(entry, "2641") + _net(entry, "3740"))
    to_pay, to_reclaim = settlements
    assert _net(to_pay, "2650") == Decimal("-2000")
    assert _net(to_reclaim, "1650") == Decimal("4750")
    assert _net(to_reclaim, "3740") == Decimal("-0.1")

  def test_skattekonto_rows_name_their_vouchers(self) -> None:
    rows = _load()["register"]["skattekonto"]
    entries = {(entry["voucher_number"], entry["entry_date"]): entry for entry in _entries() if entry["source_type"] == "tax_account"}
    assert len(rows) == len(entries) == 5
    for row in rows:
      entry = entries[(row["voucher_number"], row["date"])]
      assert entry["status"] == row["entry_status"]
      assert entry["description"] == f"Skattekonto: {row['text']}"
      assert _net(entry, "1630") != 0

  def test_skattekonto_transfer_moves_1630_to_2012(self) -> None:
    (transfer,) = [entry for entry in _entries() if entry["source_type"] == "manual"]
    assert transfer["status"] == "draft"
    assert _net(transfer, "2012") == -_net(transfer, "1630") > 0

  def test_schedules_name_their_vouchers(self) -> None:
    posted = _posted()
    schedules = _load()["register"]["schedules"]
    assert len(schedules) == 5
    for schedule in schedules:
      entry = posted[schedule["voucher_number"]]
      assert schedule["name"] in entry["description"]
      assert _net(entry, "7832") == Decimal(schedule["planned"])
      assert entry["lines"][0]["account_number"] == "7832"
      assert entry["lines"][1]["account_number"] == "1229"
      assert entry["lines"][1]["credit_amount"] == entry["lines"][0]["debit_amount"]

  def test_disposals_clear_the_asset(self) -> None:
    posted = _posted()
    register = _load()["register"]
    assets = register["assets"]
    assert {asset["name"] for asset in assets} == {schedule["name"] for schedule in register["schedules"]}
    assert {asset["disposal_type"] for asset in assets if asset["disposal_voucher"] is not None} == {"sale", "scrap"}
    for asset in assets:
      if asset["disposal_voucher"] is None:
        assert (asset["disposed_at"], asset["disposal_type"], asset["proceeds"]) == (None, None, None)
        continue
      entry = posted[asset["disposal_voucher"]]
      assert entry["source_type"] == "system"
      assert entry["entry_date"] == asset["disposed_at"]
      assert entry["description"] == f"Avyttring av tillgång: {asset['name']}"
      assert _net(entry, "1229") == 0
      assert _net(entry, "1930") == Decimal(asset["proceeds"])
      assert _net(entry, "2611") == -Decimal(asset["proceeds_vat"])
      cost = -_net(entry, "1220")
      depreciation = _net(entry, "7832")
      assert _net(entry, "7973") == cost - depreciation - (Decimal(asset["proceeds"]) - Decimal(asset["proceeds_vat"]))
