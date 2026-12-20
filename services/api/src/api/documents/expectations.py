"""What the company's regular suppliers will send next, and which purchases under Saknar underlag are on their way
rather than missing (src/lib/inkorg/expectations.ts, documents.api.06; the wire shapes, Väntas senare and På väg ported
early by documents.api.04).

Everything here is read from the company's own books and bank: the bank rows it paid and the supplier invoices it
registered. Never from Arkiv's extracted agreements: the operator rule of 2026-09-27 keeps model-extracted facts out of
this for every company outside the brain, so a cadence is computed from dates that happened and a door from where the
documents actually came in, which also makes the answer the same for every company.

Three steps, so the evidence read stays small:
  1. find_patterns: the history grouped by counterparty, keeping the ones that bill on a regular cadence (monthly,
     quarterly, yearly) and have not stopped. Dates and amounts only.
  2. evidence_document_ids: the documents behind each pattern's latest occurrences, for the caller to read (their
     door and their arrival).
  3. expectations_from: each pattern with how its documents usually arrive.
Then upcoming_expectations (Väntas senare) and purchases_on_the_way (På väg).

The history is the reader's (api.documents.expectations_read): dicts with the TS keys (transactions,
supplierInvoices, suppliers, payments) whose rows carry the table's columns, dates as YYYY-MM-DD strings, amounts as
Decimal. A Pattern (and a PatternExpectation) is a dict with the TS fields in snake_case: key, kind ('bank' |
'supplier'), name, supplier_id, bank_keys, fit ({cadence, months, days, window_days, weak}), occurrences ({date,
amount_sek, document_id, paid_on}), events, last_seen, next ({expected, from, to}), amount ({usual, min, max} | None),
and on an expectation door, portal ({vendor, url} | None), wait_days. Kronor are Decimal; day counts are the TS's
doubles. Pure but for upcoming_expectations, which asks the session to rank names as localeCompare(…, 'sv') does.
"""

import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.common.dates import add_days_iso, add_months_iso, days_between_iso, today_iso_stockholm
from api.common.zod import js_trim
from api.currency.currency_utils import resolve_sek_amount_or_null
from api.documents.core_receipt_matcher import normalize_for_match
from api.documents.intake_sources import IntakeSourceId, intake_source_for_inbox_item, intake_source_from_upload_source
from api.expenses.receipt_hunt.company_portals import CompanyPortal, resolve_portal
from api.expenses.receipt_hunt.select import can_have_email_receipt
from api.money import js_math_round, round_ore
from api.parties.collation import sv_key

# ---------------------------------------------------------------------------
# Tuning
# ---------------------------------------------------------------------------

# How far back the history is read: two yearly bills and a month to spare.
HISTORY_MONTHS = 25
# Väntas senare looks this many days ahead.
HORIZON_DAYS = 45
# Only the latest gaps decide the cadence: a supplier read by what it does now.
_MAX_GAPS = 12
# Share of those gaps that must fall on the cadence.
_MIN_FIT_SHARE = 0.75
# Share of the cadence's slots that may have been skipped (a month with no bill).
_MAX_SKIP_SHARE = 1 / 3
# Each skipped slot widens the tolerance this much: month lengths add up.
_SKIP_SLACK_DAYS = 2
_MIN_WINDOW_DAYS = 3
# The latest events that set the day, the jitter, the amount range and the door.
_RECENT_EVENTS = 6
# The latest events the usual amount is the median of, so a price change shows soon.
_USUAL_EVENTS = 3
# With only the fewest events a cadence accepts, the amounts must agree this closely too.
_WEAK_AMOUNT_SPREAD = Decimal("0.3")
# Occurrences per pattern whose documents are read for the door.
EVIDENCE_OCCURRENCES = 8
# A door is "usual" when at least this many documents came through it ...
_DOOR_MIN_DOCUMENTS = 2
# ... and at least this share of the latest ones did.
_DOOR_MIN_SHARE = 0.6
# Days of grace after the document's usual arrival.
_ARRIVAL_GRACE_DAYS = 2
# A door that delivers by itself, with no arrival ever measured: this long after the bank row.
_DEFAULT_WAIT_DAYS = 5
# Documents that usually arrive later than this after the bank row were sent on by a person, not delivered.
_MAX_TIMELY_LAG_DAYS = 14

