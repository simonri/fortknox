"""Port of src/lib/bolaget/owner-tax/__tests__/cost-basis.test.ts (6), and the order of the aktiebok entries it reads."""

from decimal import Decimal
from itertools import count
from typing import Any

from api.corporate.owner_tax.cost_basis import CostBasisResult, cost_basis_from_register
from api.corporate.register_state import event_order
from api.corporate.types import ShareEvent

ANNA = "party-anna"
BO = "party-bo"
AS_OF = "2025-12-31"
_numbers = count(1)


def event(**over: Any) -> ShareEvent:
  number = next(_numbers)
  entry: Any = {
    "id": f"ev-{number}",
    "event_number": number,
    "event_date": "2020-01-10",
    "kind": "bildande",
    "share_class_id": "class-a",
    "from_party_id": None,
    "to_party_id": ANNA,
    "range_start": 1,
    "range_end": 1_000,
    "transfer_reason": None,
    "price_total": Decimal(25_000),
    "corrects_event_id": None,
    **over,
  }
  return entry


def transfer(day: str, giver: str, receiver: str, start: int, end: int, reason: str, price: int | None) -> ShareEvent:
  return event(
    event_date=day,
    kind="overlatelse",
    from_party_id=giver,
    to_party_id=receiver,
    range_start=start,
    range_end=end,
    transfer_reason=reason,
    price_total=None if price is None else Decimal(price),
  )


def contribution(**over: Any) -> dict[str, Any]:
  row = {"party_id": ANNA, "kind": "contribution", "conditional": False, "status": "booked", "promised_on": "2025-03-01", "amount": Decimal(40_000)}
  return {**row, **over}


def basis(party_id: str, held: tuple[int, int], events: list[ShareEvent], contributions: list[dict[str, Any]] | None = None) -> CostBasisResult:
  ranges = [{"range_start": held[0], "range_end": held[1]}]
  return cost_basis_from_register(party_id=party_id, held=ranges, events=events, as_of=AS_OF, contributions=contributions or [])


def test_spreads_the_bildande_price_over_the_shares_still_held_after_a_sale_of_some() -> None:
  events = [event(), transfer("2024-06-01", ANNA, BO, 801, 1_000, "kop", 100_000)]
  anna = basis(ANNA, (1, 800), events)
  assert (anna["register_amount"], anna["amount"], anna["complete"], anna["gaps"]) == (20_000, 20_000, True, [])
  bo = basis(BO, (801, 1_000), events)
  assert (bo["register_amount"], bo["complete"]) == (100_000, True)


def test_adds_ovillkorade_tillskott_made_before_the_start_of_the_year_never_villkorade_ones_or_later_ones() -> None:
  contributions = [
    contribution(),
    contribution(conditional=True, amount=Decimal(99_000)),
    contribution(promised_on="2026-02-01", amount=Decimal(77_000)),
    contribution(status="cancelled", amount=Decimal(55_000)),
    contribution(party_id=BO, amount=Decimal(11_000)),
  ]
  result = basis(ANNA, (1, 1_000), [event()], contributions)
  assert (result["register_amount"], result["contributions_amount"], result["amount"], result["complete"]) == (25_000, 40_000, 65_000, True)


def test_a_share_received_as_a_gift_keeps_the_givers_omkostnadsbelopp_incomplete() -> None:
  bo = basis(BO, (1, 500), [event(), transfer("2024-06-01", ANNA, BO, 1, 500, "gava", None)])
  assert (bo["complete"], bo["gaps"]) == (False, ["continuity"])


def test_fondemission_shares_cost_nothing_and_keep_the_figure_complete() -> None:
  issue = event(event_date="2023-05-01", kind="fondemission", range_start=1_001, range_end=2_000, price_total=None)
  result = basis(ANNA, (1, 2_000), [event(), issue])
  assert (result["register_amount"], result["complete"]) == (25_000, True)


def test_an_entry_without_a_price_a_split_or_a_share_no_entry_traces_incomplete() -> None:
  assert basis(ANNA, (1, 1_000), [event(price_total=None)])["gaps"] == ["price_missing"]
  split = event(event_date="2022-01-01", kind="split", to_party_id=None, ratio=2, range_start=None, range_end=None)
  assert "renumbered" in basis(ANNA, (1, 1_000), [event(), split])["gaps"]
  assert basis(ANNA, (1, 1_200), [event()])["gaps"] == ["untraced"]


def test_ignores_a_voided_entry_and_entries_after_the_start_of_the_year() -> None:
  wrong = event(price_total=Decimal(999_999))
  events = [
    wrong,
    event(kind="rattelse", corrects_event_id=wrong["id"], to_party_id=None, range_start=None, range_end=None, price_total=None),
    event(event_date="2020-01-11"),
    transfer("2026-03-01", BO, ANNA, 1, 1_000, "kop", 5_000_000),
  ]
  result = basis(ANNA, (1, 1_000), events)
  assert (result["register_amount"], result["complete"]) == (25_000, True)


def test_entries_are_ordered_by_day_then_number_an_unsaved_one_last_on_its_day() -> None:
  days = {4: "2024-01-01", 2: "2024-01-01", 0: "2024-01-01", 1: "2024-01-02", 9: "2023-12-31"}
  entries = [{"event_number": number, "event_date": day} for number, day in days.items()]
  assert [e["event_number"] for e in sorted(entries, key=event_order)] == [9, 2, 4, 0, 1]
