"""The skattekonto reconciliation (port of src/lib/reconciliation/skattekonto-reconciliation.ts): what Skatteverket
says, what the ledger says, and the rows that explain the gap. "1630" here means the company's skattekonto account
(skatteverket.resolve_skattekonto_account): 2012 for an enskild firma that runs it in eget kapital.

Identity (matched pairs cancel by construction):

  saldo_at_start     = saldo_skatteverket - sum(SKV-posted rows in the history)
  opening_difference = saldo_at_start - ledger balance before history_start (less the rows linked to entries before it)
  difference         = saldo_skatteverket - ledger balance at the snapshot
  unexplained        = difference - opening_difference - sum(unlinked SKV rows) - sum(ignored SKV rows)
                       + sum(unlinked 1630 entries and remainders)

One rule for every link: it explains exactly the linked rows' amount of its verifikat. What the verifikat holds on 1630
beyond them is its remainder and stays on the ledger side, or in the opening balance when the verifikat is the IB or
dated before the history. A non-zero `unexplained` is an integrity finding, never a user task.

Anchored at the snapshot instant; the ledger is floored at the latest ingående balans on 1630. Open rows from before
history_start are listed in `before_history`, outside every sum and count. Storno pairs (in-app and imported) and
verifikat settled against each other (ledger_settlement_store) settle themselves. The saldo counts only while the
company is connected to Skatteverket: without a connection the status is the never-fetched one, saldo None.

The TS's chunked / paged reads are single SQL reads; the item and bucket logic is the TS's line for line. Amounts are
Decimals, except the per-entry 1630 nets, which the TS sums in doubles (to_double in, roundOre on the double,
from_double out).
"""

import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso, days_between_iso, to_iso_date, today_iso_stockholm
from api.common.js_json import js_number, js_to_number
from api.common.logger import create_logger
from api.money import from_double, round_ore, round_ore_double, to_double
from api.reconciliation import db
from api.reconciliation.gl_balance import OpeningBalanceFloor, find_opening_balance_floor, sum_account_balance
from api.reconciliation.ledger_settlement_store import LedgerSettlementMember, resolve_ledger_settlements
from api.reconciliation.schemas import AWAITING_EXTERNAL_DAYS, SKATTEKONTO_ACCOUNT_KEY, STALE_AFTER_DAYS
from api.reconciliation.skattekonto_ledger_plan import LedgerPlanItem, PlannedLedgerLink, plan_skattekonto_ledger_links, to_ore
from api.skatteverket import service as skatteverket

log = create_logger("reconciliation/skattekonto")

SKATTEVERKET_EXTENSION_ID = "skatteverket"
BALANCE_SNAPSHOT_KEY = "skattekonto_balance_snapshot"
MAX_ITEMS_PER_BUCKET = 500
MAX_COVER_ENTRY_IDS = 10
"""Covering verifikat named on the public status block; the count is always complete."""
MAX_HOLDER_IDS = 20
"""Holder ids listed per verifikat (held_by_uncounted_rows); the count and amount cover all of them."""

BUCKETS = ("proposed", "unmatched_external", "unmatched_ledger", "matched", "ignored", "upcoming", "before_history")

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


async def _fetch_ledger_entries(session: AsyncSession, company_id: Any, from_date: str | None, cutoff_date: str, account: str) -> dict[str, dict[str, Any]]:
  """All 1630 movement per journal entry in [from_date, cutoff_date] over posted + reversed entries, netted per entry."""
  where = ["je.company_id = CAST(:c AS uuid)", "je.status IN ('posted', 'reversed')", "je.entry_date <= CAST(:cutoff AS date)", "l.account_number = :acct"]
  params: dict[str, Any] = {"c": str(company_id), "cutoff": datetime.fromisoformat(cutoff_date).date(), "acct": account}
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


async def _fetch_entry_ids_on_account(session: AsyncSession, company_id: Any, entry_ids: list[str], account: str) -> set[str]:
  """fetchEntryIdsOnAccount: which of the entries have a line on the account at all. A linked row's amount leaves the
  opening balance only for such an entry; a link to a verifikat without one stays an integrity finding."""
  found = await db.rows(
    session,
    """
    SELECT DISTINCT je.id FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
     WHERE je.company_id = CAST(:c AS uuid) AND je.status IN ('posted', 'reversed') AND je.id = ANY(CAST(:ids AS uuid[]))
       AND l.account_number = :acct
    """,
    {"c": str(company_id), "ids": entry_ids, "acct": account},
  )
  return {e["id"] for e in found}


