"""Port of src/lib/bolaget/__tests__/register-state.test.ts (22): the aktiebok replayed, its notes, corrections and holdings."""

from decimal import Decimal
from itertools import count
from typing import Any

import pytest
from api.corporate.register_state import (
  ReplayResult,
  ShareRegisterError,
  check_correction,
  merge_ranges,
  next_free_share_number,
  replay_share_register,
  summarize_holdings,
)
from api.corporate.types import HoldingRange, ShareClass

A = "class-a"
B = "class-b"


def share_class(id_: str, code: str, votes: Any) -> ShareClass:
  return {
    "id": id_,
    "code": code,
    "name": None,
    "votes_per_share": Decimal(votes),
    "forbehall_samtycke": False,
    "forbehall_forkop": False,
    "forbehall_hembud": code == "A",
    "forbehall_omvandling": False,
    "forbehall_inlosen": False,
    "forbehall_text": None,
    "bolagsordning_reference": None,
  }


CLASSES = [share_class(A, "A", 10), share_class(B, "B", 1)]
_NONE = (
  *("share_class_id", "to_share_class_id", "from_party_id", "to_party_id", "range_start", "range_end", "transfer_reason", "price_total", "ratio"),
  *("aktiebrev_number", "aktiebrev_action", "counterparty_party_id", "note_status", "corrects_event_id", "note"),
)
_numbers = count(1)


def ev(kind: str, on: str, start: int | None = None, end: int | None = None, **fields: Any) -> dict[str, Any]:
  number = next(_numbers)
  row = {"id": f"e{number}", "event_number": number, "kind": kind, "event_date": on, "range_start": start, "range_end": end}
  return {**dict.fromkeys(_NONE), **row, **fields}


def founding() -> list[dict[str, Any]]:
  return [
    ev("bildande", "2020-01-10", 1, 600, to_party_id="anna", share_class_id=A),
    ev("bildande", "2020-01-10", 601, 1000, to_party_id="bo", share_class_id=B),
  ]


def moved(on: str, start: int, end: int, giver: str, receiver: str) -> dict[str, Any]:
  return ev("overlatelse", on, start, end, from_party_id=giver, to_party_id=receiver, share_class_id=A, transfer_reason="kop")


def issued(on: str, start: int, end: int, number: str = "1", **fields: Any) -> dict[str, Any]:
  return ev("aktiebrev", on, start, end, aktiebrev_number=number, aktiebrev_action="issued", **fields)


def pledged(on: str, start: int, end: int, status: str = "open", to: str = "bank") -> dict[str, Any]:
  return ev("pant", on, start, end, counterparty_party_id=to, note_status=status)


def held(share_class_id: str, party_id: str, start: int, end: int) -> HoldingRange:
  return {"share_class_id": share_class_id, "party_id": party_id, "range_start": start, "range_end": end}


def holdings(replay: ReplayResult) -> list[tuple[str, int, int]]:
  return [(r["party_id"], r["range_start"], r["range_end"]) for r in replay["ranges"]]


def notes(replay: ReplayResult) -> list[tuple[str, int, int]]:
  return [(n["kind"], n["range_start"], n["range_end"]) for n in replay["annotations"]]


