"""The rows behind one account's bridge, bucketed and paginated (port of src/lib/reconciliation/items.ts, ported early
by reconciliation.api.01)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_lines_by_entry_ids
from api.bookkeeping.ledger_line_amount import ledger_line_amount_in
from api.common.db_error import db_error
from api.common.logger import create_logger
from api.currency.currency_utils import is_kronor_currency
from api.money import from_double, round_ore, round_ore_double, to_double
from api.reconciliation import bank_items, db
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.bank_items import BankItemRead
from api.reconciliation.covering_set_candidate import propose_covering_sets
from api.reconciliation.ledger_settlement_store import LedgerSettlementMember, fetch_live_ledger_settlements, resolve_ledger_settlements
from api.reconciliation.schemas import parse_account_key
from api.transactions.bank_link import is_bank_movement_entry
from api.transactions.stale_bank_anchor import find_stale_bank_anchors

log = create_logger("reconciliation.items")

type Row = dict[str, Any]

DEFAULT_ITEMS_LIMIT = 50
MAX_ITEMS_LIMIT = 200

MATCHED_PREFIX_MAX = 2 * MAX_ITEMS_LIMIT
"""Matched bank rows the first read returns ahead of the page's end, so a page that reaches into them needs no second
read of the window. Deeper pages read their slice on their own."""

# before_history is not in it: those rows are outside the bridge and are listed only when asked for by name.
BUCKET_ORDER: tuple[str, ...] = ("proposed", "unmatched_external", "unmatched_ledger", "ignored", "upcoming", "matched")


def _clamp_limit(limit: float | None) -> int:
  if not limit or limit != limit or limit in (float("inf"), float("-inf")) or limit < 1:
    return DEFAULT_ITEMS_LIMIT
  return min(int(limit // 1), MAX_ITEMS_LIMIT)


def _page(all_items: list[dict[str, Any]], limit: int, offset: int) -> dict[str, Any]:
  items = all_items[offset : offset + limit]
  has_more = offset + limit < len(all_items)
  return {
    "items": items,
    "count": len(items),
    "total_count": len(all_items),
    "has_more": has_more,
    **({"next_offset": offset + limit} if has_more else {}),
    "older_unmatched_count": 0,
  }


async def _attach_entries(session: AsyncSession, company_id: Any, items: list[dict[str, Any]], bare_proposals: list[dict[str, Any]] | None = None) -> None:
  """linked_entry on matched items, and the label, date and text of persisted proposals."""
  bare = bare_proposals or []
  ids = list(dict.fromkeys(x for x in [*(i.get("linked_journal_entry_id") for i in items), *(p["journal_entry_id"] for p in bare)] if x))
  if not ids:
    return
  by_id: dict[str, dict[str, Any]] = {}
  for start in range(0, len(ids), 200):
    part = ids[start : start + 200]
    found = await db.guarded(
      session,
      lambda part=part: db.rows(
        session,
        """
        SELECT id, entry_date, voucher_series, voucher_number, description FROM journal_entries
         WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
        """,
        {"c": str(company_id), "ids": part},
      ),
      [],
    )
    for r in found:
      by_id[r["id"]] = {
        "entry_date": r["entry_date"],
        "voucher_series": r.get("voucher_series"),
        "voucher_number": r.get("voucher_number"),
        "description": r.get("description") or "",
      }
  for it in items:
    meta = by_id.get(it.get("linked_journal_entry_id") or "")
    if meta:
      it["linked_entry"] = meta
  for p in bare:
    meta = by_id.get(p["journal_entry_id"])
    if not meta:
      continue
    p["entry_date"] = meta["entry_date"]
    p["voucher_series"] = meta["voucher_series"]
    p["voucher_number"] = meta["voucher_number"]
    p["description"] = meta["description"]


async def _read_cash_account(session: AsyncSession, company_id: Any, cash_account_id: str) -> dict[str, Any] | None:
  try:
    async with session.begin_nested():
      return await db.one(
        session,
        "SELECT id, ledger_account, currency, is_primary FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
        {"c": str(company_id), "id": cash_account_id},
      )
  except Exception as err:
    raise RuntimeError(f"Kunde inte hämta kassakonto: {err}") from err


def _currency_of(account: Mapping[str, Any]) -> str:
  """`account.currency ?? 'SEK'`."""
  return "SEK" if account.get("currency") is None else account["currency"]


async def _read_bank_item_rows(
  session: AsyncSession,
  company_id: Any,
  account: Row,
  *,
  window_from: str | None = None,
  window_to: str | None = None,
  with_rows: bool = True,
  with_ledger: bool = False,
  matched_offset: int = 0,
  matched_limit: int = 0,
  matched_after_open: bool = False,
) -> BankItemRead:
  """readBankItemRows: the bank rows of one account's window, aligned to their verifikat, plus on request the ledger
  side. A failed read raises: a partial answer would offer Bokför on a row that is booked."""
  currency = _currency_of(account)
  bank.assert_transaction_scope(account["id"], currency)
  try:
    async with session.begin_nested():
      return await bank_items.get_bank_reconciliation_items(
        session,
        company_id,
        account["ledger_account"],
        currency,
        account["id"],
        # Only the company's primary cash account claims rows with no cash account (scope_transactions_to_account).
        bool(account.get("is_primary")),
        window_from or None,
        window_to or None,
        with_rows=with_rows,
        with_ledger=with_ledger,
        matched_offset=matched_offset,
        matched_limit=matched_limit,
        matched_after_open=matched_after_open,
      )
  except DBAPIError as err:
    raise RuntimeError(f"Kunde inte hämta transaktioner: {db_error(err, None)}") from err


async def _ledger_amounts_in_currency(session: AsyncSession, entry_ids: list[str], ledger_account: str, currency: str) -> dict[str, Decimal | None]:
  """ledgerAmountsInCurrency: what each listed verifikat books on a foreign account, in the account's currency (the
  candidate lines carry kronor only). None for a verifikat with a line that states no amount in the currency, and no
  answer for any when the read fails: the caller then lists it in kronor and says so."""
  try:
    async with session.begin_nested():
      lines = await fetch_lines_by_entry_ids(
        session,
        entry_ids,
        "id, journal_entry_id, debit_amount, credit_amount, currency, amount_in_currency",
        lambda q: q.where("account_number = :ledger_account", ledger_account=ledger_account),
      )
  except Exception as err:
    log.warn("ledger rows listed in kronor: the lines' currency could not be read", {"ledgerAccount": ledger_account, "currency": currency, "error": str(err)})
    return {}
  out: dict[str, float | None] = {}
  for line in lines:
    entry_id = str(line["journal_entry_id"])
    amount = ledger_line_amount_in(line, currency)
    prev = out.get(entry_id, 0.0)
    out[entry_id] = None if prev is None or amount is None else round_ore_double(prev + to_double(amount))
  return {entry_id: None if amount is None else from_double(amount) for entry_id, amount in out.items()}


def _persisted_bank_proposal(tx: dict[str, Any]) -> dict[str, Any] | None:
  """persistedBankProposal: the matcher's persisted 1:1 proposal; _attach_entries fills in its label, date and text."""
  if not tx.get("potential_journal_entry_id"):
    return None
  return {
    "journal_entry_id": tx["potential_journal_entry_id"],
    "voucher_number": None,
    "voucher_series": None,
    "entry_date": tx["date"],
    "description": "",
    "entry_status": "posted",
    "confidence": float(db.num(tx["potential_match_confidence"])) if tx.get("potential_match_confidence") is not None else 0.75,
    "reasons": [tx.get("potential_match_method") or "föreslagen av matcharen"],
  }


