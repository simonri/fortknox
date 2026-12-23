"""Transaction titles and external ids (port of src/lib/transactions/external-id.ts, in part: FALLBACK_DESCRIPTION,
ported early by banking.api.04 for the Enable Banking convert_transaction; amount_to_ore and
build_stable_external_ids, ported early by banking.api.05 for the Enable Banking sync; normalize_imported_description,
content_bucket_key and descriptions_bridge, ported early by banking.api.07 for the bank-import duplicate preview;
reconcile_stable_external_ids and shift_iso_date with the ingest pipeline, banking.api.08; ids_prove_distinct_bookings
for the booking-time duplicate guard, ported early by banking.delta.11; bank_feed_iban_of and the pairing by the
bank's own id, ported early by banking.delta.12). shiftIsoDate is gone upstream: shift_iso_date stays until ingest.py
is brought to the pin (banking.delta.18)."""

import json
import math
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any, NamedTuple

from api.common.dates import days_between_iso
from api.common.js_json import js_number, js_to_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import js_math_round

FALLBACK_DESCRIPTION = "Okänd transaktion"
"""Swedish-first placeholder for transactions a bank/import source gives no usable title. Centralized so every import
path and the tests agree."""

# JS `/\s+/g`: WhiteSpace (with U+FEFF) and LineTerminator. Python's `\s` adds U+001C-U+001F and U+0085 and misses
# U+FEFF.
_JS_WHITESPACE_RUN = re.compile("[ \t\n\v\f\r\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+")


def normalize_imported_description(raw: str | None) -> str:
  """normalizeImportedDescription: an empty/whitespace title and the legacy English 'Unknown' sentinel (exact match,
  case-insensitive) become FALLBACK_DESCRIPTION; anything else is the trimmed title."""
  trimmed = js_trim(raw if raw is not None else "")
  if not trimmed or trimmed.lower() == "unknown":
    return FALLBACK_DESCRIPTION
  return trimmed


def _js_number_of(amount: Any) -> float:
  """`Number(amount)` for the amounts the callers pass: a JS number (float/int, or the Decimal a converted bank row
  carries, which holds the double's digits), or a PostgREST numeric string."""
  if isinstance(amount, bool):
    return 1.0 if amount else 0.0
  if isinstance(amount, str):
    return js_to_number(amount)
  if isinstance(amount, Decimal):
    return float(amount)
  return float(amount)


def amount_to_ore(amount: float | int | Decimal | str) -> float:
  """amountToOre: `Math.round(Number(amount) * 100)`, in doubles as the TS computed it (never toFixed, never Decimal
  rounding), so `1234.5` and `"1234.50"` collapse to the same 123450. The result is a JS number (may be -0 or NaN)."""
  return js_math_round(_js_number_of(amount) * 100)


def _ore_text(ore: float) -> str:
  """`${ore}`: the integral double as JS prints it (-0 prints as "0", NaN as "NaN")."""
  if math.isnan(ore):
    return "NaN"
  if math.isinf(ore):
    return "Infinity" if ore > 0 else "-Infinity"
  return js_number(ore)


def build_stable_external_ids(prefix: str, account_scope: str, txns: Sequence[Mapping[str, Any]]) -> list[str]:
  """buildStableExternalIds: `{prefix}_{accountScope}_{date}_{öre}_{n}` per transaction (`{date, amount}` items, in
  provider order), `n` the occurrence index of that date+öre within the batch. THE FORMAT IS A STORED KEY
  (transactions.external_id, deduplicated byte for byte): never change it without a backfill."""
  occurrences: dict[str, int] = {}
  ids: list[str] = []
  for tx in txns:
    fingerprint = f"{tx['date']}_{_ore_text(amount_to_ore(tx['amount']))}"
    n = occurrences.get(fingerprint, 0)
    occurrences[fingerprint] = n + 1
    ids.append(f"{prefix}_{account_scope}_{fingerprint}_{n}")
  return ids


