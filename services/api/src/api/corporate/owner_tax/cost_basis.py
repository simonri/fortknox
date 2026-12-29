"""The omkostnadsbelopp of the shares an owner holds at the start of an inkomstår, as far as the aktiebok and the tillskott register
tell it (port of src/lib/bolaget/owner-tax/cost-basis.ts).

For each share the owner holds, the latest aktiebok entry that gave it to them says what it cost: the price of the entry spread over its
shares (bildande, nyemission, a purchase), nothing for a fondemission share. Two things the aktiebok cannot answer make the figure
incomplete, and the owner enters their own omkostnadsbelopp instead (k10_owner_inputs):

- a share received by gift, inheritance, will or bodelning keeps the giver's omkostnadsbelopp, which is not in this company's books;
- an entry without a price, a split or sammanläggning (the share numbers changed), or a share no entry traces.

Ovillkorade aktieägartillskott the owner made before the start of the year are added (SKV 292: an ovillkorat tillskott adds to the
omkostnadsbelopp, a villkorat one does not). Pure: no I/O."""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, Literal, TypedDict

from api.corporate.register_state import event_order, voided_event_ids
from api.corporate.types import RENUMBER_KINDS, ShareEvent, TransferReason
from api.money import round_ore, sum_ore, to_double

# The entries that give shares to a holder.
_ACQUIRING_KINDS: Final = frozenset({"bildande", "nyemission", "fondemission", "overlatelse"})
# Transfers where the receiver takes over the giver's omkostnadsbelopp.
_CONTINUITY_REASONS: Final[tuple[TransferReason, ...]] = ("gava", "arv", "testamente", "bodelning")

type CostBasisGap = Literal["continuity", "price_missing", "renumbered", "untraced"]
COST_BASIS_GAP_TEXT_SV: Final[dict[CostBasisGap, str]] = {
  "continuity": "Aktier som fåtts genom gåva, arv, testamente eller bodelning behåller den tidigare ägarens omkostnadsbelopp, som inte finns i "
  + "bolagets bokföring.",
  "price_missing": "En anteckning i aktieboken saknar pris.",
  "renumbered": "Aktierna har delats eller lagts samman, så anskaffningen kan inte följas per aktienummer.",
  "untraced": "Några aktier kan inte följas till en anteckning i aktieboken.",
}


class CostBasisPart(TypedDict):
  event_number: int
  event_date: str
  kind: str
  shares: int
  amount: Decimal


class CostBasisResult(TypedDict):
  # From the aktiebok entries the owner's shares trace to.
  register_amount: Decimal
  # Ovillkorade tillskott before the start of the year.
  contributions_amount: Decimal
  amount: Decimal
  complete: bool
  gaps: list[CostBasisGap]
  parts: list[CostBasisPart]


type _Interval = tuple[int, int]


def _intersect_count(held: Iterable[_Interval], start: int, end: int) -> int:
  return sum(max(0, min(e, end) - max(s, start) + 1) for s, e in held)


def _subtract_interval(held: Iterable[_Interval], start: int, end: int) -> list[_Interval]:
  out: list[_Interval] = []
  for s, e in held:
    if e < start or s > end:
      out.append((s, e))
      continue
    if s < start:
      out.append((s, start - 1))
    if e > end:
      out.append((end + 1, e))
  return out


def _entry_cost(event: ShareEvent, shares: int, size: int) -> Decimal | CostBasisGap:
  """What `shares` of the entry's `size` shares cost, or why the aktiebok cannot say."""
  if event["kind"] == "fondemission":
    return Decimal(0)
  if event["kind"] == "overlatelse" and event["transfer_reason"] in _CONTINUITY_REASONS:
    return "continuity"
  if event["price_total"] is None:
    return "price_missing"
  return round_ore(to_double(event["price_total"]) * shares / size)


def cost_basis_from_register(
  *, party_id: str, held: Sequence[Mapping[str, Any]], events: Sequence[ShareEvent], as_of: str, contributions: Sequence[Mapping[str, Any]]
) -> CostBasisResult:
  """The owner's omkostnadsbelopp at `as_of` (the last day before the inkomstår): `held` is the owner's ranges in the aktiebok replayed to
  that day, `events` every aktiebok entry, `contributions` the tillskott register {party_id, kind, conditional, status, promised_on,
  amount}."""
  voided = voided_event_ids(events)
  valid = sorted((e for e in events if e["kind"] != "rattelse" and e["id"] not in voided and e["event_date"] <= as_of), key=event_order)
  # A dict for its order: each gap once, as found.
  gaps: dict[CostBasisGap, None] = {}
  if any(e["kind"] in RENUMBER_KINDS for e in valid):
    gaps["renumbered"] = None

  remaining: list[_Interval] = [(r["range_start"], r["range_end"]) for r in held]
  parts: list[CostBasisPart] = []
  for e in reversed(valid):
    if not remaining:
      break
    start, end = e["range_start"], e["range_end"]
    if e["kind"] not in _ACQUIRING_KINDS or e["to_party_id"] != party_id or start is None or end is None:
      continue
    shares = _intersect_count(remaining, start, end)
    if shares == 0:
      continue
    remaining = _subtract_interval(remaining, start, end)
    cost = _entry_cost(e, shares, end - start + 1)
    if isinstance(cost, str):
      gaps[cost] = None
      cost = Decimal(0)
    parts.append({"event_number": e["event_number"], "event_date": e["event_date"], "kind": e["kind"], "shares": shares, "amount": cost})
  if remaining:
    gaps["untraced"] = None

  register_amount = sum_ore(p["amount"] for p in parts)
  contributions_amount = sum_ore(
    c["amount"]
    for c in contributions
    if c["party_id"] == party_id and c["kind"] == "contribution" and not c["conditional"] and c["status"] != "cancelled" and c["promised_on"] <= as_of
  )
  return {
    "register_amount": register_amount,
    "contributions_amount": contributions_amount,
    "amount": sum_ore((register_amount, contributions_amount)),
    "complete": not gaps,
    "gaps": list(gaps),
    "parts": parts[::-1],
  }