def _or_zero_double(value: Any) -> float:
  """`Number(x || 0)` on a numeric column: the double the TS summed."""
  return to_double(db.num(value))


async def _find_settled_annulment_ids(session: AsyncSession, company_id: Any, open_: list[dict[str, Any]], account: str) -> set[str]:
  settled: set[str] = set()
  ore_amounts = {to_ore(e["amount"]) for e in open_}
  mirrored = [e for e in open_ if -to_ore(e["amount"]) in ore_amounts]
  if len(mirrored) < 2:
    return settled
  dates = sorted(e["head"]["entry_date"] for e in mirrored)
  try:
    async with session.begin_nested():
      pairs = await skatteverket.load_imported_storno_pairs(session, company_id, dates[0], dates[-1], account)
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


def _proposal_from(head: dict[str, Any], row: dict[str, Any], group_ids: list[str], account: str) -> dict[str, Any]:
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
      f"summan av {len(group_ids)} händelser är exakt beloppet på {account}" if combined else f"exakt belopp på {account}",
      f"{'NaN' if isinstance(days, float) and math.isnan(days) else abs(int(days))} dagars avstånd",
    ],
  }
  if combined:
    proposal["external_ids"] = group_ids
  return proposal


def _covering_entry(head: dict[str, Any], open_amount: Decimal) -> dict[str, Any]:
  """SkattekontoCoveringEntry: `open_amount` is what no Skatteverket row is linked to, the 1630 net or its remainder."""
  return {
    "journal_entry_id": head["id"],
    "voucher_number": head.get("voucher_number"),
    "voucher_series": head.get("voucher_series"),
    "entry_date": head["entry_date"],
    "description": head.get("description") or "",
    "status": head["status"],
    "open_amount": open_amount,
  }


def _propose_ledger_plan(
  planned: list[PlannedLedgerLink], heads: dict[str, dict[str, Any]], items: dict[str, list[dict[str, Any]]], counts: dict[str, int], account: str
) -> None:
  """proposeLedgerPlan: every planned row moves from unmatched_external to proposed, naming the verifikat that holds it
  and, for a group, every row of it. The counts move whether or not the rows are in the window; no total changes."""
  proposal_by_row: dict[str, dict[str, Any]] = {}
  for link in planned:
    head = heads.get(link.journal_entry_id)
    if not head:
      continue
    count = len(link.event_ids)
    proposal = {
      "journal_entry_id": head["id"],
      "voucher_number": head.get("voucher_number"),
      "voucher_series": head.get("voucher_series"),
      "entry_date": head["entry_date"],
      "description": head.get("description") or "",
      "entry_status": head["status"],
      "confidence": 0.9,
      "reasons": [
        f"summan av {count} händelser är exakt verifikatets belopp på {account}" if count > 1 else f"exakt belopp på {account}",
        f"samma dag, {link.from_date}" if link.from_date == link.to_date else f"{link.from_date} till {link.to_date}",
      ],
      **({"external_ids": link.event_ids} if count > 1 else {}),
    }
    for event_id in link.event_ids:
      proposal_by_row[event_id] = proposal
  if not proposal_by_row:
    return
  counts["unmatched_external"] -= len(proposal_by_row)
  counts["proposed"] += len(proposal_by_row)
  moved = [
    {**item, "bucket": "proposed", "proposal": proposal_by_row[item["item_id"]], "actions": ["match", "book", "ignore"]}
    for item in items["unmatched_external"]
    if item["item_id"] in proposal_by_row
  ]
  items["unmatched_external"] = [item for item in items["unmatched_external"] if item["item_id"] not in proposal_by_row]
  items["proposed"] = sorted([*items["proposed"], *moved], key=lambda i: i["date"])[:MAX_ITEMS_PER_BUCKET]


@dataclass(frozen=True)
class DatedAmount:
  date: str
  amount: Decimal
  id: str = ""


@dataclass(frozen=True)
class LedgerCoverPoint:
  through_date: str
  kind: Literal["events_equal", "ledger_agrees"]