async def _bank_covering_sets(session: AsyncSession, company_id: Any, account: Row, rows: Sequence[Row]) -> dict[str, Row]:
  """bankCoveringSets: rows nothing explains 1:1 are searched for a set of unlinked verifikat summing exactly to them
  (#2293) before they are offered as unmatched: "Bokför" is the door only when the ledger has nothing for the row."""
  return await propose_covering_sets(
    session,
    company_id,
    account,
    [
      {"id": t["id"], "date": t["date"], "amount": db.num(t.get("amount")), "currency": t.get("currency")}
      for t in rows
      if not t["is_ignored"] and not t["linked"] and not t.get("potential_journal_entry_id")
    ],
  )


async def read_proposed_bank_rows(session: AsyncSession, company_id: Any, cash_account_id: str) -> list[Row] | None:
  """readProposedBankRows: every bank row of one account in bucket `proposed`, newest first, with its proposal: the
  matcher's persisted 1:1 match, else a covering set of verifikat summing exactly to the row. The rows and the rule are
  the listing's own, so use_proposals links what the list shows (crm#1668). `[{transaction_id, date, method, proposal}]`,
  method the matcher's or the covering set's kind; None when the account is not the company's."""
  account = await _read_cash_account(session, company_id, cash_account_id)
  if not account:
    return None
  read = await _read_bank_item_rows(session, company_id, account)
  covering = await _bank_covering_sets(session, company_id, account, read["open_rows"])
  proposed: list[Row] = []
  for tx in read["open_rows"]:
    if tx["is_ignored"]:
      continue
    persisted = _persisted_bank_proposal(tx)
    proposal = persisted or covering.get(tx["id"])
    if not proposal:
      continue
    method = tx.get("potential_match_method") if persisted else next(iter(proposal["reasons"]), None)
    proposed.append({"transaction_id": tx["id"], "date": tx["date"], "method": method, "proposal": proposal})
  return proposed