type Cadence = Literal["monthly", "quarterly", "yearly"]
type ExpectedDoor = IntakeSourceId | Literal["portal"]

# The doors that deliver by themselves: nobody has to fetch, forward or upload anything.
ON_THE_WAY_DOORS: tuple[str, ...] = ("peppol", "intake_email")
type OnTheWayDoor = Literal["peppol", "intake_email"]

type Pattern = dict[str, Any]
type PatternExpectation = Mapping[str, Any]


def is_on_the_way_door(door: str | None) -> bool:
  return door is not None and door in ON_THE_WAY_DOORS


# ---------------------------------------------------------------------------
# Cadence
# ---------------------------------------------------------------------------


class CadenceFit(TypedDict):
  cadence: Cadence
  months: int
  # The mean length of one period, in days.
  days: float
  # Days either side of the expected date, from how far the latest events strayed.
  window_days: int
  # Read from the fewest events the cadence accepts: the amounts must agree before it counts.
  weak: bool


class _CadenceSpec(TypedDict):
  cadence: Cadence
  months: int
  days: float
  # How far one gap may sit from the period and still be on the cadence.
  tolerance: int
  # The widest window shown around an expected date.
  max_window: int
  # The fewest events (distinct dates) the cadence is read from.
  min_events: int


# Tried in this order, and the first that fits wins. A quarterly series never fits as monthly (two of every three
# monthly slots would be skipped), and a monthly one never as quarterly (its gaps are a period too short).
_CADENCES: tuple[_CadenceSpec, ...] = (
  {"cadence": "monthly", "months": 1, "days": 30.44, "tolerance": 6, "max_window": 7, "min_events": 3},
  {"cadence": "quarterly", "months": 3, "days": 91.31, "tolerance": 12, "max_window": 14, "min_events": 3},
  {"cadence": "yearly", "months": 12, "days": 365.25, "tolerance": 21, "max_window": 21, "min_events": 2},
)


def _median[T: (float, Decimal)](values: Sequence[T]) -> T:
  ordered = sorted(values)
  mid = len(ordered) // 2
  return ordered[mid] if len(ordered) % 2 == 1 else (ordered[mid - 1] + ordered[mid]) / 2


def _distinct_sorted(dates: Sequence[str]) -> list[str]:
  return sorted(set(dates))


def detect_cadence(dates: Sequence[str]) -> CadenceFit | None:
  """The cadence a series of billing dates keeps, or None when it keeps none.

  Each gap between two dates is read as k periods (k at least 1), and it is on the cadence when it sits within the
  tolerance of k periods: a monthly supplier that skipped August has one 61-day gap that counts as two months. Three
  in four gaps must be on the cadence and at most a third of the slots skipped, so a supplier billing every other
  month is not monthly and an extra purchase mid-month does not break a year of monthly bills."""
  ordered = _distinct_sorted(dates)
  gaps = [days_between_iso(ordered[i - 1], ordered[i]) for i in range(1, len(ordered))]
  recent = gaps[-_MAX_GAPS:]

  for spec in _CADENCES:
    if len(ordered) < spec["min_events"]:
      continue
    fits = 0
    slots = 0
    residuals: list[float] = []
    for gap in recent:
      k = max(1, int(js_math_round(gap / spec["days"])))
      residual = abs(gap - k * spec["days"])
      if residual <= spec["tolerance"] + _SKIP_SLACK_DAYS * (k - 1):
        fits += 1
        slots += k
        residuals.append(residual)
      else:
        slots += 1
    if fits / len(recent) < _MIN_FIT_SHARE:
      continue
    if (slots - len(recent)) / slots > _MAX_SKIP_SHARE:
      continue
    jitter = math.ceil(max([0, *residuals[-_RECENT_EVENTS:]]))
    return {
      "cadence": spec["cadence"],
      "months": spec["months"],
      "days": spec["days"],
      "window_days": min(spec["max_window"], max(_MIN_WINDOW_DAYS, jitter)),
      "weak": len(ordered) == spec["min_events"],
    }
  return None


def _day_offset(day: int, from_day: int) -> int:
  """Day-of-month offset from `from_day`, folded into -15..15 so the 30th and the 2nd are four days apart."""
  offset = day - from_day
  if offset > 15:
    offset -= 30
  if offset < -15:
    offset += 30
  return offset