def find_ledger_cover_point(
  *, open_events: list[DatedAmount], open_entries: list[DatedAmount], ignored_events: list[DatedAmount], opening_difference: Decimal | None
) -> LedgerCoverPoint | None:
  """findLedgerCoverPoint: are open Skatteverket rows already in the ledger through verifikat on 1630 that no row is
  linked to? Arithmetic only, exact to the öre (crm#1043). At a date d some open verifikat carries, take the open rows
  and verifikat dated on or before d; the rows are covered when either holds:

    events_equal    the open verifikat sum exactly to the open rows.
    ledger_agrees   open verifikat - open rows = opening difference + ignored rows, the bridge identity for "1630 equals
                    Skatteverket at d": what the verifikat hold beyond the rows is from before the fetched history.

  Invariant under linking and under booking a row dated after d. The latest such date wins. Rows netting to zero are
  never a cover, and without an open verifikat there is none."""
  if not open_events or not open_entries:
    return None

  def sum_to(rows: list[DatedAmount], on: str) -> tuple[int, int]:
    taken = [to_ore(r.amount) for r in rows if r.date <= on]
    return sum(taken), len(taken)

  opening_ore = None if opening_difference is None else to_ore(opening_difference)
  found: LedgerCoverPoint | None = None
  for on in sorted({*(e.date for e in open_entries), max(r.date for r in [*open_events, *open_entries])}):
    events_sum, events_count = sum_to(open_events, on)
    entries_sum, entries_count = sum_to(open_entries, on)
    if events_count == 0 or entries_count == 0 or events_sum == 0:
      continue
    gap = entries_sum - events_sum
    if gap == 0:
      found = LedgerCoverPoint(on, "events_equal")
    elif opening_ore is not None and gap - sum_to(ignored_events, on)[0] - opening_ore == 0:
      found = LedgerCoverPoint(on, "ledger_agrees")
  return found


async def _read_connection(session: AsyncSession, company_id: Any) -> str:
  """The Skatteverket connection; a failed read never says "not connected"."""
  try:
    async with session.begin_nested():
      return await skatteverket.read_skatteverket_connection(session, company_id)
  except Exception as err:
    log.warn("skatteverket connection read failed", {"companyId": str(company_id), "error": str(err)})
    return "unknown"


def _in_window(d: str, from_: str | None, to: str | None) -> bool:
  if from_ and d < from_:
    return False
  return not (to and d > to)


@dataclass
class SkattekontoReconciliationResult:
  """The ReconciliationStatus dict plus the item buckets (SkattekontoReconciliationResult in the TS). `open_ledger`
  (skattekontoOpenLedger: the open ledger list by verifikat id, complete and uncapped) and `planned_holds`
  (skattekontoPlannedHolds: the ledger plan by row id, complete and unwindowed) stay off the serialised status."""

  status: dict[str, Any]
  items: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
  items_truncated: list[str] = field(default_factory=list)
  older_unmatched_count: int = 0
  ledger_read_failed: bool = False
  # The open rows the ledger already holds through unlinked verifikat (find_ledger_cover_point), complete.
  cover: dict[str, Any] | None = None
  open_ledger: dict[str, dict[str, Any]] = field(default_factory=dict)
  planned_holds: dict[str, dict[str, Any]] = field(default_factory=dict)

  def as_dict(self) -> dict[str, Any]:
    return {
      **self.status,
      "items": self.items,
      "items_truncated": self.items_truncated,
      "older_unmatched_count": self.older_unmatched_count,
      "ledger_read_failed": self.ledger_read_failed,
      "cover": self.cover,
    }