class TestReplayShareRegister:
  def test_holds_the_founding_shares_in_numerical_order(self) -> None:
    r = replay_share_register(founding())
    assert r["total_shares"] == 1000
    assert r["ranges"] == [held(A, "anna", 1, 600), held(B, "bo", 601, 1000)]

  def test_splits_a_holding_on_a_partial_transfer_and_joins_adjacent_ranges_back(self) -> None:
    events = [*founding(), moved("2021-03-01", 101, 200, "anna", "cia"), moved("2022-03-01", 101, 200, "cia", "anna")]
    split = [("anna", 1, 100), ("cia", 101, 200), ("anna", 201, 600), ("bo", 601, 1000)]
    assert holdings(replay_share_register(events, "2021-12-31")) == split
    assert holdings(replay_share_register(events)) == [("anna", 1, 600), ("bo", 601, 1000)]

  def test_answers_the_register_as_of_a_date_later_entries_do_not_count(self) -> None:
    events = [*founding(), ev("nyemission", "2023-05-01", 1001, 1100, to_party_id="cia", share_class_id=B)]
    assert replay_share_register(events, "2023-04-30")["total_shares"] == 1000
    assert replay_share_register(events, "2023-05-01")["total_shares"] == 1100

  def test_refuses_an_issue_on_numbers_already_held(self) -> None:
    events = [*founding(), ev("nyemission", "2023-05-01", 990, 1100, to_party_id="cia", share_class_id=B)]
    with pytest.raises(ShareRegisterError, match="aktierna 990-1000 finns redan") as refused:
      replay_share_register(events)
    assert (refused.value.code, refused.value.event_number) == ("SHARE_REGISTER_RANGE_TAKEN", events[-1]["event_number"])

  def test_refuses_a_transfer_of_shares_the_transferor_does_not_hold_on_that_date(self) -> None:
    with pytest.raises(ShareRegisterError, match="ägs inte"):
      replay_share_register([*founding(), moved("2021-01-01", 550, 650, "anna", "cia")])

  def test_refuses_a_transfer_dated_before_the_shares_existed(self) -> None:
    with pytest.raises(ShareRegisterError) as refused:
      replay_share_register([*founding(), moved("2019-01-01", 1, 10, "anna", "cia")])
    assert refused.value.code == "SHARE_REGISTER_NOT_HELD"

  def test_cancels_shares_and_converts_a_class(self) -> None:
    cancelled = ev("indragning", "2024-01-01", 901, 1000, from_party_id="bo", share_class_id=B)
    converted = ev("omvandling", "2024-02-01", 1, 100, from_party_id="anna", share_class_id=A, to_share_class_id=B)
    r = replay_share_register([*founding(), cancelled, converted])
    assert r["total_shares"] == 900
    assert r["ranges"][0] == held(B, "anna", 1, 100)

  def test_renumbers_on_a_split_and_a_sammanlaggning(self) -> None:
    events = [*founding(), ev("split", "2024-01-01", ratio=10)]
    split = replay_share_register(events)
    assert split["total_shares"] == 10000
    assert split["ranges"][1] == held(B, "bo", 6001, 10000)
    back = replay_share_register([*events, ev("sammanlaggning", "2024-06-01", ratio=10)])
    assert back["ranges"] == replay_share_register(founding())["ranges"]

  def test_refuses_a_sammanlaggning_a_holding_cannot_be_divided_into(self) -> None:
    with pytest.raises(ShareRegisterError, match="jämnt delbart") as refused:
      replay_share_register([*founding(), ev("sammanlaggning", "2024-01-01", ratio=7)])
    assert refused.value.code == "SHARE_REGISTER_RATIO_MISALIGNED"

  def test_joins_a_holders_adjacent_ranges_before_checking_a_sammanlaggning(self) -> None:
    there_and_back = [moved("2021-01-01", 1, 5, "anna", "cia"), moved("2021-02-01", 1, 5, "cia", "anna")]
    events = [*founding(), *there_and_back, ev("sammanlaggning", "2024-01-01", ratio=2)]
    assert replay_share_register(events)["total_shares"] == 500

  def test_leaves_out_an_entry_a_rattelse_voids(self) -> None:
    wrong = moved("2021-01-01", 1, 10, "anna", "cia")
    fix = ev("rattelse", "2021-02-01", corrects_event_id=wrong["id"], note="Fel köpare")
    assert holdings(replay_share_register([*founding(), wrong, fix])) == [("anna", 1, 600), ("bo", 601, 1000)]

  def test_tracks_an_aktiebrev_a_pant_and_a_nyttjanderatt_through_transfers_and_closes_them(self) -> None:
    right = ev("nyttjanderatt", "2020-03-02", 701, 750, counterparty_party_id="dana", note_status="open", note="Testamente")
    events = [*founding(), issued("2020-02-01", 1, 600), pledged("2020-03-01", 601, 700), right]
    assert notes(replay_share_register(events)) == [("aktiebrev", 1, 600), ("pant", 601, 700), ("nyttjanderatt", 701, 750)]
    returned = ev("aktiebrev", "2021-01-02", 1, 600, aktiebrev_number="1", aktiebrev_action="returned")
    closed = replay_share_register([*events, pledged("2021-01-01", 601, 650, "closed"), returned])
    assert notes(closed) == [("pant", 651, 700), ("nyttjanderatt", 701, 750)]

  def test_refuses_an_aktiebrev_over_shares_of_two_holders_and_closing_a_note_that_is_not_open(self) -> None:
    with pytest.raises(ShareRegisterError, match="flera"):
      replay_share_register([*founding(), issued("2020-02-01", 590, 610)])
    with pytest.raises(ShareRegisterError, match="ingen öppen"):
      replay_share_register([*founding(), pledged("2020-02-01", 1, 10, "closed")])

  def test_drops_the_notes_of_cancelled_shares(self) -> None:
    cancelled = ev("indragning", "2021-01-01", 951, 1000, from_party_id="bo", share_class_id=B)
    r = replay_share_register([*founding(), pledged("2020-03-01", 901, 1000), cancelled])
    assert notes(r) == [("pant", 901, 950)]

  def test_an_entry_not_yet_saved_goes_last_on_its_date(self) -> None:
    """Not in the TS suite: compareEvents."""
    unsaved = ev("overlatelse", "2020-01-10", 1, 10, event_number=0, from_party_id="anna", to_party_id="cia", share_class_id=A)
    assert holdings(replay_share_register([unsaved, *founding()]))[0] == ("cia", 1, 10)