def drop_repeated_bank_rows[T](rows: Sequence[T], identity: Callable[[T], Mapping[str, Any]]) -> list[T]:
  """dropRepeatedBankRows: drop the repeats of a bank row that ONE fetched response served more than once, keeping the
  first (some banks page their lists unstably, crm#1295). `identity(row)` answers {providerTransactionId, date, amount,
  description}; a repeat carries the same non-empty bank id AND the same date, amount (öre) and description. Rows
  without a bank id are never dropped: two equal payments on the same day are real. Callers apply this before building
  the ids, so the occurrence index counts each entry once."""
  seen: set[tuple[str, Any, str, Any]] = set()
  kept: list[T] = []
  for row in rows:
    entry = identity(row)
    bank_id = js_trim(entry.get("providerTransactionId") or "")
    if bank_id:
      key = (bank_id, entry["date"], _ore_text(amount_to_ore(entry["amount"])), entry["description"])
      if key in seen:
        continue
      seen.add(key)
    kept.append(row)
  return kept


def content_bucket_key(date: str, amount: float | int | Decimal | str) -> str:
  """contentBucketKey: `{date}|{öre}` for the content-dedup bridge, deliberately no description; öre via
  amount_to_ore so a number and a numeric string collapse to the same bucket."""
  return f"{date}|{_ore_text(amount_to_ore(amount))}"


def descriptions_bridge(a: str | None, b: str | None) -> bool:
  """descriptionsBridge: two normalized descriptions in one (date, öre) bucket describe the same transaction when
  either is a prefix of the other, compared lowercased with ALL whitespace stripped (banks reformat spacing between
  API sessions). A blank never wildcards a described row; only two blanks bridge each other."""
  x = _JS_WHITESPACE_RUN.sub("", (a if a is not None else "").lower())
  y = _JS_WHITESPACE_RUN.sub("", (b if b is not None else "").lower())
  if x == "" or y == "":
    return x == y
  return x.startswith(y) or y.startswith(x)


_BANK_FEED_IBAN_ID = js_re(r"^eb_([A-Z]{2}\d{2}[A-Z0-9]{1,30})_\d{4}-\d{2}-\d{2}_-?\d+_\d+$")


def bank_feed_iban_of(external_id: str | None) -> str | None:
  """bankFeedIbanOf: the IBAN a bank-feed row was fetched for, read back from its stored external_id. None for every
  other id (bank files, a uid scope, legacy provider ids): the origin is then unknown and callers must not guess."""
  match = _BANK_FEED_IBAN_ID.search(external_id or "")
  return match.group(1) if match else None


BANK_REDATE_MAX_DAYS = 4
"""Calendar days a bank may move a booked entry between two reads and still have it paired with its stored row by the
bank's own id (one day is what has been seen, crm#2024; four covers a long weekend)."""


class _BankIdKey(NamedTuple):
  """A bank-feed row's stable id read apart, with the key its bank id gives it."""

  head: str
  date: str
  ore: str
  family: str
  key: str
  """Feed, connection, account scope and bank id: one bank entry."""


def _bank_id_key(external_id: str | None, ref: Mapping[str, Any]) -> _BankIdKey | None:
  source = ref.get("source")
  bank_id = js_trim(ref.get("providerTransactionId") or "")
  if not external_id or not source or not bank_id or source not in BOOKING_DATE_ID_SOURCES:
    return None
  match = _BOOKING_DATE_ID.search(external_id)
  if match is None:
    return None
  head, date, ore = match[1], match[2], match[3]
  connection = ref.get("bankConnectionId")
  return _BankIdKey(head, date, ore, f"{head}_{date}_{ore}", json.dumps([source, None if connection is None else str(connection), head, bank_id]))