def next_occurrence(dates: Sequence[str], fit: Mapping[str, Any]) -> str:
  """The next date in the series: one period after the latest, on the day of the month the latest events usually fall
  on (a bill moved to Monday by a weekend does not move the next one). The usual day is read as an offset from the
  latest event, so a supplier billing around the turn of the month (the 30th, the 1st, the 2nd) is not averaged into
  the middle of it. A date less than half a period after the latest is the one that already came early, so the
  period after it is next. `fit` needs months and days."""
  ordered = _distinct_sorted(dates)
  last = ordered[-1]
  last_day = int(last[8:10])
  offsets = [float(_day_offset(int(d[8:10]), last_day)) for d in ordered[-_RECENT_EVENTS:]]
  shift = int(js_math_round(_median(offsets)))
  periods = 1
  candidate = add_days_iso(add_months_iso(last, fit["months"]), shift)
  while days_between_iso(last, candidate) < fit["days"] / 2 and periods < 4:
    periods += 1
    candidate = add_days_iso(add_months_iso(last, fit["months"] * periods), shift)
  return candidate


# ---------------------------------------------------------------------------
# Step 1: patterns
# ---------------------------------------------------------------------------


class AmountRange(TypedDict):
  # Median of the latest few, so a price change shows within a few bills.
  usual: Decimal
  min: Decimal
  max: Decimal


def _kronor(amount: Any, amount_sek: Any, currency: str | None, rate: Any) -> Decimal | None:
  """Kronor, positive, by the shared conversion rule: a foreign amount with no kronor value and no rate has none."""
  sek = resolve_sek_amount_or_null(amount, amount_sek, currency, rate)
  return None if sek is None else round_ore(abs(sek))


def _bank_amount_sek(tx: Mapping[str, Any]) -> Decimal | None:
  return _kronor(tx["amount"], tx.get("amount_sek"), tx.get("currency"), tx.get("exchange_rate"))


def _invoice_amount_sek(invoice: Mapping[str, Any]) -> Decimal | None:
  return _kronor(invoice["total"], invoice.get("total_sek"), invoice.get("currency"), invoice.get("exchange_rate"))


_MISSING = object()