async def _offer_ignore_on_stale_anchors(session: AsyncSession, company_id: Any, items: Sequence[Row]) -> None:
  """offerIgnoreOnStaleAnchors: a matched row booked from itself offers no action (PH 194), except a row the user
  created whose verifikat books no bank line: it is no movement on the bank, and ignoring it is its way out (PH 214).
  Asked for the page's matched rows only; a failed read offers nothing new."""
  ids = [i["item_id"] for i in items if i["item_type"] == "transaction" and i["bucket"] == "matched" and not i["actions"] and i.get("linked_journal_entry_id")]
  if not ids:
    return
  rows = await db.guarded(
    session,
    lambda: db.rows(
      session,
      """
      SELECT id, journal_entry_id, cash_account_id, currency, amount, bank_connection_id, import_source, invoice_id, supplier_invoice_id
        FROM transactions WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
      """,
      {"c": str(company_id), "ids": ids},
    ),
    [],
  )
  stale = await find_stale_bank_anchors(session, company_id, rows)
  for item in items:
    if item["item_id"] in stale:
      item["actions"] = ["ignore"]


def _ledger_item(line: Row, amount: Decimal, currency: str) -> Row:
  return {
    "item_id": line["journal_entry_id"],
    "item_type": "journal_entry",
    "side": "ledger",
    "bucket": "unmatched_ledger",
    "date": line["entry_date"],
    "description": line.get("entry_description") or line.get("line_description") or "",
    "amount": amount,
    "currency": currency,
    "voucher_number": line.get("voucher_number"),
    "voucher_series": line.get("voucher_series"),
    "entry_status": "posted",
    "actions": ["match", "review"],
  }


@dataclass(frozen=True)
class _LedgerSide:
  ledger_account: str
  currency: str
  window_from: str | None
  window_to: str | None


