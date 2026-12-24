"""Match on arrival, bound to the rules it reuses (port of src/lib/operations/inbox-bank-match.ts, ported early by
purchasing.delta.06): the inbox block (api.documents.bank_match) decides with the bank feed's supplier-invoice matcher
and the giro reader, which the invoicing and transactions blocks own, so they are bound here, once, for every door: the
inbox's own (upload, extraction, corrections), Peppol, the v1 and MCP corrections and the bank-arrival handler.

Best effort by design: a proposal is a hint, so a failure is logged and never fails the door that filed or corrected the
item.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from functools import cmp_to_key
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message
from api.common.logger import create_logger
from api.common.pdf.number_text import js_date_parse_ms
from api.documents import repository
from api.documents.bank_match.refresh import BankMatchRefreshRules, refresh_inbox_bank_matches_for_transactions, refresh_inbox_item_bank_match
from api.documents.inbox_bank_match import BANK_MATCH_RULES_VERSION, bank_match_rules_of
from api.documents.inbox_item_state import WHERE_INBOX_ITEM_OPEN, is_open_inbox_item
from api.invoices.peppol_reading import peppol_reader
from api.invoices.supplier_invoice_matching import find_supplier_invoice_match
from api.transactions.giro_counterparty import counterparty_giro_digits, giro_key

INBOX_BANK_MATCH_RULES = BankMatchRefreshRules(
  match_supplier_invoice=find_supplier_invoice_match,
  counterparty_giro_digits=counterparty_giro_digits,
  giro_key=giro_key,
  peppol_reader=peppol_reader,
)

_default_log = create_logger("inbox.bank-match")


async def propose_bank_match_for_inbox_item(session: AsyncSession, company_id: UUID | str, inbox_item_id: UUID | str, log: Any = None) -> None:
  """Look in the bank for an inbox item's payment and record the proposal. Never raises."""
  log = log or _default_log
  try:
    async with session.begin_nested():
      outcome = await refresh_inbox_item_bank_match(session, company_id, str(inbox_item_id), INBOX_BANK_MATCH_RULES)
    others = outcome.get("others")
    failed = others["failed"] if others else 0
    if failed > 0:
      log.warn("inbox bank match: other items not looked at again", {"inboxItemId": str(inbox_item_id), "failed": failed})
  except Exception as err:
    log.warn("inbox bank match failed", {"inboxItemId": str(inbox_item_id), "reason": error_message(err)})


async def propose_bank_matches_for_arrived_rows(
  session: AsyncSession, company_id: UUID | str, transactions: Sequence[Mapping[str, Any]], log: Any = None
) -> None:
  """Bank rows arrived: look again at the open items they could pay. Items it could not look at are logged; a failure of
  the whole pass raises to the event bus (the only caller is the transaction.synced consumer)."""
  outcome = await refresh_inbox_bank_matches_for_transactions(session, company_id, transactions, INBOX_BANK_MATCH_RULES)
  if outcome["failed"] > 0:
    (log or _default_log).warn("inbox bank match: items not refreshed", {"companyId": str(company_id), "failed": outcome["failed"]})


# ── Never checked: the items and bank rows from before match on arrival, and the items checked only under older rules ──

NEVER_CHECKED_PER_LIST_READ = 5
"""Items one list read checks. Each check is a handful of reads; a list read never waits for them (they run after the
answer)."""

NEVER_CHECKED_COOLDOWN_MS = 30_000
"""One list batch per company per this span: a batch's writes reach the page as realtime changes, and the read each
change starts must not start the next batch at once."""

type NeverCheckedRow = Mapping[str, Any]


def _checked_under_older_rules(row: NeverCheckedRow) -> bool:
  rules = bank_match_rules_of(row.get("bank_match_source_key"))
  return row.get("bank_match_checked_at") is not None and rules is not None and rules < BANK_MATCH_RULES_VERSION


def never_checked(row: NeverCheckedRow) -> bool:
  """Open, read, with a document, and never looked at under the rules in force: bank_match_checked_at is null, or the
  stored key says older rules wrote the answer. Only an explicit null counts, and only a key that was read; a row read
  without the columns says nothing about them, and a claimed item (checked_at set, no key yet) is not picked again."""
  unlooked = ("bank_match_checked_at" in row and row["bank_match_checked_at"] is None) or _checked_under_older_rules(row)
  return unlooked and row.get("status") == "received" and bool(row.get("document_id")) and is_open_inbox_item(row)


def never_checked_to_check(rows: Sequence[NeverCheckedRow], now: datetime, limit: int = NEVER_CHECKED_PER_LIST_READ) -> list[str]:
  """The never-checked items a list read checks: at most `limit`, newest first; none while a batch landed within
  NEVER_CHECKED_COOLDOWN_MS."""
  since = now.timestamp() * 1000 - NEVER_CHECKED_COOLDOWN_MS
  for row in rows:
    at = js_date_parse_ms(str(row["bank_match_checked_at"])) if row.get("bank_match_checked_at") else None
    if at is not None and at > since:
      return []

  def newest_first(a: NeverCheckedRow, b: NeverCheckedRow) -> int:
    x, y = str(a.get("created_at") or ""), str(b.get("created_at") or "")
    if x != y:
      return -1 if x > y else 1
    i, j = str(a["id"]), str(b["id"])
    return (i > j) - (i < j)

  return [str(row["id"]) for row in sorted(filter(never_checked, rows), key=cmp_to_key(newest_first))[:limit]]


async def check_never_checked_inbox_items(session: AsyncSession, company_id: UUID | str, item_ids: Sequence[str], log: Any = None) -> list[str]:
  """Look in the bank for items it was never checked for under the rules in force (bounded by the caller). Each item is
  claimed first, in one write: bank_match_checked_at is set and the key cleared where it is still null or the key is
  older rules', so a read running at the same time never checks it too, and an item whose check fails is not picked again
  by the next read. An older answer is not shown from the claim until the check writes the new one. Never raises; answers
  the ids this call checked."""
  log = log or _default_log
  ids = list(dict.fromkeys(str(i) for i in item_ids))
  if not ids:
    return []
  # A claimed item's null key is neither never checked nor older rules': NULL NOT LIKE is not true.
  claim = await repository.fetch(
    session,
    f"""
      UPDATE invoice_inbox_items SET bank_match_checked_at = :now, bank_match_source_key = NULL
       WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
         AND (bank_match_checked_at IS NULL OR bank_match_source_key NOT LIKE :current){WHERE_INBOX_ITEM_OPEN}
      RETURNING id
    """,
    {"now": datetime.now(UTC), "c": str(company_id), "ids": ids, "current": f"%-r{BANK_MATCH_RULES_VERSION}"},
  )
  if claim.error is not None:
    log.warn("inbox bank match: never-checked claim failed", {"companyId": str(company_id), "reason": claim.error.get("message")})
    return []
  claimed = [str(row["id"]) for row in claim.rows]
  for item_id in claimed:
    await propose_bank_match_for_inbox_item(session, company_id, item_id, log)
  return claimed
