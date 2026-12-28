"""The booking guards' own rules: which rows the ledger holds, the line the direct search looks for, and the wording of the refusals
(__tests__/skattekonto-booking-batch.test.ts). The guards over a real ledger: test_skattekonto_booking.py and
test_skattekonto_summarised_verifikat.py."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.common.skatteverket_types import SkattekontoLedgerTwin
from api.skatteverket.skattekonto_booking import build_skattekonto_entry, counter_line_of
from api.skatteverket.skattekonto_direct import CounterLine
from api.skatteverket.skattekonto_ledger_guard import LedgerHolding, cover_info, ledger_cover_message, ledger_direct_message
from api.skatteverket.skattekonto_rules import CounterAccount


def verifikat(series: str, number: int, on: str, amount: str) -> dict[str, Any]:
  entry = {"journal_entry_id": f"je-{number}", "voucher_series": series, "voucher_number": number, "entry_date": on}
  return {**entry, "description": "Skattekonto", "status": "posted", "open_amount": Decimal(amount)}


def cover(*row_ids: str, kind: str = "ledger_agrees") -> dict[str, Any]:
  rows = {"event_ids": list(row_ids), "event_count": len(row_ids), "event_total": Decimal("-12345.50")}
  return {"account_number": "1630", "through_date": "2026-12-31", "kind": kind, **rows, "entries": [verifikat("B", 1, "2026-12-31", "37887.25")]}


def holding(covered: list[str], planned: list[str], account: str = "1630") -> LedgerHolding:
  hold = {
    "entry": verifikat("B", 7, "2027-02-28", "-2"),
    "event_ids": planned,
    "total": Decimal(-2),
    "from_date": "2027-02-28",
    "to_date": "2027-03-12",
  }
  return LedgerHolding(account, cover(*covered) if covered else None, dict.fromkeys(planned, hold))


class TestHolding:
  def test_holds_no_other_row(self) -> None:
    assert holding(["a"], ["b"]).hold_of("c") is None
    assert holding([], []).hold_of("a") is None

  def test_answers_the_cover_or_the_plan(self) -> None:
    held = holding(["a"], ["b"])
    covered, planned = held.hold_of("a"), held.hold_of("b")
    assert covered
    assert planned
    assert (covered["kind"], covered["through_date"]) == ("ledger_agrees", "2026-12-31")
    assert (planned["kind"], planned["through_date"], planned["event_ids"]) == ("planned_link", "2027-03-12", ["b"])

  def test_a_row_both_covered_and_planned_gets_the_one_verifikat(self) -> None:
    held = holding(["a"], ["a"]).hold_of("a")
    assert held
    assert (held["kind"], held["event_count"], held["entries"][0]["voucher_number"]) == ("planned_link", 1, 7)

  @pytest.mark.parametrize("account", ["1630", "2012"])
  def test_names_the_companys_skattekonto_account(self, account: str) -> None:
    held = holding([], ["b"], account).hold_of("b")
    assert held
    assert held["account_number"] == account
    assert f"på konto {account}" in ledger_cover_message(held)

  def test_holds_several_rows_only_when_every_one_is_held(self) -> None:
    held = holding(["a"], ["b"])
    assert held.hold_of_all(["a", "b"])
    assert held.hold_of_all(["a", "c"]) is None
    assert held.hold_of_all([]) is None


class TestCoverMessage:
  def test_names_the_proof_it_has(self) -> None:
    message = ledger_cover_message(cover_info(cover("a", "b", "c", kind="events_equal")))
    assert "motsvarar exakt de 3 obokförda händelserna t.o.m. 2026-12-31" in message
    assert "Bokför ändå bara om händelsen verkligen saknas i bokföringen." in message
    assert "den obokförda händelsen" in ledger_cover_message(cover_info(cover("a", kind="events_equal")))
    assert "Konto 1630 stämmer redan med Skatteverket per 2026-12-31" in ledger_cover_message(cover_info(cover("a")))


class TestCounterLine:
  def line(self, belopp: int, counter: CounterAccount, account: str = "1630") -> CounterLine | None:
    event = {"id": "r1", "transaktionsdatum": "2026-02-13", "transaktionstext": "Inbetalning bokförd 260212", "belopp_skatteverket": Decimal(belopp)}
    return counter_line_of(build_skattekonto_entry(event, counter, account), account)

  def test_is_in_ledger_sign(self) -> None:
    assert self.line(60400, CounterAccount("1930", "Inbetalning")) == CounterLine("1930", Decimal(-60400))
    assert self.line(-17637, CounterAccount("2650", "Moms"), "2012") == CounterLine("2650", Decimal(17637))
    assert self.line(60400, CounterAccount("1930", "Inbetalning"), "2012") == CounterLine("1930", Decimal(-60400))

  def test_leaves_the_rounding_out(self) -> None:
    assert self.line(1001, CounterAccount("1650", "Momsfordran", ore_rounding=Decimal(1))) == CounterLine("1650", Decimal(-1000))


class TestDirectMessage:
  def test_says_what_the_verifikat_books(self) -> None:
    holder: SkattekontoLedgerTwin = {
      "journal_entry_id": "j",
      "voucher_series": "A",
      "voucher_number": 172,
      "entry_date": "2026-09-02",
      "description": "",
      "status": "posted",
    }
    unnumbered: SkattekontoLedgerTwin = {**holder, "voucher_number": 0, "entry_date": "2026-09-05"}
    payment = ledger_direct_message([holder], CounterLine("1930", Decimal(-618)), "1630")
    assert re.search(r"verifikat A172 \(2026-09-02\) bokför redan betalningen, 618,00\s*kr på konto 1930, utan någon rad på konto 1630", payment)
    tax = ledger_direct_message([holder, unnumbered], CounterLine("2510", Decimal(618)), "2012")
    assert re.search(
      r"verifikat A172 \(2026-09-02\) och ett utkast \(2026-09-05\) bokför redan 618,00\s*kr på konto 2510 direkt mot banken, utan någon rad på konto 2012",
      tax,
    )