async def _bank_ledger_items(session: AsyncSession, side: _LedgerSide, read: BankItemRead) -> dict[str, Row]:
  """One item per verifikat: several lines of one voucher on the account net, as a link settles the voucher, and one
  that 1:N slices settle in part shows only what they leave open (agent feedback seq 854089). On a foreign account the
  bank side is in the account's currency, so a verifikat is listed in that currency when its lines state it, and
  otherwise in kronor, labelled as kronor: a row's amount is always in the row's own currency."""
  lines = read["ledger_lines"]
  open_by_entry = bank.open_amount_by_entry(lines, "SEK")
  foreign = bool(lines) and not is_kronor_currency(side.currency)
  in_currency = (
    await _ledger_amounts_in_currency(session, list(dict.fromkeys(line["journal_entry_id"] for line in lines)), side.ledger_account, side.currency)
    if foreign
    else {}
  )
  # What slices leave open is known in kronor only: it stays in kronor, never the full amount in the currency.
  for line in lines:
    if line.get("remaining_amount") is not None:
      in_currency.pop(line["journal_entry_id"], None)
  year_starts = set(read["fiscal_year_starts"])
  out: dict[str, Row] = {}
  for line in lines:
    entry_id = line["journal_entry_id"]
    if entry_id in out:
      continue
    stated = in_currency.get(entry_id)
    amount = stated if stated is not None else open_by_entry.get(entry_id)
    out[entry_id] = {
      **_ledger_item(line, Decimal(0) if amount is None else amount, "SEK" if foreign and stated is None else side.currency),
      # mark_entry_as_opening_balance accepts only this shape: a manual or imported verifikat dated on its fiscal
      # year's first day, with no bank link, on any account (a second leg's row sits on another one). Anything else is
      # a movement in the year (agent feedback seq 878478).
      "ib_eligible": line["entry_date"] in year_starts
      and line.get("source_type") in ("manual", "import")
      and line.get("remaining_amount") is None
      and not line.get("linked_elsewhere"),
      # A verifikat labelled opening_balance off a year start is listed so the bridge can name it, but no link may
      # name it.
      "actions": ["match", "review"] if is_bank_movement_entry(line) else ["review"],
    }
  return out