def _pair_by_bank_id(incoming: Sequence[Mapping[str, Any]], stored: Sequence[Mapping[str, Any]]) -> dict[int, str]:
  """pairByBankId: incoming bank-feed rows the bank's own id pairs with a stored row, incoming index to the stored
  external_id. A pair needs one bank entry on both sides: the same feed, connection, account scope, bank id (occurring
  once on each side) and amount. On another day it is the same entry re-dated by the bank (crm#2024) only when the days
  are at most BANK_REDATE_MAX_DAYS apart, the descriptions bridge, the read covers the stored row's day, and every
  incoming row on that day and amount is paired with another stored row. Otherwise the incoming row stays new: a visible
  duplicate rather than a lost row."""
  incoming_keys = [_bank_id_key(tx["external_id"], tx) for tx in incoming]
  stored_keys = [_bank_id_key(row["externalId"], row) for row in stored]
  incoming_count = Counter(k.key for k in incoming_keys if k)
  stored_count = Counter(k.key for k in stored_keys if k)
  stored_by_key = {k.key: j for j, k in enumerate(stored_keys) if k and stored_count[k.key] == 1}

  pairs: dict[int, str] = {}
  redated: list[tuple[int, _BankIdKey, int, _BankIdKey]] = []
  for i, row in enumerate(incoming_keys):
    if row is None or incoming_count[row.key] != 1:
      continue
    j = stored_by_key.get(row.key)
    twin = stored_keys[j] if j is not None else None
    if j is None or twin is None or twin.ore != row.ore:
      continue
    if twin.date == row.date:
      pairs[i] = stored[j]["externalId"]
    else:
      redated.append((i, row, j, twin))
  if not redated:
    return pairs

  # What the read covers, per account scope, and which incoming rows sit on each (day, amount): every incoming
  # bank-feed id counts, with or without a bank id.
  range_by_head: dict[str, tuple[str, str]] = {}
  incoming_by_family: dict[str, list[int]] = {}
  for i, tx in enumerate(incoming):
    match = _BOOKING_DATE_ID.search(_js_string(tx["external_id"]))
    if match is None:
      continue
    head, date = match[1], match[2]
    first, last = range_by_head.get(head, (date, date))
    range_by_head[head] = (min(first, date), max(last, date))
    incoming_by_family.setdefault(f"{head}_{date}_{match[3]}", []).append(i)

  # Repeat until nothing changes, so the outcome does not depend on the order the bank listed the rows in.
  added = True
  while added:
    added = False
    for i, row, j, twin in redated:
      if i in pairs or abs(days_between_iso(twin.date, row.date)) > BANK_REDATE_MAX_DAYS:
        continue
      if not descriptions_bridge(incoming[i]["description"], stored[j]["desc"]):
        continue
      covered = range_by_head.get(twin.head)
      if covered is None or not covered[0] <= twin.date <= covered[1]:
        continue
      if any(k not in pairs for k in incoming_by_family.get(twin.family, [])):
        continue
      pairs[i] = stored[j]["externalId"]
      added = True
  return pairs


# Splits a build_stable_external_ids id into its `{prefix}_{scope}_{date}_{öre}` family and index.
_STABLE_EXTERNAL_ID = js_re(r"^(.+_\d{4}-\d{2}-\d{2}_-?\d+)_(\d+)$")