class TestStoredNotesTheHistoryCannotHold:
  @staticmethod
  def stored() -> list[dict[str, Any]]:
    founded = ev("bildande", "2020-01-10", 1, 100, share_class_id=A, to_party_id="anna")
    return [founded, issued("2020-02-01", 1, 100, id="brev-1"), issued("2020-02-01", 1, 100, id="brev-2")]

  def test_raises_on_the_second_of_two_colliding_aktiebrev_when_an_entry_is_checked(self) -> None:
    with pytest.raises(ShareRegisterError) as refused:
      replay_share_register(self.stored())
    assert refused.value.code == "SHARE_REGISTER_NOTE_INVALID"

  def test_answers_the_register_with_the_colliding_entry_left_out_and_named_when_the_stored_history_is_read(self) -> None:
    result = replay_share_register(self.stored(), notes="collect")
    assert result["total_shares"] == 100
    assert [n["event_id"] for n in result["annotations"]] == ["brev-1"]
    (problem,) = result["note_problems"]
    assert (problem["event_id"], problem["kind"], problem["event_date"]) == ("brev-2", "aktiebrev", "2020-02-01")
    assert "Aktiebrev 1 gäller redan" in problem["message"]

  def test_has_nothing_to_name_once_a_rattelse_voids_the_colliding_entry(self) -> None:
    events = [*self.stored(), ev("rattelse", "2026-01-01", corrects_event_id="brev-2", note="Införd två gånger")]
    assert replay_share_register(events, notes="collect")["note_problems"] == []
    assert replay_share_register(events)["total_shares"] == 100

  def test_still_raises_on_holdings_the_history_cannot_hold_whatever_the_notes_do(self) -> None:
    with pytest.raises(ShareRegisterError, match="ägs inte"):
      replay_share_register([*self.stored(), moved("2021-01-01", 1, 10, "bo", "cia")], notes="collect")


def test_check_correction_voids_one_earlier_entry_that_is_not_a_rattelse_once() -> None:
  events = founding()
  check_correction(events, events[0]["id"])
  fix = ev("rattelse", "2021-01-01", corrects_event_id=events[0]["id"], note="x")
  with pytest.raises(ShareRegisterError, match="inte själv är en rättelse"):
    check_correction([*events, fix], fix["id"])
  with pytest.raises(ShareRegisterError, match="redan rättad"):
    check_correction([*events, fix], events[0]["id"])
  with pytest.raises(ShareRegisterError, match="tidigare anteckning"):
    check_correction(events, "nope")


def test_summarize_holdings_weighs_votes_per_class_and_answers_capital_and_votes_in_percent() -> None:
  s = summarize_holdings(replay_share_register(founding())["ranges"], CLASSES)
  assert (s["total_shares"], s["total_votes"]) == (1000, 6400)
  assert [(h["party_id"], h["capital_pct"], h["votes_pct"]) for h in s["holders"]] == [("anna", 60, Decimal("93.75")), ("bo", 40, Decimal("6.25"))]
  assert s["classes"] == [
    {"share_class_id": A, "code": "A", "shares": 600, "votes": 6000},
    {"share_class_id": B, "code": "B", "shares": 400, "votes": 400},
  ]


def test_merge_ranges_joins_adjacent_ranges_of_one_holder_and_class_only() -> None:
  assert merge_ranges([held(A, "x", 6, 10), held(A, "x", 1, 5), held(B, "x", 11, 12)]) == [held(A, "x", 1, 10), held(B, "x", 11, 12)]


def test_next_free_share_number_is_the_one_after_the_highest_held() -> None:
  assert next_free_share_number([]) == 1
  assert next_free_share_number(replay_share_register(founding())["ranges"]) == 1001