def _events_of(occurrences: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The occurrences per date, amounts on the same day added up (two bills on one day are one billing)."""
  by_date: dict[str, Any] = {}
  for o in occurrences:
    before = by_date.get(o["date"], _MISSING)
    if before is _MISSING:
      by_date[o["date"]] = o["amount_sek"]
    elif o["amount_sek"] is not None:
      by_date[o["date"]] = round_ore((before if before is not None else 0) + o["amount_sek"])
  return [{"date": d, "amount_sek": by_date[d]} for d in sorted(by_date)]


def _amount_summary(events: Sequence[Mapping[str, Any]], fit: CadenceFit) -> AmountRange | None | Literal["disagree"]:
  """The usual amount and its range, or 'disagree' when weak evidence has amounts that do not agree."""
  known: list[Decimal] = [e["amount_sek"] for e in events if e["amount_sek"] is not None]
  if not known:
    return "disagree" if fit["weak"] else None
  recent = known[-_RECENT_EVENTS:]
  if fit["weak"]:
    middle = _median(recent)
    if any(abs(a - middle) > middle * _WEAK_AMOUNT_SPREAD for a in recent):
      return "disagree"
  return {"usual": round_ore(_median(known[-_USUAL_EVENTS:])), "min": min(recent), "max": max(recent)}


def _to_pattern(series: Mapping[str, Any], today: str) -> Pattern | None:
  occurrences = sorted((o for o in series["occurrences"] if o["date"] <= today), key=lambda o: o["date"])
  events = _events_of(occurrences)
  fit = detect_cadence([e["date"] for e in events])
  if not fit:
    return None
  last_seen = events[-1]["date"]
  # Two in a row did not come: the supplier stopped (a cancelled subscription, a moved contract).
  if days_between_iso(last_seen, today) > 2 * fit["days"] + fit["window_days"]:
    return None
  amount = _amount_summary(events, fit)
  if amount == "disagree":
    return None
  expected = next_occurrence([e["date"] for e in events], fit)
  return {
    "key": series["key"],
    "kind": series["kind"],
    "name": series["name"],
    "supplier_id": series["supplier_id"],
    "bank_keys": series["bank_keys"],
    "fit": fit,
    "occurrences": occurrences,
    "events": len(events),
    "last_seen": last_seen,
    "next": {"expected": expected, "from": add_days_iso(expected, -fit["window_days"]), "to": add_days_iso(expected, fit["window_days"])},
    "amount": amount,
  }


def _trimmed(value: str | None) -> str:
  return js_trim(value) if value is not None else ""


def find_patterns(history: Mapping[str, Sequence[Mapping[str, Any]]], today: str, company_portals: Sequence[CompanyPortal] = ()) -> list[Pattern]:
  """The counterparties that bill regularly, from two sources:
  - each supplier's registered invoices, dated by their invoice date; the bank rows that paid them name the
    supplier's bank text;
  - the bank rows no supplier invoice settled, grouped by bank text. Only counterparties that have had an underlag
    before, or whose portal is known (the company's own, else the directory's): a monthly transfer, loan or bank
    fee has no document to expect. Salary and tax are left out the same way the receipt hunt leaves them."""
  transactions = {t["id"]: t for t in history["transactions"]}
  supplier_names = {s["id"]: s["name"] for s in history["suppliers"]}

  # The bank rows that paid each supplier invoice; those rows belong to the supplier, not to the bank's own series.
  paid_by: dict[Any, list[Mapping[str, Any]]] = {}
  settled_rows: set[Any] = set()
  for payment in history["payments"]:
    if not payment.get("transaction_id"):
      continue
    settled_rows.add(payment["transaction_id"])
    tx = transactions.get(payment["transaction_id"])
    if not tx:
      continue
    paid_by.setdefault(payment["supplier_invoice_id"], []).append(tx)

  series: dict[str, dict[str, Any]] = {}
  name_dates: dict[str, str] = {}

  for invoice in history["supplierInvoices"]:
    raw_name = supplier_names.get(invoice["supplier_id"])
    name = js_trim(raw_name) if raw_name is not None else None
    if not name:
      continue
    key = f"supplier:{invoice['supplier_id']}"
    entry = series.get(key) or {"key": key, "kind": "supplier", "name": name, "supplier_id": invoice["supplier_id"], "bank_keys": [], "occurrences": []}
    payments = paid_by.get(invoice["id"], [])
    for tx in payments:
      bank_key = bank_key_of(tx)
      if bank_key and bank_key not in entry["bank_keys"]:
        entry["bank_keys"].append(bank_key)
    paid_on = min((tx["date"] for tx in payments), default=None)
    entry["occurrences"].append(
      {"date": invoice["invoice_date"], "amount_sek": _invoice_amount_sek(invoice), "document_id": invoice.get("document_id"), "paid_on": paid_on}
    )
    series[key] = entry

  for tx in history["transactions"]:
    if tx["id"] in settled_rows:
      continue
    if not can_have_email_receipt(tx.get("description")) or not can_have_email_receipt(tx.get("merchant_name")):
      continue
    bank_key = bank_key_of(tx)
    if not bank_key:
      continue
    key = f"bank:{bank_key}"
    entry = series.get(key) or {"key": key, "kind": "bank", "name": "", "supplier_id": None, "bank_keys": [bank_key], "occurrences": []}
    entry["occurrences"].append({"date": tx["date"], "amount_sek": _bank_amount_sek(tx), "document_id": tx.get("document_id"), "paid_on": tx["date"]})
    # The name the latest row gives: rows come in any order.
    if name_dates.get(key, "") <= tx["date"]:
      name_dates[key] = tx["date"]
      entry["name"] = _trimmed(tx.get("merchant_name")) or _trimmed(tx.get("description")) or entry["name"]
    series[key] = entry

  patterns: list[Pattern] = []
  for entry in series.values():
    if entry["kind"] == "bank" and not any(o["document_id"] for o in entry["occurrences"]) and not resolve_portal(company_portals, entry["name"]):
      continue
    pattern = _to_pattern(entry, today)
    if pattern:
      patterns.append(pattern)
  return patterns


# ---------------------------------------------------------------------------
# Step 2: the documents to read
# ---------------------------------------------------------------------------


def evidence_document_ids(patterns: Sequence[Mapping[str, Any]]) -> list[str]:
  """The documents behind each pattern's latest occurrences: where they came from decides the door."""
  ids: dict[str, None] = {}
  for pattern in patterns:
    for o in pattern["occurrences"][-EVIDENCE_OCCURRENCES:]:
      if o["document_id"]:
        ids[o["document_id"]] = None
  return list(ids)


class DocumentEvidence(TypedDict):
  door: IntakeSourceId | None
  # The Swedish calendar day it reached Accounted.
  arrived_on: str


def _moment(value: Any) -> datetime:
  """new Date(created_at): a timestamp as to_json wrote it (or a datetime)."""
  if isinstance(value, datetime):
    return value
  ms = js_date_parse(str(value))
  if ms is None:
    raise ValueError("Invalid time value")
  return datetime.fromtimestamp(ms / 1000, UTC)


def document_evidence(documents: Sequence[Mapping[str, Any]], items: Sequence[Mapping[str, Any]]) -> dict[str, DocumentEvidence]:
  """Each document's door, by the one vocabulary (lib/intake/sources.ts): the inbox item it arrived as decides when
  there is one (Peppol, the intake address, WhatsApp, the mailbox hunt), else the document's own upload source."""
  first_item: dict[Any, Mapping[str, Any]] = {}
  for item in items:
    if not item.get("document_id"):
      continue
    before = first_item.get(item["document_id"])
    if before is None or item["created_at"] < before["created_at"]:
      first_item[item["document_id"]] = item
  out: dict[str, DocumentEvidence] = {}
  for doc in documents:
    item = first_item.get(doc["id"])
    if item:
      door = intake_source_for_inbox_item(
        {
          "source": item.get("source"),
          "channel_context": item.get("channel_context") or None,
          "document_upload_source": doc.get("upload_source"),
          "document_file_name": doc.get("file_name"),
        }
      )
    else:
      door = intake_source_from_upload_source(doc.get("upload_source"), {"file_name": doc.get("file_name")})
    arrived = item["created_at"] if item and item["created_at"] < doc["created_at"] else doc["created_at"]
    out[doc["id"]] = {"door": door, "arrived_on": today_iso_stockholm(_moment(arrived))}
  return out


# ---------------------------------------------------------------------------
# Step 3: how it usually comes
# ---------------------------------------------------------------------------


def expectations_from(
  patterns: Sequence[Pattern], evidence: Mapping[str, DocumentEvidence], company_portals: Sequence[CompanyPortal] = ()
) -> list[dict[str, Any]]:
  """The door the latest documents came through, when one carries most of them (at least two, and three in five); the
  supplier's portal when the company or the portal directory knows it and the documents were uploaded by hand or not
  seen. For a door that delivers by itself, how long after the bank row they arrive: the median of the measured delays
  plus two days."""
  out: list[dict[str, Any]] = []
  for pattern in patterns:
    known: list[tuple[IntakeSourceId, float | None]] = []
    for o in pattern["occurrences"][-EVIDENCE_OCCURRENCES:]:
      e = evidence.get(o["document_id"]) if o["document_id"] else None
      if e and e["door"]:
        known.append((e["door"], days_between_iso(o["paid_on"], e["arrived_on"]) if o["paid_on"] else None))
    latest = known[-_RECENT_EVENTS:]

    counts: dict[str, int] = {}
    for door_seen, _ in latest:
      counts[door_seen] = counts.get(door_seen, 0) + 1
    usual: IntakeSourceId | None = None
    usual_count = 0
    # Latest first, so a tie goes to the door used most recently.
    for door_seen, _ in reversed(latest):
      count = counts.get(door_seen, 0)
      if count > usual_count:
        usual = door_seen
        usual_count = count
    door: IntakeSourceId | None = usual if usual and usual_count >= _DOOR_MIN_DOCUMENTS and usual_count / len(latest) >= _DOOR_MIN_SHARE else None

    portal_entry = resolve_portal(company_portals, pattern["name"])
    portal = {"vendor": portal_entry["vendor"], "url": portal_entry["url"]} if portal_entry else None
    expected_door: ExpectedDoor | None = "portal" if portal and (door is None or door == "upload") else door

    wait_days: int | None = None
    if is_on_the_way_door(expected_door):
      lags = [lag for door_seen, lag in latest if door_seen == expected_door and lag is not None]
      if not lags:
        wait_days = _DEFAULT_WAIT_DAYS
      else:
        typical = _median(lags)
        wait_days = None if typical > _MAX_TIMELY_LAG_DAYS else max(0, int(js_math_round(float(typical)))) + _ARRIVAL_GRACE_DAYS

    out.append({**pattern, "door": expected_door, "portal": portal, "wait_days": wait_days})
  return out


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