def reconcile_stable_external_ids(incoming: Sequence[Mapping[str, Any]], stored: Sequence[Mapping[str, Any]]) -> list[str]:
  """reconcileStableExternalIds: re-key incoming stable ids (`{external_id, description}` items) so each names the
  SAME physical transaction as the stored row (`{externalId, desc}` items) that carries it. Both may name their feed
  (`source`, `bankConnectionId`, `providerTransactionId`). First, a bank-feed row whose bank id names exactly one stored
  row of the same feed and amount takes that row's id (_pair_by_bank_id). Then, within each id family that already has
  stored rows, the remaining incoming rows pair with the remaining stored rows by the same id with a bridging description, then any
  bridging description (longest stored description first), then the same id alone. Paired rows take the stored row's
  id; the rest keep their id, or take the lowest index no stored or paired row holds. Ids outside the stable format,
  and families with no stored rows, pass through unchanged. A stored row marked `notBooked` (IngestOptions.isNotBooked: a
  card hold stored before the feed left holds out, crm#2076) pairs with no incoming row but still holds its index."""
  ids = [tx["external_id"] for tx in incoming]
  not_booked_stored = {row["externalId"] for row in stored if row.get("notBooked") and row.get("externalId")}
  bank_pairs = _pair_by_bank_id(incoming, [row for row in stored if not row.get("notBooked")])
  for i, stored_id in bank_pairs.items():
    ids[i] = stored_id
  spoken_for = {*not_booked_stored, *bank_pairs.values()}
  # family -> {stored id: desc}, in insertion order (a JS Map; the tie-break below depends on it).
  stored_by_family: dict[str, dict[str, str]] = {}
  for row in stored:
    match = _STABLE_EXTERNAL_ID.match(row["externalId"]) if row.get("externalId") else None
    if not match:
      continue
    family = stored_by_family.setdefault(match.group(1), {})
    # Map.set on an existing key keeps its position and replaces the value.
    family[match.group(0)] = row["desc"]
  incoming_by_family: dict[str, list[int]] = {}
  for i, tx in enumerate(incoming):
    if i in bank_pairs:
      continue
    match = _STABLE_EXTERNAL_ID.match(_js_string(tx["external_id"]))
    if not match or match.group(1) not in stored_by_family:
      continue
    incoming_by_family.setdefault(match.group(1), []).append(i)

  for family, members in incoming_by_family.items():
    stored_desc = stored_by_family[family]
    # A JS Set over the stored ids: insertion-ordered, deletions keep the order of the rest. A stored row the bank id
    # paired, or one the feed reads as not booked, is no other row's, but still holds its index.
    unpaired: dict[str, None] = dict.fromkeys(stored_id for stored_id in stored_desc if stored_id not in spoken_for)

    def try_pair(i: int, stored_id: str | None, unpaired: dict[str, None] = unpaired) -> bool:
      if stored_id is None or stored_id not in unpaired:
        return False
      ids[i] = stored_id
      del unpaired[stored_id]
      return True

    def bridges(i: int, stored_id: str, stored_desc: dict[str, str] = stored_desc) -> bool:
      return descriptions_bridge(incoming[i]["description"], stored_desc.get(stored_id))

    def longest_bridging(i: int, unpaired: dict[str, None] = unpaired, stored_desc: dict[str, str] = stored_desc) -> str | None:
      best: str | None = None
      for stored_id in list(unpaired):
        if bridges(i, stored_id) and (best is None or len(_utf16(stored_desc[stored_id])) > len(_utf16(stored_desc[best]))):
          best = stored_id
      return best

    pending = [i for i in members if not (ids[i] in unpaired and bridges(i, ids[i]) and try_pair(i, ids[i]))]
    pending = [i for i in pending if not try_pair(i, longest_bridging(i))]
    pending = [i for i in pending if not try_pair(i, ids[i])]

    pending_set = set(pending)
    taken = {*stored_desc, *(ids[i] for i in members if i not in pending_set)}
    for i in pending:
      n = 0
      while ids[i] in taken:
        ids[i] = f"{family}_{n}"
        n += 1
      taken.add(ids[i])
  return ids


def _js_string(value: Any) -> str:
  """`String(value)` for what RegExp.exec coerces: an id the caller left null or undefined reads as text."""
  if value is None:
    return "null"
  return value if isinstance(value, str) else str(value)


def _utf16(value: str) -> bytes:
  """The string's UTF-16 code units (JS `.length` counts them)."""
  return value.encode("utf-16-le")


_MS_PER_DAY = 86_400_000


def _js_number_part(part: str) -> float:
  return js_to_number(part)


def shift_iso_date(date: str, delta_days: int) -> str:
  """shiftIsoDate: an ISO `YYYY-MM-DD` date shifted by whole days, `new Date(Date.UTC(y, m - 1, d) + delta *
  86_400_000).toISOString().slice(0, 10)` with the components read by `Number()`. Date.UTC's rules apply: a year of
  0-99 means 1900-1999, an out-of-range month or day rolls over, and a component that reads as NaN makes
  toISOString throw (ValueError here, RangeError in JS)."""
  parts = [_js_number_part(p) for p in date.split("-")]
  y = parts[0]
  m = parts[1] if len(parts) > 1 else math.nan
  d = parts[2] if len(parts) > 2 else math.nan
  ms = _date_utc(y, m - 1, d) + delta_days * _MS_PER_DAY
  return _iso_date_prefix(ms)


def _to_integer_or_infinity(v: float) -> float:
  if math.isnan(v):
    return 0.0
  if math.isinf(v):
    return v
  return float(math.trunc(v))