async def _apply_ledger_settlements(
  session: AsyncSession, company_id: Any, side: _LedgerSide, by_bucket: dict[str, list[Row]], ledger_items: dict[str, Row] | None, *, wants_matched: bool
) -> None:
  """applyLedgerSettlements: move the verifikat that are settled against each other (a wrong verifikat and the rättelse
  booked by hand, crm#1074) out of the ledger-only list and into `matched`, each naming the verifikat it is settled
  against. A verifikat whose settlement no longer holds stays where it is, flagged `broken`, with the undo among its
  actions. `ledger_items` is None when the ledger bucket was not read: the list is then read only when the account has
  a settlement to show."""

  async def fetch_open(from_: str | None, to: str | None) -> tuple[list[Row], dict[str, Decimal | None]]:
    lines = await bank.fetch_unlinked_gl_lines(session, company_id, side.ledger_account, from_, to)
    return lines, bank.open_amount_by_entry(lines, "SEK")

  async def fetch_span_open(from_: str, to: str) -> dict[str, Decimal | None]:
    return (await fetch_open(from_, to))[1]

  live: list[LedgerSettlementMember] | None = None
  items = ledger_items
  if items is None:
    # A failed read shows no settlement here: the listing itself must not fail over the pairs it decorates.
    try:
      live = await fetch_live_ledger_settlements(session, company_id, side.ledger_account)
      if not live:
        return
      lines, open_ = await fetch_open(side.window_from, side.window_to)
    except Exception:
      return
    items = {}
    for line in lines:
      entry_id = line["journal_entry_id"]
      if entry_id not in items:
        items[entry_id] = _ledger_item(line, open_.get(entry_id) or Decimal(0), side.currency)
  if not items:
    return

  resolved = await resolve_ledger_settlements(
    session, company_id, side.ledger_account, {entry_id: item["amount"] for entry_id, item in items.items()}, fetch_span_open, live
  )
  if not resolved.settled and not resolved.broken:
    return

  # A settled verifikat names the others of its settlement: label and date for those the window does not hold come from
  # one batched read.
  labels: dict[str, Row] = {
    entry_id: {"voucher_series": item.get("voucher_series"), "voucher_number": item.get("voucher_number"), "entry_date": item["date"]}
    for entry_id, item in items.items()
  }
  unlabelled = list(dict.fromkeys(m.journal_entry_id for members in resolved.groups.values() for m in members if m.journal_entry_id not in labels))
  if unlabelled:
    found = await db.guarded(
      session,
      lambda: db.rows(
        session,
        "SELECT id, entry_date, voucher_series, voucher_number FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
        {"c": str(company_id), "ids": unlabelled},
      ),
      [],
    )
    labels.update({r["id"]: {k: r[k] for k in ("voucher_series", "voucher_number", "entry_date")} for r in found})
  no_label: Row = {"voucher_series": None, "voucher_number": None, "entry_date": None}

  def settlement_of(member: LedgerSettlementMember, state: str) -> Row:
    return {
      "settlement_id": member.settlement_id,
      "state": state,
      "settled_at": member.settled_at,
      "settled_by": member.settled_by,
      "counterparts": [
        {"journal_entry_id": m.journal_entry_id, **labels.get(m.journal_entry_id, no_label), "amount": m.amount}
        for m in resolved.groups.get(member.settlement_id, [])
        if m.journal_entry_id != member.journal_entry_id
      ],
    }

  if "unmatched_ledger" in by_bucket:
    by_bucket["unmatched_ledger"] = [item for item in by_bucket["unmatched_ledger"] if item["item_id"] not in resolved.settled]
    for item in by_bucket["unmatched_ledger"]:
      broken = resolved.broken.get(item["item_id"])
      if broken:
        item["settlement"] = settlement_of(broken, "broken")
        item["actions"] = [*item["actions"], "unmatch"]
  if wants_matched:
    by_bucket.setdefault("matched", []).extend(
      {
        **{k: v for k, v in items[entry_id].items() if k != "ib_eligible"},
        "bucket": "matched",
        "settlement": settlement_of(entry.member, "settled"),
        "actions": ["unmatch"],
      }
      for entry_id, entry in resolved.settled.items()
      if entry_id in items
    )


def _bank_split_at(history_start: str | None, window_from: str | None, window_to: str | None) -> str | None:
  """The bank's history (crm#1221): verifikat dated before the first day the bank side covers have no bank row to match.
  They are split off only when that day falls inside the window, as get_reconciliation_status counts them."""
  if not history_start or (window_from and history_start <= window_from) or (window_to and history_start > window_to):
    return None
  return history_start


def _split_before_history(by_bucket: dict[str, list[Row]], split_at: str) -> Row | None:
  """Move the open verifikat dated before the bank's history to before_history, and answer how many there are. Nothing
  to match them with, so the verifikat itself is the action."""
  ledger = by_bucket.get("unmatched_ledger", [])
  before = [item for item in ledger if item["date"] < split_at]
  by_bucket["unmatched_ledger"] = [item for item in ledger if item["date"] >= split_at]
  by_bucket["before_history"] = [
    {**item, "bucket": "before_history", "before_history": True, "actions": [a for a in item["actions"] if a != "match"]} for item in before
  ]
  if not before:
    return None
  return {"count": len(before), "total": round_ore(sum((to_double(item["amount"]) for item in before), 0.0)), "history_start": split_at}


_EXTERNAL_ACTIONS: dict[str, list[str]] = {
  "ignored": ["unignore"],
  "proposed": ["match", "book", "ignore"],
  "unmatched_external": ["book", "match", "ignore"],
}


