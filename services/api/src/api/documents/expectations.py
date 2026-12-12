"""What the Inkorg expects to arrive (src/lib/inkorg/expectations.ts, documents.api.06).

Ported early by documents.api.04, for GET /inkorg/expectations: the wire shapes, the horizon, Väntas senare
(upcoming_expectations) and På väg (purchases_on_the_way) with the helpers they read. Finding the patterns in the
company's history (detectCadence, findPatterns, expectationsFrom and the rest) is documents.api.06's, in this module.

A PatternExpectation is a dict with the TS fields in snake_case: key, kind ('bank' | 'supplier'), name, supplier_id,
bank_keys, fit ({cadence, months, days, window_days, weak}), occurrences, events, last_seen, next ({expected, from,
to}), amount ({usual, min, max} | None), door, portal ({vendor, url} | None), wait_days.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso
from api.common.zod import js_trim
from api.documents.core_receipt_matcher import normalize_for_match
from api.documents.intake_sources import IntakeSourceId
from api.parties.collation import sv_key

# Väntas senare looks this many days ahead.
HORIZON_DAYS = 45

type Cadence = Literal["monthly", "quarterly", "yearly"]
type ExpectedDoor = IntakeSourceId | Literal["portal"]

# The doors that deliver by themselves: nobody has to fetch, forward or upload anything.
ON_THE_WAY_DOORS: tuple[str, ...] = ("peppol", "intake_email")
type OnTheWayDoor = Literal["peppol", "intake_email"]

type PatternExpectation = Mapping[str, Any]


def is_on_the_way_door(door: str | None) -> bool:
  return door is not None and door in ON_THE_WAY_DOORS


class Expectation(TypedDict, total=False):
  key: str
  counterparty: str
  supplier_id: str | None
  cadence: Cadence
  # YYYY-MM-DD, and the window either side of it.
  expected_on: str
  window_from: str
  window_to: str
  # Kronor. None when no amount in SEK is known.
  amount: Mapping[str, Any] | None
  door: str | None
  portal: Mapping[str, str] | None
  last_seen: str
  # Distinct billing dates the cadence was read from.
  occurrences: int
  # The vendor's own icon from our logos bucket (lib/vendor-logos), when one is stored.
  logo_url: str | None


class PurchaseOnTheWay(TypedDict):
  """A purchase under Saknar underlag whose document is on its way."""

  transaction_id: str
  expectation_key: str
  counterparty: str
  door: OnTheWayDoor
  # The last day it is still on its way; after it the purchase needs a person again.
  expected_by: str


class ExpectationsResponse(TypedDict):
  horizon_days: int
  expectations: list[Expectation]
  on_the_way: list[PurchaseOnTheWay]


def bank_key_of(row: Mapping[str, Any]) -> str | None:
  """The bank text a row is grouped by: its merchant, else its text, folded the way the matcher folds names."""
  merchant = js_trim(row["merchant_name"]) if row.get("merchant_name") is not None else ""
  description = js_trim(row["description"]) if row.get("description") is not None else ""
  descriptor = merchant or description
  if not descriptor:
    return None
  return normalize_for_match(descriptor) or None


def _to_wire(e: PatternExpectation) -> Expectation:
  return {
    "key": e["key"],
    "counterparty": e["name"],
    "supplier_id": e["supplier_id"],
    "cadence": e["fit"]["cadence"],
    "expected_on": e["next"]["expected"],
    "window_from": e["next"]["from"],
    "window_to": e["next"]["to"],
    "amount": e["amount"],
    "door": e["door"],
    "portal": e["portal"],
    "last_seen": e["last_seen"],
    "occurrences": e["events"],
  }


async def upcoming_expectations(
  session: AsyncSession, expectations: Sequence[PatternExpectation], today: str, horizon_days: int = HORIZON_DAYS
) -> list[Expectation]:
  """Väntas senare: the next document from each regular counterparty, when it is due within the horizon and its
  window has not passed (a late one is not "later", and this change says nothing about lateness). A bank series whose
  rows also paid a supplier's invoices gives way to that supplier, so one counterparty is listed once, under its own
  name. Soonest first, then by name as localeCompare(…, 'sv') orders it (the session ranks the names)."""
  until = add_days_iso(today, horizon_days)
  supplier_bank_keys = {k for e in expectations if e["kind"] == "supplier" for k in e["bank_keys"]}
  due = [e for e in expectations if e["next"]["to"] >= today and e["next"]["expected"] <= until]
  listed = [e for e in due if not (e["kind"] == "bank" and any(k in supplier_bank_keys for k in e["bank_keys"]))]
  name_rank = await sv_key((e["name"] for e in listed), session)
  listed.sort(key=lambda e: (e["next"]["expected"], name_rank(e["name"])))
  return [_to_wire(e) for e in listed]


def _name_in_bank_text(name: str, bank_key: str) -> bool:
  """Every word of the supplier's name stands in the bank's text ("Vattenfall AB" in "VATTENFALL KUNDSERVICE")."""
  folded = normalize_for_match(name)
  if len(folded) < 4:
    return False
  words = set(bank_key.split(" "))
  return all(w in words for w in folded.split(" "))


def purchases_on_the_way(open_purchases: Sequence[Mapping[str, Any]], expectations: Sequence[PatternExpectation], today: str) -> list[PurchaseOnTheWay]:
  """På väg: the purchases whose document will come by itself. A purchase is on its way when it belongs to a
  counterparty that bills regularly, whose documents usually come through Peppol or the intake address, and it is
  still within the days its document usually takes after the bank row (plus grace). After that it needs a person
  again, and the view puts it back.

  The counterparty is found by its bank text: a bank series by the same folded text, a supplier by the texts its
  earlier payments carried, and a supplier no payment was ever linked to by every word of its name."""
  out: list[PurchaseOnTheWay] = []
  for purchase in open_purchases:
    key = bank_key_of(purchase)
    if not key:
      continue
    match = (
      next((e for e in expectations if e["kind"] == "bank" and key in e["bank_keys"]), None)
      or next((e for e in expectations if e["kind"] == "supplier" and key in e["bank_keys"]), None)
      or next((e for e in expectations if e["kind"] == "supplier" and len(e["bank_keys"]) == 0 and _name_in_bank_text(e["name"], key)), None)
    )
    if not match or match["wait_days"] is None or not is_on_the_way_door(match["door"]):
      continue
    purchase_date = str(purchase["date"])
    expected_by = add_days_iso(purchase_date, match["wait_days"])
    if purchase_date > today or expected_by < today:
      continue
    out.append(
      {
        "transaction_id": str(purchase["id"]),
        "expectation_key": match["key"],
        "counterparty": match["name"],
        "door": match["door"],
        "expected_by": expected_by,
      }
    )
  return out
