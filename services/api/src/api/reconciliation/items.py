"""The rows behind one account's bridge, bucketed and paginated (port of src/lib/reconciliation/items.ts, ported early
by reconciliation.api.01)."""

from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.money import round_ore, to_double
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import db
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.covering_set_candidate import propose_covering_sets
from api.reconciliation.schemas import parse_account_key

DEFAULT_ITEMS_LIMIT = 50
MAX_ITEMS_LIMIT = 200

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


async def _read_bank_rows(
  session: AsyncSession, company_id: Any, account: dict[str, Any], window_from: str | None, window_to: str | None
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
  """The bank rows of one account's window, aligned to their verifikat, newest first, and the junction links of those
  linked through transaction_voucher_links. A failed read raises."""
  currency = account.get("currency") or "SEK"
  scope_sql, scope_params = bank.scope_transactions_to_account(account["id"], currency, bool(account.get("is_primary")))
  where = ["company_id = CAST(:c AS uuid)", scope_sql]
  params: dict[str, Any] = {"c": str(company_id), **scope_params}
  if window_from:
    where.append("date >= CAST(:df AS date)")
    params["df"] = date.fromisoformat(window_from)
  if window_to:
    where.append("date <= CAST(:dt AS date)")
    params["dt"] = date.fromisoformat(window_to)
  try:
    async with session.begin_nested():
      own_date_rows = await db.rows(session, f"SELECT {bank.ITEMS_COLUMNS} FROM transactions WHERE {' AND '.join(where)} ORDER BY date DESC, id ASC", params)
  except Exception as err:
    raise RuntimeError(f"Kunde inte hämta transaktioner: {err}") from err
  own_links = await bank.fetch_junction_link_map(
    session, company_id, [t["id"] for t in own_date_rows if not t.get("journal_entry_id") and not t.get("is_ignored")]
  )
  aligned, junction_links = await bank.align_linked_transactions_to_window(
    session,
    company_id=company_id,
    bank_account=account["ledger_account"],
    rows=own_date_rows,
    junction_links=own_links,
    from_=window_from or None,
    to=window_to or None,
    read_from=window_from or None,
    read_to=window_to or None,
    columns="items",
    cash_account_id=account["id"],
    currency=currency,
    include_unassigned=bool(account.get("is_primary")),
  )
  # Newest first, id as tiebreaker (a stable sort on the id, then on the date descending).
  return sorted(sorted(aligned, key=lambda r: r["id"]), key=lambda r: r["date"], reverse=True), junction_links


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


async def _bank_covering_sets(
  session: AsyncSession, company_id: Any, account: dict[str, Any], rows: list[dict[str, Any]], junction_linked: set[str]
) -> dict[str, dict[str, Any]]:
  """bankCoveringSets: rows nothing explains 1:1 are searched for a set of unlinked verifikat summing exactly to them
  (#2293) before they are offered as unmatched."""
  return await propose_covering_sets(
    session,
    company_id,
    account,
    [
      {"id": t["id"], "date": t["date"], "amount": db.num(t.get("amount")), "currency": t.get("currency")}
      for t in rows
      if not t.get("is_ignored") and not t.get("journal_entry_id") and t["id"] not in junction_linked and not t.get("potential_journal_entry_id")
    ],
  )


async def read_proposed_bank_rows(session: AsyncSession, company_id: Any, cash_account_id: str) -> list[dict[str, Any]] | None:
  """readProposedBankRows: every bank row of one account in bucket `proposed`, newest first, with its proposal: the
  matcher's persisted 1:1 match, else a covering set of verifikat summing exactly to the row. The rows and the rule are
  the listing's own, so use_proposals links what the list shows (crm#1668). `[{transaction_id, date, method, proposal}]`,
  method the matcher's or the covering set's kind; None when the account is not the company's."""
  account = await _read_cash_account(session, company_id, cash_account_id)
  if not account:
    return None
  rows, junction_links = await _read_bank_rows(session, company_id, account, None, None)
  linked = set(junction_links)
  covering = await _bank_covering_sets(session, company_id, account, rows, linked)
  proposed: list[dict[str, Any]] = []
  for tx in rows:
    if tx.get("is_ignored") or tx.get("journal_entry_id") or tx["id"] in linked:
      continue
    persisted = _persisted_bank_proposal(tx)
    proposal = persisted or covering.get(tx["id"])
    if not proposal:
      continue
    method = tx.get("potential_match_method") if persisted else next(iter(proposal["reasons"]), None)
    proposed.append({"transaction_id": tx["id"], "date": tx["date"], "method": method, "proposal": proposal})
  return proposed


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
  """listAccountItems: `{items, count, total_count, has_more, next_offset?, older_unmatched_count}`; None for an
  unknown key or an account the company does not have."""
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
    return {**_page(all_items, lim, off), "older_unmatched_count": status.older_unmatched_count}

  account = await _read_cash_account(session, company_id, parsed.cash_account_id)
  if not account:
    return None
  currency = account.get("currency") or "SEK"
  buckets = [bucket] if bucket else list(BUCKET_ORDER)
  by_bucket: dict[str, list[dict[str, Any]]] = {}
  persisted_proposals: list[dict[str, Any]] = []

  def push(item: dict[str, Any]) -> None:
    by_bucket.setdefault(item["bucket"], []).append(item)

  if any(b in ("proposed", "unmatched_external", "matched", "ignored") for b in buckets):
    rows, junction_links = await _read_bank_rows(session, company_id, account, window_from, window_to)
    junction_linked = set(junction_links)
    covering = (
      await _bank_covering_sets(session, company_id, account, rows, junction_linked) if any(b in ("proposed", "unmatched_external") for b in buckets) else {}
    )
    for tx in rows:
      covering_set = covering.get(tx["id"])
      if tx.get("is_ignored"):
        item_bucket = "ignored"
      elif tx.get("journal_entry_id") or tx["id"] in junction_linked:
        item_bucket = "matched"
      elif tx.get("potential_journal_entry_id") or covering_set:
        item_bucket = "proposed"
      else:
        item_bucket = "unmatched_external"
      if item_bucket not in buckets:
        continue
      persisted = _persisted_bank_proposal(tx)
      if persisted and item_bucket == "proposed":
        persisted_proposals.append(persisted)
      actions = (
        ["unmatch"]
        if item_bucket == "matched"
        else ["unignore"]
        if item_bucket == "ignored"
        else ["match", "book", "ignore"]
        if item_bucket == "proposed"
        else ["book", "match", "ignore"]
      )
      push(
        {
          "item_id": tx["id"],
          "item_type": "transaction",
          "side": "external",
          "bucket": item_bucket,
          "date": tx["date"],
          "description": tx.get("merchant_name") or tx.get("description") or "",
          "amount": round_ore(db.num(tx.get("amount"))),
          "currency": tx.get("currency"),
          "linked_journal_entry_id": tx.get("journal_entry_id") or (junction_links.get(tx["id"]) or [None])[0],
          "proposal": persisted or covering_set,
          "actions": actions,
        }
      )

  if "unmatched_ledger" in buckets:
    lines = await bank.fetch_unlinked_gl_lines(session, company_id, account["ledger_account"], window_from or None, window_to or None)
    by_entry: dict[str, dict[str, Any]] = {}
    for line in lines:
      # Number(debit) - Number(credit) in doubles, as the TS subtracts, then roundOre: with sub-öre line amounts the
      # exact Decimal difference can round to another öre.
      amount = round_ore(to_double(db.num(line.get("debit_amount"))) - to_double(db.num(line.get("credit_amount"))))
      existing = by_entry.get(line["journal_entry_id"])
      if existing:
        existing["amount"] = round_ore(existing["amount"] + amount)
        continue
      by_entry[line["journal_entry_id"]] = {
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
    for it in by_entry.values():
      push(it)

  all_items = [i for b in buckets for i in by_bucket.get(b, [])]
  await _attach_entries(session, company_id, all_items, persisted_proposals)
  return _page(all_items, lim, off)