def _bank_row_item(tx: Row, bucket: str, proposal: Row | None) -> Row:
  # A row booked from itself is undone by storno of its verifikat, never unlinked, so it offers no unmatch (PH 194).
  actions = (["unmatch"] if bank.is_unlinkable_bank_link(tx) else []) if bucket == "matched" else list(_EXTERNAL_ACTIONS[bucket])
  return {
    "item_id": tx["id"],
    "item_type": "transaction",
    "side": "external",
    "bucket": bucket,
    "date": tx["date"],
    "description": tx.get("merchant_name") or tx.get("description") or "",
    "amount": round_ore(db.num(tx.get("amount"))),
    "currency": tx.get("currency"),
    "linked_journal_entry_id": tx.get("linked_journal_entry_id"),
    "proposal": proposal,
    "actions": actions,
  }


async def list_account_items(
  session: AsyncSession,
  company_id: Any,
  account_key: str,
  *,
  bucket: str | None = None,
  window_from: str | None = None,
  window_to: str | None = None,
  limit: float | None = None,
  offset: float | None = None,
  today: str | None = None,
) -> dict[str, Any] | None:
  """listAccountItems: `{items, count, total_count, has_more, next_offset?, older_unmatched_count, before_history?}`;
  None for an unknown key or an account the company does not have. `before_history` ({count, total, history_start}) says
  how many rows are dated before history_start, which no default listing shows (bucket before_history lists them):
  Skatteverket rows the 1630 IB carries (crm#1153), verifikat from before the bank's history (crm#1221)."""
  parsed = parse_account_key(account_key)
  if not parsed:
    return None
  lim = _clamp_limit(limit)
  off = max(0, int((offset or 0) // 1))

  if parsed.kind == "manual":
    return {"items": [], "count": 0, "total_count": 0, "has_more": False, "older_unmatched_count": 0}

  if parsed.kind == "skattekonto":
    status = await skattekonto.get_skattekonto_reconciliation_status(session, company_id, today=today, window_from=window_from, window_to=window_to)
    if not status:
      return None
    all_items = list(status.items[bucket]) if bucket else [i for b in BUCKET_ORDER for i in status.items[b]]
    await _attach_entries(session, company_id, all_items)
    block = status.status.get("skattekonto") or {}
    before_history_count = block.get("before_history_count") or 0
    return {
      **_page(all_items, lim, off),
      "older_unmatched_count": status.older_unmatched_count,
      **(
        {"before_history": {"count": before_history_count, "total": block.get("before_history_total") or 0, "history_start": block.get("history_start")}}
        if before_history_count > 0
        else {}
      ),
    }

  account = await _read_cash_account(session, company_id, parsed.cash_account_id or "")
  if not account:
    return None
  return await _list_bank_items(session, company_id, account, [bucket] if bucket else list(BUCKET_ORDER), window_from or None, window_to or None, lim, off)


async def _list_bank_items(
  session: AsyncSession, company_id: Any, account: Row, buckets: list[str], window_from: str | None, window_to: str | None, limit: int, offset: int
) -> Row:
  by_bucket: dict[str, list[Row]] = {}
  # The matcher's proposals on rows in `proposed`, by item: _attach_entries gives them their verifikat's label, date and
  # text once the page is cut. Live proposals only: a matched row can keep a stale pointer (a multi-row bulk_book links
  # through the junction and never clears it), and a real voucher label there would read as the row's link.
  persisted_proposals: dict[str, Row] = {}

  wants_external = any(b in ("proposed", "unmatched_external", "matched", "ignored") for b in buckets)
  wants_ledger = "unmatched_ledger" in buckets or "before_history" in buckets
  wants_matched = "matched" in buckets
  # Matched rows are the bulk of a busy account and come last in the listing, so only the page's slice of them is read.
  # With `matched` the only bucket nothing precedes them, and the slice is known up front. Otherwise every open row
  # comes before them, so the slice lies within the matched rows up to the page's end less the open rows: those are read
  # with it when they are few.
  matched_first = wants_matched and len(buckets) == 1
  matched_prefix = not matched_first and wants_matched and offset + limit <= MATCHED_PREFIX_MAX
  read = await _read_bank_item_rows(
    session,
    company_id,
    account,
    window_from=window_from,
    window_to=window_to,
    with_rows=wants_external,
    with_ledger=wants_ledger,
    matched_offset=offset if matched_first else 0,
    matched_limit=limit if matched_first else offset + limit if matched_prefix else 0,
    matched_after_open=matched_prefix,
  )

  if wants_external:
    covering = (
      await _bank_covering_sets(session, company_id, account, read["open_rows"]) if any(b in ("proposed", "unmatched_external") for b in buckets) else {}
    )
    for tx in read["open_rows"]:
      covering_set = covering.get(tx["id"])
      persisted = _persisted_bank_proposal(tx)
      item_bucket = "ignored" if tx["is_ignored"] else "proposed" if persisted or covering_set else "unmatched_external"
      if item_bucket not in buckets:
        continue
      if persisted and item_bucket == "proposed":
        persisted_proposals[tx["id"]] = persisted
      by_bucket.setdefault(item_bucket, []).append(_bank_row_item(tx, item_bucket, persisted or covering_set))

  side = _LedgerSide(account["ledger_account"], _currency_of(account), window_from, window_to)
  ledger_items: dict[str, Row] | None = None
  if wants_ledger:
    ledger_items = await _bank_ledger_items(session, side, read)
    if ledger_items:
      by_bucket["unmatched_ledger"] = list(ledger_items.values())
  if wants_ledger or wants_matched:
    await _apply_ledger_settlements(session, company_id, side, by_bucket, ledger_items, wants_matched=wants_matched)
  # After the settlements: a settled verifikat is explained wherever it is dated, so only the open ones move.
  split_at = _bank_split_at(read["history_start"], window_from, window_to) if wants_ledger else None
  before_history = _split_before_history(by_bucket, split_at) if split_at else None

  # The matched bucket is its bank rows, as counted by the read, then the verifikat a settlement explains. Only the
  # page's part of the bank rows is materialised.
  head = [item for b in buckets if b != "matched" for item in by_bucket.get(b, [])]
  settled_items = by_bucket.get("matched", []) if wants_matched else []
  matched_count = read["matched_count"] if wants_matched else 0
  settled_start = len(head) + matched_count
  total = settled_start + len(settled_items)
  end = min(total, offset + limit)
  matched_from = max(offset, len(head)) - len(head)
  matched_to = min(end, settled_start) - len(head)
  matched_rows: list[Row] = []
  if matched_to > matched_from:
    if matched_first and matched_from == offset:
      matched_rows = read["matched_rows"][: matched_to - matched_from]
    elif matched_prefix:
      matched_rows = read["matched_rows"][matched_from:matched_to]
    else:
      deep = await _read_bank_item_rows(
        session,
        company_id,
        account,
        window_from=window_from,
        window_to=window_to,
        matched_offset=matched_from,
        matched_limit=matched_to - matched_from,
      )
      matched_rows = deep["matched_rows"]
  items = [
    *head[offset:end],
    *(_bank_row_item(tx, "matched", _persisted_bank_proposal(tx)) for tx in matched_rows),
    *settled_items[max(offset, settled_start) - settled_start : max(0, end - settled_start)],
  ]
  await _attach_entries(session, company_id, items, [persisted_proposals[i["item_id"]] for i in items if i["item_id"] in persisted_proposals])
  await _offer_ignore_on_stale_anchors(session, company_id, items)
  has_more = offset + limit < total
  return {
    "items": items,
    "count": len(items),
    "total_count": total,
    "has_more": has_more,
    **({"next_offset": offset + limit} if has_more else {}),
    "older_unmatched_count": 0,
    **({"before_history": before_history} if before_history else {}),
  }