def _date_utc(year: float, month: float, day: float) -> float:
  """Date.UTC(year, month, day): MakeDay + MakeDate + TimeClip (NaN when any part is NaN or out of range)."""
  if any(math.isnan(v) or math.isinf(v) for v in (year, month, day)):
    return math.nan
  yi = _to_integer_or_infinity(year)
  if 0 <= yi <= 99:
    yi += 1900
  mi = _to_integer_or_infinity(month)
  di = _to_integer_or_infinity(day)
  ym = yi + math.floor(mi / 12)
  mn = int(mi % 12)
  days = _days_from_civil(int(ym), mn + 1, 1) + (di - 1)
  t = days * _MS_PER_DAY
  if abs(t) > 8.64e15:
    return math.nan
  return float(t)


def _days_from_civil(y: int, m: int, d: int) -> int:
  """Days since 1970-01-01 of a proleptic Gregorian date (Howard Hinnant's algorithm, any year)."""
  y -= m <= 2
  era = (y if y >= 0 else y - 399) // 400
  yoe = y - era * 400
  doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
  doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
  return era * 146097 + doe - 719468


def _civil_from_days(z: int) -> tuple[int, int, int]:
  z += 719468
  era = (z if z >= 0 else z - 146096) // 146097
  doe = z - era * 146097
  yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
  y = yoe + era * 400
  doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
  mp = (5 * doy + 2) // 153
  d = doy - (153 * mp + 2) // 5 + 1
  m = mp + (3 if mp < 10 else -9)
  return y + (m <= 2), m, d


def _iso_date_prefix(ms: float) -> str:
  """`new Date(ms).toISOString().slice(0, 10)`: a RangeError (ValueError) for an invalid time value; years outside
  0-9999 print as ±YYYYYY, so the slice then cuts mid-date."""
  if math.isnan(ms) or abs(ms) > 8.64e15:
    raise ValueError("Invalid time value")
  y, m, d = _civil_from_days(math.floor(ms / _MS_PER_DAY))
  year = f"{y:04d}" if 0 <= y <= 9999 else f"{'-' if y < 0 else '+'}{abs(y):06d}"
  return f"{year}-{m:02d}-{d:02d}"[:10]


PROVIDER_BOOKING_ID_SOURCES: frozenset[str] = frozenset({"stripe"})
"""Import feeds whose stored external_id is the provider's own per-booking reference: a different id is a different
booking. Ids derived from content or position never qualify."""

BOOKING_DATE_ID_SOURCES: frozenset[str] = frozenset({"enable_banking", "open_payments"})
"""Bank feeds whose stored external_id is the build_stable_external_ids key. A different id alone proves nothing, but
its booking date does (unless both rows carry one bank id: a re-dated entry), and so do two different bank ids within
one date and amount."""

_BOOKING_DATE_ID = js_re(r"^(.+)_(\d{4}-\d{2}-\d{2})_(-?\d+)_(\d+)$")


def ids_prove_distinct_bookings(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
  """True when the ids ALONE prove two rows are different bookings. Both must come from the same feed (import_source and
  bank_connection_id) and carry an external_id; then a per-booking feed needs different ids, a booking-date feed two
  dates or amounts, or two bank ids (provider_transaction_id), under one account scope, and a file import two rows of
  one uploaded file (bank_file_import_id). False whenever the ids cannot speak: callers then judge on content."""

  def field(row: Mapping[str, Any], key: str) -> str | None:
    return None if row.get(key) is None else str(row[key])

  source = field(a, "import_source")
  if source is None or field(b, "import_source") != source or field(a, "bank_connection_id") != field(b, "bank_connection_id"):
    return False
  id_a, id_b = field(a, "external_id"), field(b, "external_id")
  if not id_a or not id_b or id_a == id_b:
    return False
  if source in PROVIDER_BOOKING_ID_SOURCES:
    return True
  if source in BOOKING_DATE_ID_SOURCES:
    key_a, key_b = _BOOKING_DATE_ID.search(id_a), _BOOKING_DATE_ID.search(id_b)
    if key_a is None or key_b is None or key_a[1] != key_b[1]:
      return False
    bank_a = js_trim(field(a, "provider_transaction_id") or "") or None
    bank_b = js_trim(field(b, "provider_transaction_id") or "") or None
    if bank_a is not None and bank_a == bank_b:
      return False
    if key_a[2] != key_b[2] or key_a[3] != key_b[3]:
      return True
    return bank_a is not None and bank_b is not None and bank_a != bank_b
  file_a = field(a, "bank_file_import_id")
  return file_a is not None and file_a == field(b, "bank_file_import_id")
