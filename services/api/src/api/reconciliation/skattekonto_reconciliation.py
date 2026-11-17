"""The skattekonto (BAS 1630) reconciliation (port of src/lib/reconciliation/skattekonto-reconciliation.ts, ported early
by reconciliation.api.01): what Skatteverket says, what the ledger says, and the rows that explain the gap.

Identity (matched pairs cancel by construction):

  saldo_at_start     = saldo_skatteverket - sum(SKV-posted rows in the history)
  opening_difference = saldo_at_start - ledger balance before history_start
  difference         = saldo_skatteverket - ledger balance at the snapshot
  unexplained        = difference - opening_difference - sum(unlinked SKV rows) - sum(ignored SKV rows)
                       + sum(unlinked 1630 entries)

Anchored at the snapshot instant; the ledger is floored at the latest ingående balans on 1630. Storno pairs (in-app and
imported) settle themselves. The TS's chunked / paged reads are single SQL reads; the item and bucket logic is the TS's
line for line. Amounts are Decimals, except the per-entry 1630 nets, which the TS sums in doubles (to_double in,
roundOre on the double, from_double out).
"""

import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso, days_between_iso, to_iso_date
from api.common.js_json import js_number, js_to_number
from api.common.logger import create_logger
from api.money import from_double, round_ore, round_ore_double, to_double
from api.reconciliation import db
from api.reconciliation.gl_balance import OpeningBalanceFloor, find_opening_balance_floor, sum_account_balance
from api.reconciliation.schemas import AWAITING_EXTERNAL_DAYS, SKATTEKONTO_ACCOUNT_KEY, STALE_AFTER_DAYS
from api.skatteverket import service as skatteverket

log = create_logger("reconciliation/skattekonto")

SKATTEVERKET_EXTENSION_ID = "skatteverket"
BALANCE_SNAPSHOT_KEY = "skattekonto_balance_snapshot"
MAX_ITEMS_PER_BUCKET = 500
ENTRY_ID_CHUNK = 100

BUCKETS = ("proposed", "unmatched_external", "unmatched_ledger", "matched", "ignored", "upcoming")

_HEAD_COLUMNS = "id, status, voucher_number, voucher_series, entry_date, description, source_type, reverses_id, reversed_by_id"


_UNDEFINED = object()


def _js_string(v: Any) -> str:
  """String(v) for a JSON value, as Array.prototype.join stringifies an element (null becomes '')."""
  if v is None or v is _UNDEFINED:
    return ""
  if isinstance(v, bool):
    return "true" if v else "false"
  if isinstance(v, str):
    return v
  if isinstance(v, list):
    return ",".join(_js_string(x) for x in v)
  if isinstance(v, dict):
    return "[object Object]"
  d = to_double(v)
  if math.isnan(d):
    return "NaN"
  if math.isinf(d):
    return "Infinity" if d > 0 else "-Infinity"
  return js_number(d)


def _js_number(v: Any) -> float:
  """Number(v) for a JSON value: undefined is NaN, null 0, a boolean 0/1, a string per js_to_number, an array via its
  String() form ([5] is 5, [] is 0), an object NaN."""
  if v is _UNDEFINED:
    return math.nan
  if v is None:
    return 0.0
  if isinstance(v, bool):
    return 1.0 if v else 0.0
  if isinstance(v, str):
    return js_to_number(v)
  if isinstance(v, list):
    return js_to_number(_js_string(v))
  if isinstance(v, dict):
    return math.nan
  return to_double(v)


def _iso_ms(d: datetime) -> str:
  utc = d.astimezone(UTC)
  return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def _parse_fetched_at(value: Any) -> datetime | None:
  """parseFetchedAt: epoch milliseconds (a number or a digit string) or a Date-parseable string."""
  if isinstance(value, bool):
    return None
  if isinstance(value, int | float):
    return datetime.fromtimestamp(value / 1000, UTC) if math.isfinite(value) else None
  if isinstance(value, str):
    if re.fullmatch(r"\d+", value):
      try:
        return datetime.fromtimestamp(int(value) / 1000, UTC)
      except (OverflowError, OSError, ValueError):
        return None
    try:
      parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
      return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
  return None