async def get_skattekonto_reconciliation_status(
  session: AsyncSession,
  company_id: Any,
  *,
  today: str | None = None,
  window_from: str | None = None,
  window_to: str | None = None,
  account: str | None = None,
) -> SkattekontoReconciliationResult | None:
  """getSkattekontoReconciliationStatus. None when the company has neither a saldo snapshot nor any skattekonto rows
  (account not configured). The window scopes the item lists only. `account`: the skattekonto account when the caller
  already resolved it."""
  today = today or today_iso_stockholm()
  stored_snapshot = await _read_snapshot(session, company_id)
  rows = await _fetch_rows(session, company_id)
  connection = await _read_connection(session, company_id)
  snapshot = None if connection == "not_connected" else stored_snapshot
  saldo_missing_reason = None if snapshot else "not_connected" if connection == "not_connected" else "not_fetched"
  if not snapshot and not rows:
    return None
  account = account or await skatteverket.resolve_skattekonto_account(session, company_id)

  cutoff_date = to_iso_date(snapshot[1]) if snapshot else today
  as_of = _iso_ms(snapshot[1]) if snapshot else f"{today}T00:00:00.000Z"
  stale_days = days_between_iso(cutoff_date, today)
  stale = not snapshot or (not (isinstance(stale_days, float) and math.isnan(stale_days)) and stale_days > STALE_AFTER_DAYS)

  ledger_read_failed = False
  floor: OpeningBalanceFloor | None = None
  try:
    async with session.begin_nested():
      floor = await find_opening_balance_floor(session, company_id, account, cutoff_date)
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

  def open_row(r: dict[str, Any]) -> bool:
    return not r.get("journal_entry_id") and not r.get("is_ignored")

  # A row before the history needs its link (see keep), or, while open, its proposal (before_history).
  referenced: list[str] = []
  for r in booked_to_cutoff:
    for x in [r.get("journal_entry_id"), r.get("suggested_journal_entry_id")] if in_history(r) or open_row(r) else [r.get("journal_entry_id")]:
      if x:
        referenced.append(x)
  heads = await _fetch_entry_heads(session, company_id, referenced)

  def keep(r: dict[str, Any]) -> bool:
    if not history_start or r["transaktionsdatum"] >= history_start:
      return True
    head = heads.get(r["journal_entry_id"]) if not r.get("is_ignored") and r.get("journal_entry_id") else None
    return bool(head and head["status"] == "posted" and head["entry_date"] >= history_start and head["entry_date"] <= cutoff_date)

  booked = [r for r in booked_to_cutoff if keep(r)]
  # The open rows the line above leaves out: the IB carries them, so they are only listed (crm#1153).
  before_history = [r for r in booked_to_cutoff if skatteverket.is_skattekonto_row_before_history(r, history_start)]

  # Rows that point at a verifikat without being counted below (upcoming, after the fetched saldo, or before the
  # history). The verifikat stays open with its whole amount but names them, and is never proposed for another row: a
  # new link is judged with these rows on it (crm#1846).
  counted_row_ids = {r["id"] for r in booked}
  uncounted_holders: dict[str, tuple[list[str], Decimal]] = {}
  for r in rows:
    if not r.get("journal_entry_id") or r.get("is_ignored") or r["id"] in counted_row_ids:
      continue
    ids, held = uncounted_holders.get(r["journal_entry_id"], ([], Decimal(0)))
    uncounted_holders[r["journal_entry_id"]] = ([*ids, r["id"]], round_ore(held + db.num(r.get("belopp_skatteverket"))))

  ledger_entries: dict[str, dict[str, Any]] = {}
  try:
    async with session.begin_nested():
      ledger_entries = await _fetch_ledger_entries(session, company_id, history_start, cutoff_date, account)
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
    ledger_balance = await sum_account_balance(session, company_id, account, cutoff_date=cutoff_date, **since_floor)
    if not history_start:
      ledger_before_by_date = Decimal(0)
    elif floor and history_start == floor.date:
      ledger_before_by_date = floor.amount
    else:
      ledger_before_by_date = await sum_account_balance(session, company_id, account, before_date=history_start, **since_floor)
  # The rows linked to those entries, not the entries' whole net: what a verifikat holds beyond them (rows from before
  # the fetched history) stays opening balance.
  linked_before_start: Decimal | None = Decimal(0)
  if linked_before_start_ids:
    try:
      async with session.begin_nested():
        before_start_on_account = await _fetch_entry_ids_on_account(session, company_id, linked_before_start_ids, account)
      for r in booked:
        if not r.get("is_ignored") and r.get("journal_entry_id") in before_start_on_account and heads[r["journal_entry_id"]]["status"] == "posted":
          linked_before_start = round_ore(linked_before_start + db.num(r.get("belopp_skatteverket")))
    except Exception as err:
      log.warn("linked entries before history start read failed", {"companyId": str(company_id), "error": str(err)})
      linked_before_start = None
  ledger_before = None if ledger_before_by_date is None or linked_before_start is None else round_ore(ledger_before_by_date - linked_before_start)
  if ledger_balance is None or ledger_before is None:
    ledger_read_failed = True

  live_linked: set[str] = set()
  # What the live links explain of each verifikat: the rows' sum and count.
  linked_by_entry: dict[str, tuple[Decimal, int]] = {}
  # Complete, unwindowed and uncapped, for the plan and the cover below.
  open_events: list[DatedAmount] = []
  ignored_events: list[DatedAmount] = []
  open_entries: list[tuple[dict[str, Any], Decimal]] = []
  # The rows a standing proposal names and its verifikat, which the ledger plan leaves to it.
  proposed_row_ids: set[str] = set()
  proposed_entry_ids: set[str] = set()
  # Open rows whose link points at a reversed, draft or missing verifikat: a new link refuses them until unlinked.
  dead_link_row_ids: set[str] = set()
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
      ignored_events.append(DatedAmount(row["transaktionsdatum"], amount))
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
      linked_sum, linked_count = linked_by_entry.get(row["journal_entry_id"], (Decimal(0), 0))
      linked_by_entry[row["journal_entry_id"]] = (round_ore(linked_sum + amount), linked_count + 1)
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
    open_events.append(DatedAmount(row["transaktionsdatum"], amount, row["id"]))
    if row.get("journal_entry_id"):
      dead_link_row_ids.add(row["id"])
    if older_than_window(row["transaktionsdatum"]):
      older_unmatched += 1

    suggested_head = heads.get(row["suggested_journal_entry_id"]) if row.get("suggested_journal_entry_id") else None
    proposal = (
      _proposal_from(
        suggested_head, row, [row["id"]] if row.get("journal_entry_id") else open_rows_by_suggestion.get(suggested_head["id"], [row["id"]]), account
      )
      if suggested_head and suggested_head["status"] != "reversed" and suggested_head["id"] not in live_linked and suggested_head["id"] not in uncounted_holders
      else None
    )
    if proposal:
      counts["proposed"] += 1
      proposed_row_ids.add(row["id"])
      proposed_entry_ids.add(proposal["journal_entry_id"])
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
    account,
  )

  # Ledger entries in the comparable history that no storno settles and no live link explains in full: an unlinked
  # verifikat with its 1630 net, a linked one with its remainder. The IB is the opening balance, not a row.
  open_candidates: list[tuple[dict[str, Any], Decimal, Decimal, tuple[Decimal, int] | None]] = []
  for entry in sorted(ledger_entries.values(), key=lambda e: e["head"]["entry_date"]):
    head, entry_amount = entry["head"], entry["amount"]
    if head["id"] in settled_storno or head["id"] in settled_annulment or head["id"] in floor_ids:
      continue
    linked = linked_by_entry.get(head["id"])
    amount = round_ore(entry_amount - linked[0]) if linked else entry_amount
    if amount != 0:
      open_candidates.append((head, entry_amount, amount, linked))

  # Verifikat settled against each other on 1630 (what a 1:N link writes beside its row link) leave unmatched_ledger
  # together while their open amounts sum to zero, so no total moves. The skattekonto ledger is not windowed: a member
  # outside this list is not open, so its settlement does not hold.
  async def nothing_outside(_from: str, _to: str) -> dict[str, Decimal | None]:
    return {}

  settlements = (
    await resolve_ledger_settlements(session, company_id, account, {head["id"]: amount for head, _, amount, _ in open_candidates}, nothing_outside)
    if len(open_candidates) >= 2
    else None
  )

  def settlement_of(member: LedgerSettlementMember, state: str) -> dict[str, Any]:
    counterparts = []
    for m in settlements.groups.get(member.settlement_id, []) if settlements else []:
      if m.journal_entry_id == member.journal_entry_id:
        continue
      other = (ledger_entries.get(m.journal_entry_id) or {}).get("head") or {}
      counterparts.append(
        {
          "journal_entry_id": m.journal_entry_id,
          "voucher_series": other.get("voucher_series"),
          "voucher_number": other.get("voucher_number"),
          "entry_date": other.get("entry_date"),
          "amount": m.amount,
        }
      )
    return {
      "settlement_id": member.settlement_id,
      "state": state,
      "settled_at": member.settled_at,
      "settled_by": member.settled_by,
      "counterparts": counterparts,
    }

  unlinked_ledger_total = Decimal(0)
  awaiting_from = add_days_iso(cutoff_date, -AWAITING_EXTERNAL_DAYS)
  open_ledger: dict[str, dict[str, Any]] = {}
  for head, entry_amount, amount, linked in open_candidates:
    holders = uncounted_holders.get(head["id"])
    ledger_item: dict[str, Any] = {
      "item_id": head["id"],
      "item_type": "journal_entry",
      "side": "ledger",
      "date": head["entry_date"],
      "description": head.get("description") or "",
      "amount": amount,
      "currency": "SEK",
      "voucher_number": head.get("voucher_number"),
      "voucher_series": head.get("voucher_series"),
      "entry_status": head["status"],
    }
    if linked:
      ledger_item["partially_linked"] = {"entry_amount": entry_amount, "linked_amount": linked[0], "linked_count": linked[1]}
    if holders:
      ledger_item["held_by_uncounted_rows"] = {"count": len(holders[0]), "amount": holders[1], "external_ids": holders[0][:MAX_HOLDER_IDS]}
    settled = settlements.settled.get(head["id"]) if settlements else None
    if settled:
      if visible(head["entry_date"]):
        push("matched", {**ledger_item, "bucket": "matched", "settlement": settlement_of(settled.member, "settled"), "actions": ["unmatch"]})
      continue
    unlinked_ledger_total = round_ore(unlinked_ledger_total + amount)
    open_entries.append((head, amount))
    open_ledger[head["id"]] = {"journal_entry_id": head["id"], "amount": amount, "status": head["status"], "entry_date": head["entry_date"]}
    counts["unmatched_ledger"] += 1
    if older_than_window(head["entry_date"]):
      older_unmatched += 1
    if not visible(head["entry_date"]):
      continue
    broken = settlements.broken.get(head["id"]) if settlements else None
    push(
      "unmatched_ledger",
      {
        **ledger_item,
        "bucket": "unmatched_ledger",
        "awaiting_external": head["entry_date"] >= awaiting_from,
        **({"settlement": settlement_of(broken, "broken")} if broken else {}),
        "actions": ["review", "match", "unmatch"] if broken else ["review", "match"],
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
        # An upcoming row booked ahead holds its verifikat already.
        **({"linked_journal_entry_id": row["journal_entry_id"]} if row.get("journal_entry_id") else {}),
        "actions": [],
      },
    )

  # Listed only: no total, count or cover reads them. A standing proposal (often the imported verifikat that holds the
  # event) rides along; a verifikat some row already links to is not offered.
  linked_entry_ids = {r["journal_entry_id"] for r in booked_to_cutoff if r.get("journal_entry_id")}
  before_history_by_suggestion: dict[str, list[str]] = {}
  for row in before_history:
    if row.get("suggested_journal_entry_id"):
      before_history_by_suggestion.setdefault(row["suggested_journal_entry_id"], []).append(row["id"])
  before_history_total = Decimal(0)
  for row in before_history:
    amount = round_ore(db.num(row.get("belopp_skatteverket")))
    before_history_total = round_ore(before_history_total + amount)
    if not visible(row["transaktionsdatum"]):
      continue
    suggested_head = heads.get(row["suggested_journal_entry_id"]) if row.get("suggested_journal_entry_id") else None
    push(
      "before_history",
      {
        "item_id": row["id"],
        "item_type": "skattekonto_transaction",
        "side": "external",
        "bucket": "before_history",
        "date": row["transaktionsdatum"],
        "description": row["transaktionstext"],
        "amount": amount,
        "currency": "SEK",
        "linked_journal_entry_id": None,
        "proposal": _proposal_from(suggested_head, row, before_history_by_suggestion[suggested_head["id"]], account)
        if suggested_head and suggested_head["status"] != "reversed" and suggested_head["id"] not in linked_entry_ids
        else None,
        "before_history": True,
        "actions": ["match", "ignore"],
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

  # Rows that exactly one open verifikat holds (a monthly summary from the previous system, PH 171) become proposals.
  # Not on a failed ledger read.
  planned_holds: dict[str, dict[str, Any]] = {}
  if not ledger_read_failed:
    planned = plan_skattekonto_ledger_links(
      [LedgerPlanItem(e.id, e.date, e.amount, e.id not in dead_link_row_ids) for e in open_events if e.id not in proposed_row_ids],
      [
        # A verifikat a link refuses: not posted, or held by rows already.
        LedgerPlanItem(head["id"], head["entry_date"], amount, head["status"] == "posted" and head["id"] not in uncounted_holders)
        for head, amount in open_entries
        if head["id"] not in proposed_entry_ids
      ],
    )
    open_by_id = {head["id"]: (head, amount) for head, amount in open_entries}
    _propose_ledger_plan(planned, {entry_id: head for entry_id, (head, _) in open_by_id.items()}, items, counts, account)
    for link in planned:
      hold = {
        "entry": _covering_entry(*open_by_id[link.journal_entry_id]),
        "event_ids": link.event_ids,
        "total": link.total,
        "from_date": link.from_date,
        "to_date": link.to_date,
      }
      planned_holds.update(dict.fromkeys(link.event_ids, hold))

  # Open rows the ledger already holds through open verifikat. Not computed on a failed ledger read: an empty ledger
  # side would read as "nothing covers anything".
  cover_point = (
    None
    if ledger_read_failed
    else find_ledger_cover_point(
      open_events=open_events,
      open_entries=[DatedAmount(head["entry_date"], amount, head["id"]) for head, amount in open_entries],
      ignored_events=ignored_events,
      opening_difference=opening_difference,
    )
  )
  cover: dict[str, Any] | None = None
  if cover_point:
    covered_events = [e for e in open_events if e.date <= cover_point.through_date]
    covering_entries = sorted((e for e in open_entries if e[0]["entry_date"] <= cover_point.through_date), key=lambda e: -abs(e[1]))
    cover = {
      "account_number": account,
      "through_date": cover_point.through_date,
      "kind": cover_point.kind,
      "event_ids": [e.id for e in covered_events],
      "event_count": len(covered_events),
      "event_total": sum((e.amount for e in covered_events), Decimal(0)),
      "entries": [_covering_entry(head, amount) for head, amount in covering_entries],
      "entry_total": sum((amount for _, amount in covering_entries), Decimal(0)),
    }
    covered_ids = set(cover["event_ids"])
    for item in [*items["proposed"], *items["unmatched_external"]]:
      if item["item_id"] in covered_ids:
        item["covered_by_ledger"] = True

  is_reconciled = (
    bool(snapshot)
    and not ledger_read_failed
    and counts["unmatched_external"] == 0
    and counts["proposed"] == 0
    and counts["unmatched_ledger"] == 0
    and abs(opening_difference or 0) < Decimal("0.01")
    and abs(unexplained or 0) < Decimal("0.01")
  )

  # A balance this status does not know is no bridge line (crm#1701): the status carries None; readers say unknown.
  bridge: list[dict[str, Any]] = []
  if saldo is not None:
    bridge.append(
      {
        "key": "external_balance",
        "label_sv": "Saldo hos Skatteverket",
        "label_en": "Balance at Skatteverket",
        "amount": saldo,
        "count": None,
        "items_bucket": None,
      }
    )
  bridge += [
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
      "label_sv": f"Rader på {account} utan händelse hos Skatteverket",
      "label_en": f"{account} lines without a Skatteverket event",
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
  if ledger_balance is not None:
    bridge.append(
      {
        "key": "ledger_balance",
        "label_sv": f"Bokfört på {account}",
        "label_en": f"Booked on {account}",
        "amount": ledger_balance,
        "count": None,
        "items_bucket": None,
      }
    )

  status = {
    "account_key": SKATTEKONTO_ACCOUNT_KEY,
    "kind": "skattekonto",
    "account_number": account,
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
      "saldo_missing_reason": saldo_missing_reason,
      "fetched_at": _iso_ms(snapshot[1]) if snapshot else None,
      "history_start": history_start,
      "opening_difference": opening_difference,
      "upcoming_count": len(upcoming),
      "upcoming_total": upcoming_total,
      "ledger_balance_before_start": ledger_before,
      "before_history_count": len(before_history),
      "before_history_total": before_history_total,
      "covered": {
        "through_date": cover["through_date"],
        "kind": cover["kind"],
        "event_count": cover["event_count"],
        "event_total": cover["event_total"],
        "journal_entry_ids": [e["journal_entry_id"] for e in cover["entries"][:MAX_COVER_ENTRY_IDS]],
        "entry_count": len(cover["entries"]),
      }
      if cover
      else None,
    },
    "bank": None,
  }
  return SkattekontoReconciliationResult(
    status=status,
    items=items,
    items_truncated=[k for k in BUCKETS if len(items[k]) >= MAX_ITEMS_PER_BUCKET],
    older_unmatched_count=older_unmatched,
    ledger_read_failed=ledger_read_failed,
    cover=cover,
    open_ledger=open_ledger,
    planned_holds=planned_holds,
  )