async def _read_snapshot(session: AsyncSession, company_id: Any) -> tuple[Decimal, datetime] | None:
  async def run() -> list[dict[str, Any]]:
    return await db.rows(
      session,
      "SELECT value FROM extension_data WHERE company_id = CAST(:c AS uuid) AND extension_id = :e AND key = :k",
      {"c": str(company_id), "e": SKATTEVERKET_EXTENSION_ID, "k": BALANCE_SNAPSHOT_KEY},
    )

  found = await db.guarded(session, run, None)
  if not found or len(found) != 1 or not found[0].get("value"):
    return None
  value = found[0]["value"]
  if not isinstance(value, dict):
    return None
  fetched_at = _parse_fetched_at(value.get("fetchedAt"))
  saldo_obj = value.get("saldo")
  # value.saldo?.saldoSkatteverket: a missing key, a null saldo or a non-object saldo reads as undefined (NaN).
  saldo_raw = saldo_obj.get("saldoSkatteverket", _UNDEFINED) if isinstance(saldo_obj, dict) else _UNDEFINED
  saldo = _js_number(saldo_raw)
  if fetched_at is None or not math.isfinite(saldo):
    return None
  return round_ore(saldo), fetched_at


async def _fetch_rows(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  return await db.rows(
    session,
    """
    SELECT id, transaktionsdatum, forfallodatum, transaktionstext, belopp_skatteverket, status, journal_entry_id,
           suggested_journal_entry_id, is_ignored
      FROM skattekonto_transactions WHERE company_id = CAST(:c AS uuid)
     ORDER BY transaktionsdatum ASC, id ASC
    """,
    {"c": str(company_id)},
  )


async def _fetch_entry_heads(session: AsyncSession, company_id: Any, ids: list[str]) -> dict[str, dict[str, Any]]:
  unique = list(dict.fromkeys(ids))
  if not unique:
    return {}
  try:
    found = await db.rows(
      session,
      f"SELECT {_HEAD_COLUMNS} FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
      {"c": str(company_id), "ids": unique},
    )
  except Exception as err:
    raise RuntimeError(f"Kunde inte läsa verifikat: {err}") from err
  return {e["id"]: e for e in found}


async def _fetch_ledger_entries(session: AsyncSession, company_id: Any, from_date: str | None, cutoff_date: str) -> dict[str, dict[str, Any]]:
  """All 1630 movement per journal entry in [from_date, cutoff_date] over posted + reversed entries, netted per entry."""
  where = ["je.company_id = CAST(:c AS uuid)", "je.status IN ('posted', 'reversed')", "je.entry_date <= CAST(:cutoff AS date)", "l.account_number = :acct"]
  params: dict[str, Any] = {"c": str(company_id), "cutoff": datetime.fromisoformat(cutoff_date).date(), "acct": skatteverket.SKATTEKONTO_ACCOUNT}
  if from_date:
    where.append("je.entry_date >= CAST(:fromd AS date)")
    params["fromd"] = datetime.fromisoformat(from_date).date()
  lines = await db.rows(
    session,
    f"""
    SELECT l.debit_amount, l.credit_amount, {", ".join(f"je.{c.strip()}" for c in _HEAD_COLUMNS.split(","))}
      FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
     WHERE {" AND ".join(where)}
     ORDER BY l.id
    """,
    params,
  )
  return net_ledger_lines(lines)


def net_ledger_lines(lines: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
  """fetchLedgerEntries' netting: each line (head columns on it, in line id order) adds `Number(debit || 0) -
  Number(credit || 0)` to its entry's net with roundOre, in doubles as the TS did; the line amounts are unbounded
  numeric, so an exact Decimal net of sub-öre lines can round to another öre. Entries keep the order of their first
  line. Pinned by tests/parity/reconciliation/skattekonto_ledger.expected.json.gz."""
  net: dict[str, float] = {}
  by_entry: dict[str, dict[str, Any]] = {}
  for line in lines:
    head = {c.strip(): line[c.strip()] for c in _HEAD_COLUMNS.split(",")}
    amount = _or_zero_double(line.get("debit_amount")) - _or_zero_double(line.get("credit_amount"))
    if head["id"] in net:
      net[head["id"]] = round_ore_double(net[head["id"]] + amount)
    else:
      net[head["id"]] = round_ore_double(amount)
      by_entry[head["id"]] = {"head": head}
  for entry_id, entry in by_entry.items():
    entry["amount"] = from_double(net[entry_id]) + 0
  return by_entry


def add_entry_lines(total: float, lines: list[dict[str, Any]]) -> float:
  """sumLedgerAmountForEntries' running total over one read's lines: `total = roundOre(total + Number(debit || 0) -
  Number(credit || 0))`, in doubles."""
  for line in lines:
    total = round_ore_double(total + _or_zero_double(line.get("debit_amount")) - _or_zero_double(line.get("credit_amount")))
  return total


async def _sum_ledger_amount_for_entries(session: AsyncSession, company_id: Any, entry_ids: list[str]) -> Decimal:
  """sumLedgerAmountForEntries: `total = roundOre(total + Number(debit || 0) - Number(credit || 0))` in doubles, over
  the lines in the TS's order (ENTRY_ID_CHUNK ids per read, each read's lines by id, as fetchEntryLines sorts)."""
  total = 0.0
  for start in range(0, len(entry_ids), ENTRY_ID_CHUNK):
    found = await db.rows(
      session,
      """
      SELECT l.debit_amount, l.credit_amount FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
       WHERE je.company_id = CAST(:c AS uuid) AND je.status IN ('posted', 'reversed') AND je.id = ANY(CAST(:ids AS uuid[]))
         AND l.account_number = :acct
       ORDER BY l.id
      """,
      {"c": str(company_id), "ids": entry_ids[start : start + ENTRY_ID_CHUNK], "acct": skatteverket.SKATTEKONTO_ACCOUNT},
    )
    total = add_entry_lines(total, found)
  return from_double(total) + 0


def _or_zero_double(value: Any) -> float:
  """`Number(x || 0)` on a numeric column: the double the TS summed."""
  return to_double(db.num(value))


def _ore(amount: Decimal) -> int:
  """Math.round(amount * 100): half up toward +Infinity, as JS rounds (the amounts are öre-rounded already)."""
  return int((amount * 100 + Decimal("0.5")).to_integral_value(rounding="ROUND_FLOOR"))


async def _find_settled_annulment_ids(session: AsyncSession, company_id: Any, open_: list[dict[str, Any]]) -> set[str]:
  settled: set[str] = set()
  ore_amounts = {_ore(e["amount"]) for e in open_}
  mirrored = [e for e in open_ if -_ore(e["amount"]) in ore_amounts]
  if len(mirrored) < 2:
    return settled
  dates = sorted(e["head"]["entry_date"] for e in mirrored)
  try:
    async with session.begin_nested():
      pairs = await skatteverket.load_imported_storno_pairs(session, company_id, dates[0], dates[-1])
  except Exception as err:
    log.warn("imported storno pairs read failed", {"companyId": str(company_id), "error": str(err)})
    return settled
  open_by_id = {e["head"]["id"]: e for e in open_}
  for first_id, second_id in pairs:
    first = open_by_id.get(first_id)
    second = open_by_id.get(second_id)
    if not first or not second or round_ore(first["amount"] + second["amount"]) != 0:
      continue
    settled.add(first_id)
    settled.add(second_id)
  return settled


def _proposal_from(head: dict[str, Any], row: dict[str, Any], group_ids: list[str]) -> dict[str, Any]:
  combined = len(group_ids) > 1
  days = days_between_iso(row["transaktionsdatum"], head["entry_date"])
  proposal: dict[str, Any] = {
    "journal_entry_id": head["id"],
    "voucher_number": head.get("voucher_number"),
    "voucher_series": head.get("voucher_series"),
    "entry_date": head["entry_date"],
    "description": head.get("description") or "",
    "entry_status": head["status"],
    "confidence": (0.9 if combined else 0.95) if head["status"] == "posted" else 0.8,
    "reasons": [
      f"summan av {len(group_ids)} händelser är exakt beloppet på 1630" if combined else "exakt belopp på 1630",
      f"{'NaN' if isinstance(days, float) and math.isnan(days) else abs(int(days))} dagars avstånd",
    ],
  }
  if combined:
    proposal["external_ids"] = group_ids
  return proposal


def _in_window(d: str, from_: str | None, to: str | None) -> bool:
  if from_ and d < from_:
    return False
  return not (to and d > to)


@dataclass
class SkattekontoReconciliationResult:
  """The ReconciliationStatus dict plus the item buckets (SkattekontoReconciliationResult in the TS)."""

  status: dict[str, Any]
  items: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
  items_truncated: list[str] = field(default_factory=list)
  older_unmatched_count: int = 0
  ledger_read_failed: bool = False

  def as_dict(self) -> dict[str, Any]:
    return {
      **self.status,
      "items": self.items,
      "items_truncated": self.items_truncated,
      "older_unmatched_count": self.older_unmatched_count,
      "ledger_read_failed": self.ledger_read_failed,
    }


async def get_skattekonto_reconciliation_status(
  session: AsyncSession,
  company_id: Any,
  *,
  today: str | None = None,
  window_from: str | None = None,
  window_to: str | None = None,
) -> SkattekontoReconciliationResult | None:
  """getSkattekontoReconciliationStatus. None when the company has neither a saldo snapshot nor any skattekonto rows
  (account not configured)."""
  today = today or to_iso_date(datetime.now(UTC))
  snapshot = await _read_snapshot(session, company_id)
  rows = await _fetch_rows(session, company_id)
  if not snapshot and not rows:
    return None

  cutoff_date = to_iso_date(snapshot[1]) if snapshot else today
  as_of = _iso_ms(snapshot[1]) if snapshot else f"{today}T00:00:00.000Z"
  stale_days = days_between_iso(cutoff_date, today)
  stale = not snapshot or (not (isinstance(stale_days, float) and math.isnan(stale_days)) and stale_days > STALE_AFTER_DAYS)

  ledger_read_failed = False
  floor: OpeningBalanceFloor | None = None
  try:
    async with session.begin_nested():
      floor = await find_opening_balance_floor(session, company_id, skatteverket.SKATTEKONTO_ACCOUNT, cutoff_date)
  except Exception as err:
    ledger_read_failed = True
    log.warn("opening balance read failed", {"companyId": str(company_id), "error": str(err)})
  floor_read_failed = ledger_read_failed
  floor_ids = set(floor.entry_ids if floor else [])

  booked_to_cutoff = [r for r in rows if r["status"] == "booked" and r["transaktionsdatum"] <= cutoff_date]
  upcoming = [r for r in rows if r["status"] == "upcoming" and not r.get("is_ignored")]
  first_row_date: str | None = None
  for r in booked_to_cutoff:
    if first_row_date is None or r["transaktionsdatum"] < first_row_date:
      first_row_date = r["transaktionsdatum"]
  history_start = floor.date if floor and (not first_row_date or floor.date > first_row_date) else first_row_date

  def in_history(r: dict[str, Any]) -> bool:
    return not history_start or r["transaktionsdatum"] >= history_start

  referenced: list[str] = []
  for r in booked_to_cutoff:
    for x in [r.get("journal_entry_id"), r.get("suggested_journal_entry_id")] if in_history(r) else [r.get("journal_entry_id")]:
      if x:
        referenced.append(x)
  heads = await _fetch_entry_heads(session, company_id, referenced)

  def keep(r: dict[str, Any]) -> bool:
    if not history_start or r["transaktionsdatum"] >= history_start:
      return True
    head = heads.get(r["journal_entry_id"]) if not r.get("is_ignored") and r.get("journal_entry_id") else None
    return bool(head and head["status"] == "posted" and head["entry_date"] >= history_start and head["entry_date"] <= cutoff_date)

  booked = [r for r in booked_to_cutoff if keep(r)]

  ledger_entries: dict[str, dict[str, Any]] = {}
  try:
    async with session.begin_nested():
      ledger_entries = await _fetch_ledger_entries(session, company_id, history_start, cutoff_date)
  except Exception as err:
    ledger_read_failed = True
    log.warn("ledger entries read failed", {"companyId": str(company_id), "error": str(err)})

  linked_before_start_ids: list[str] = []
  if history_start:
    for r in booked:
      if r.get("is_ignored") or not r.get("journal_entry_id"):
        continue
      head = heads.get(r["journal_entry_id"])
      if head and head["status"] == "posted" and (head["entry_date"] < history_start or head["id"] in floor_ids) and head["id"] not in linked_before_start_ids:
        linked_before_start_ids.append(head["id"])

  since_floor = {"from_date": floor.date} if floor else {}
  ledger_balance: Decimal | None
  ledger_before_by_date: Decimal | None
  if floor_read_failed:
    ledger_balance = None
    ledger_before_by_date = None
  else:
    ledger_balance = await sum_account_balance(session, company_id, skatteverket.SKATTEKONTO_ACCOUNT, cutoff_date=cutoff_date, **since_floor)
    if not history_start:
      ledger_before_by_date = Decimal(0)
    elif floor and history_start == floor.date:
      ledger_before_by_date = floor.amount
    else:
      ledger_before_by_date = await sum_account_balance(session, company_id, skatteverket.SKATTEKONTO_ACCOUNT, before_date=history_start, **since_floor)
  linked_before_start: Decimal | None = Decimal(0)
  if linked_before_start_ids:
    try:
      async with session.begin_nested():
        linked_before_start = await _sum_ledger_amount_for_entries(session, company_id, linked_before_start_ids)
    except Exception as err:
      log.warn("linked entries before history start read failed", {"companyId": str(company_id), "error": str(err)})
      linked_before_start = None
  ledger_before = None if ledger_before_by_date is None or linked_before_start is None else round_ore(ledger_before_by_date - linked_before_start)
  if ledger_balance is None or ledger_before is None:
    ledger_read_failed = True

  live_linked: set[str] = set()
  items: dict[str, list[dict[str, Any]]] = {b: [] for b in BUCKETS}
  unlinked_external_total = Decimal(0)
  ignored_total = Decimal(0)
  older_unmatched = 0
  counts = {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 0, "matched": 0, "ignored": 0}

  open_rows_by_suggestion: dict[str, list[str]] = {}
  for row in booked:
    if row.get("is_ignored") or row.get("journal_entry_id") or not row.get("suggested_journal_entry_id"):
      continue
    open_rows_by_suggestion.setdefault(row["suggested_journal_entry_id"], []).append(row["id"])

  def push(bucket: str, item: dict[str, Any]) -> None:
    if len(items[bucket]) < MAX_ITEMS_PER_BUCKET:
      items[bucket].append(item)

  def visible(d: str) -> bool:
    return _in_window(d, window_from, window_to)

  def older_than_window(d: str) -> bool:
    return bool(window_from) and d < (window_from or "")

  for row in booked:
    amount = round_ore(db.num(row.get("belopp_skatteverket")))
    base = {
      "item_id": row["id"],
      "item_type": "skattekonto_transaction",
      "side": "external",
      "date": row["transaktionsdatum"],
      "description": row["transaktionstext"],
      "amount": amount,
      "currency": "SEK",
    }
    if row.get("is_ignored"):
      ignored_total = round_ore(ignored_total + amount)
      counts["ignored"] += 1
      if visible(row["transaktionsdatum"]):
        push("ignored", {**base, "bucket": "ignored", "actions": ["unignore"]})
      continue

    linked_head = heads.get(row["journal_entry_id"]) if row.get("journal_entry_id") else None
    link_problem: str | None = None
    if row.get("journal_entry_id"):
      if not linked_head:
        link_problem = "entry_missing"
      elif linked_head["status"] == "reversed":
        link_problem = "entry_reversed"
      elif linked_head["status"] == "draft":
        link_problem = "entry_draft"

    if row.get("journal_entry_id") and linked_head and link_problem is None:
      live_linked.add(row["journal_entry_id"])
      counts["matched"] += 1
      if visible(row["transaktionsdatum"]):
        push(
          "matched",
          {
            **base,
            "bucket": "matched",
            "linked_journal_entry_id": row["journal_entry_id"],
            "voucher_number": linked_head.get("voucher_number"),
            "voucher_series": linked_head.get("voucher_series"),
            "entry_status": linked_head["status"],
            "actions": ["unmatch"],
          },
        )
      continue

    unlinked_external_total = round_ore(unlinked_external_total + amount)
    if older_than_window(row["transaktionsdatum"]):
      older_unmatched += 1

    suggested_head = heads.get(row["suggested_journal_entry_id"]) if row.get("suggested_journal_entry_id") else None
    proposal = (
      _proposal_from(suggested_head, row, [row["id"]] if row.get("journal_entry_id") else open_rows_by_suggestion.get(suggested_head["id"], [row["id"]]))
      if suggested_head and suggested_head["status"] != "reversed" and suggested_head["id"] not in live_linked
      else None
    )
    if proposal:
      counts["proposed"] += 1
      if visible(row["transaktionsdatum"]):
        push(
          "proposed",
          {
            **base,
            "bucket": "proposed",
            "linked_journal_entry_id": row.get("journal_entry_id"),
            "link_problem": link_problem,
            "proposal": proposal,
            "actions": ["match", "book", "ignore"],
          },
        )
    else:
      counts["unmatched_external"] += 1
      if visible(row["transaktionsdatum"]):
        push(
          "unmatched_external",
          {
            **base,
            "bucket": "unmatched_external",
            "linked_journal_entry_id": row.get("journal_entry_id"),
            "link_problem": link_problem,
            "proposal": None,
            "actions": ["match", "book", "unmatch"] if link_problem else ["book", "match", "ignore"],
          },
        )

  settled_storno: set[str] = set()
  for entry in ledger_entries.values():
    head, amount = entry["head"], entry["amount"]
    if head["status"] != "reversed" or not head.get("reversed_by_id") or head["id"] in live_linked:
      continue
    reversal = ledger_entries.get(head["reversed_by_id"])
    if (
      not reversal
      or reversal["head"]["status"] != "posted"
      or reversal["head"].get("source_type") != "storno"
      or reversal["head"].get("reverses_id") != head["id"]
      or reversal["head"]["id"] in live_linked
      or round_ore(amount + reversal["amount"]) != 0
    ):
      continue
    settled_storno.add(head["id"])
    settled_storno.add(reversal["head"]["id"])

  settled_annulment = await _find_settled_annulment_ids(
    session,
    company_id,
    [
      e
      for e in ledger_entries.values()
      if e["amount"] != 0
      and e["head"]["status"] == "posted"
      and e["head"].get("source_type") == "import"
      and not e["head"].get("reverses_id")
      and not e["head"].get("reversed_by_id")
      and e["head"]["id"] not in live_linked
      and e["head"]["id"] not in settled_storno
      and e["head"]["id"] not in floor_ids
    ],
  )

  unlinked_ledger_total = Decimal(0)
  awaiting_from = add_days_iso(cutoff_date, -AWAITING_EXTERNAL_DAYS)
  for entry in sorted(ledger_entries.values(), key=lambda e: e["head"]["entry_date"]):
    head, amount = entry["head"], entry["amount"]
    if head["id"] in live_linked or head["id"] in settled_storno or head["id"] in settled_annulment:
      continue
    if head["id"] in floor_ids or amount == 0:
      continue
    unlinked_ledger_total = round_ore(unlinked_ledger_total + amount)
    counts["unmatched_ledger"] += 1
    if older_than_window(head["entry_date"]):
      older_unmatched += 1
    if not visible(head["entry_date"]):
      continue
    push(
      "unmatched_ledger",
      {
        "item_id": head["id"],
        "item_type": "journal_entry",
        "side": "ledger",
        "bucket": "unmatched_ledger",
        "date": head["entry_date"],
        "description": head.get("description") or "",
        "amount": amount,
        "currency": "SEK",
        "voucher_number": head.get("voucher_number"),
        "voucher_series": head.get("voucher_series"),
        "entry_status": head["status"],
        "awaiting_external": head["entry_date"] >= awaiting_from,
        "actions": ["review", "match"],
      },
    )

  upcoming_total = Decimal(0)
  for row in upcoming:
    amount = round_ore(db.num(row.get("belopp_skatteverket")))
    upcoming_total = round_ore(upcoming_total + amount)
    push(
      "upcoming",
      {
        "item_id": row["id"],
        "item_type": "skattekonto_transaction",
        "side": "external",
        "bucket": "upcoming",
        "date": row.get("forfallodatum") or row["transaktionsdatum"],
        "description": row["transaktionstext"],
        "amount": amount,
        "currency": "SEK",
        "actions": [],
      },
    )

  all_booked_total = Decimal(0)
  for r in booked:
    all_booked_total = round_ore(all_booked_total + db.num(r.get("belopp_skatteverket")))
  saldo = snapshot[0] if snapshot else None
  saldo_at_start = None if saldo is None else round_ore(saldo - all_booked_total)
  opening_difference = None if saldo_at_start is None or ledger_before is None else round_ore(saldo_at_start - ledger_before)
  difference = None if saldo is None or ledger_balance is None else round_ore(saldo - ledger_balance)
  unexplained = (
    None
    if difference is None or opening_difference is None
    else round_ore(difference - opening_difference - unlinked_external_total - ignored_total + unlinked_ledger_total)
  )
  is_reconciled = (
    bool(snapshot)
    and not ledger_read_failed
    and counts["unmatched_external"] == 0
    and counts["proposed"] == 0
    and counts["unmatched_ledger"] == 0
    and abs(opening_difference or 0) < Decimal("0.01")
    and abs(unexplained or 0) < Decimal("0.01")
  )

  bridge: list[dict[str, Any]] = [
    {
      "key": "external_balance",
      "label_sv": "Saldo hos Skatteverket",
      "label_en": "Balance at Skatteverket",
      "amount": saldo if saldo is not None else 0,
      "count": None,
      "items_bucket": None,
    },
    {
      "key": "unmatched_external",
      "label_sv": "Händelser som saknas i bokföringen",
      "label_en": "Events missing from the ledger",
      "amount": round_ore(-unlinked_external_total),
      "count": counts["unmatched_external"] + counts["proposed"],
      "items_bucket": "unmatched_external",
    },
    {
      "key": "unmatched_ledger",
      "label_sv": "Rader på 1630 utan händelse hos Skatteverket",
      "label_en": "1630 lines without a Skatteverket event",
      "amount": unlinked_ledger_total,
      "count": counts["unmatched_ledger"],
      "items_bucket": "unmatched_ledger",
    },
  ]
  if counts["ignored"] > 0:
    bridge.append(
      {
        "key": "ignored",
        "label_sv": "Ignorerade händelser",
        "label_en": "Ignored events",
        "amount": round_ore(-ignored_total),
        "count": counts["ignored"],
        "items_bucket": "ignored",
      }
    )
  if opening_difference is not None and abs(opening_difference) >= Decimal("0.01"):
    at = history_start or cutoff_date
    bridge.append(
      {
        "key": "opening_difference",
        "label_sv": f"Ingående skillnad per {at}",
        "label_en": f"Opening difference at {at}",
        "amount": round_ore(-opening_difference),
        "count": None,
        "items_bucket": None,
      }
    )
  bridge.append(
    {
      "key": "ledger_balance",
      "label_sv": "Bokfört på 1630",
      "label_en": "Booked on 1630",
      "amount": ledger_balance if ledger_balance is not None else 0,
      "count": None,
      "items_bucket": None,
    }
  )

  status = {
    "account_key": SKATTEKONTO_ACCOUNT_KEY,
    "kind": "skattekonto",
    "account_number": skatteverket.SKATTEKONTO_ACCOUNT,
    "currency": "SEK",
    "window": {"from": window_from, "to": window_to},
    "as_of": as_of,
    "stale": stale,
    "external_balance": saldo,
    "ledger_balance": ledger_balance,
    "difference": difference,
    "unexplained_difference": unexplained,
    "is_reconciled": is_reconciled,
    "bridge": bridge,
    "counts": counts,
    "skattekonto": {
      "saldo_skatteverket": saldo,
      "fetched_at": _iso_ms(snapshot[1]) if snapshot else None,
      "history_start": history_start,
      "opening_difference": opening_difference,
      "upcoming_count": len(upcoming),
      "upcoming_total": upcoming_total,
      "ledger_balance_before_start": ledger_before,
    },
    "bank": None,
  }
  return SkattekontoReconciliationResult(
    status=status,
    items=items,
    items_truncated=[k for k in BUCKETS if len(items[k]) >= MAX_ITEMS_PER_BUCKET],
    older_unmatched_count=older_unmatched,
    ledger_read_failed=ledger_read_failed,
  )
