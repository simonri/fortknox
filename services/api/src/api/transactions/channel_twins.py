"""One bank account's movements stored twice, because two sets of its rows that no import ever compared came together on one
account (port of src/lib/transactions/channel-twins.ts, crm#1701).

The import never stores a movement twice on one account: rows arriving through a second channel (a statement file after the
bank feed, or the feed after the file) are compared with the account's stored rows, and in a (date, öre) bucket where both
channels hold the same number of rows the second channel's copies are skipped (api.transactions.ingest). That comparison is
per account. A company that imported its statements onto a manual account and connected the bank onto another kept both
channels in full, and the ledger move that merged them (api.cash_accounts.ledger_change) left every movement twice.

The rule here is the import's, applied to two sides that were never compared, and to nothing else:
  - Per (date, öre, currency) bucket, as many rows on each side, ignored rows included: the same movements, once per side. A
    bucket with rows on one side only, unequal counts or a hand-entered row stays for a person.
  - A whole side goes, as the import skips a whole channel's bucket: the side set aside must hold only plain open work, and
    the side kept must still hold every movement (none of its rows ignored). The later side goes when it qualifies (the
    copies the import would have skipped), else the earlier side. Rows already ignored are no longer live, so a second run
    finds nothing to do. A bucket where both sides hold booked or linked rows is left for a person: same-day rows of one
    amount cannot be told apart, so which booking covers which movement is a person's call; so is a bucket with more such
    rows than movements.
  - Set aside means ignored, the flag the ignore doors set (api.transactions.ignore): nothing is deleted, no verifikat is
    touched, restore undoes it. Only the bulk ignore's plain open set qualifies (api.transactions.bulk_ignore), read again
    at the write.
One processing_history row (BankTransactionTwinsIgnored) names every row set aside and the row it duplicates, also when a
later chunk fails.
"""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.audit import processing_history
from api.common.db_error import db_error
from api.common.logger import create_logger
from api.reconciliation import db
from api.transactions.external_id import content_bucket_key
from api.transactions.origin import is_imported_transaction

log = create_logger("channel-twins")

type StoredBankRow = Mapping[str, Any]
"""A stored bank row as the rule reads it: id, date, amount, currency, import_source, bank_connection_id, created_at,
cash_account_id, is_ignored, and open (plain open work: in open_bank_rows, no pointer, no invoice link)."""


class TwinSetAside(TypedDict):
  transaction_id: str
  twin_transaction_id: str
  """The row of the other side this one duplicates."""


class TwinsPlan(TypedDict):
  set_aside: list[TwinSetAside]
  over_booked_buckets: int
  """Buckets left for a person: booked or linked rows on both sides, or more of them than movements."""


class ApplyTwinsOptions(TypedDict):
  actor: Mapping[str, Any]
  correlation_id: str
  reason: Literal["ledger_move", "repair"]
  history_session: NotRequired[AsyncSession]
  """Where the record is appended; the caller's session unless a script passes its own."""


_ID_CHUNK = 100

# The bulk ignore's set: open work with no pointer and no invoice link.
_PLAIN_OPEN = "FROM open_bank_rows WHERE company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL AND invoice_id IS NULL AND supplier_invoice_id IS NULL"


async def _rows(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  found, error = await db.attempt(session, lambda: db.rows(session, sql, params))
  if error is not None:
    raise db_error(error, None) from error
  return found or []


def _buckets_of(rows: Sequence[StoredBankRow]) -> dict[str, list[StoredBankRow]]:
  buckets: dict[str, list[StoredBankRow]] = {}
  for row in rows:
    key = f"{content_bucket_key(row['date'], row['amount'])}|{(row['currency'] or 'SEK').upper()}"
    buckets.setdefault(key, []).append(row)
  return buckets


def _first_seen(rows: Sequence[StoredBankRow]) -> str:
  return min(row["created_at"] for row in rows)


def _by_date_id(row: StoredBankRow) -> tuple[str, str]:
  return row["date"], row["id"]


def _can_go(gone: Sequence[StoredBankRow], kept: Sequence[StoredBankRow], movements: int) -> bool:
  return len(gone) > 0 and len(kept) == movements and all(row["open"] for row in gone)


def plan_twins(side_a: Sequence[StoredBankRow], side_b: Sequence[StoredBankRow]) -> TwinsPlan:
  """planTwins, pure: which open rows of two never-compared sides are copies of the other side's rows of the same movements,
  and a row of the other side each one duplicates (same day and amount; rows of one bucket are interchangeable)."""
  buckets_b = _buckets_of(side_b)
  set_aside: list[TwinSetAside] = []
  over_booked_buckets = 0

  for key, a in _buckets_of(side_a).items():
    b = buckets_b.get(key)
    if not b or len(a) != len(b):
      continue
    # A hand-entered row is a person's own record, never a channel copy.
    if not all(is_imported_transaction(row) for row in [*a, *b]):
      continue
    movements = len(a)
    live_a = [row for row in a if not row["is_ignored"]]
    live_b = [row for row in b if not row["is_ignored"]]
    if sum(not row["open"] for row in [*live_a, *live_b]) > movements:
      over_booked_buckets += 1
      continue
    # The side that can go whole: only plain open work, while the other side still holds every movement. Later side first.
    later, earlier = (live_b, live_a) if _first_seen(b) > _first_seen(a) else (live_a, live_b)
    if _can_go(later, earlier, movements):
      gone, kept = later, earlier
    elif _can_go(earlier, later, movements):
      gone, kept = earlier, later
    else:
      # Nothing live to set aside (a second run), or booked rows on both sides.
      if len(live_a) + len(live_b) > movements:
        over_booked_buckets += 1
      continue
    # A side that goes may already have lost rows, so it can be the shorter one.
    for row, twin in zip(sorted(gone, key=_by_date_id), sorted(kept, key=_by_date_id), strict=False):
      set_aside.append({"transaction_id": row["id"], "twin_transaction_id": twin["id"]})
  return {"set_aside": set_aside, "over_booked_buckets": over_booked_buckets}


async def read_account_rows(session: AsyncSession, company_id: Any, cash_account_ids: Sequence[str]) -> list[StoredBankRow]:
  """readAccountRows: every stored row of these accounts, ignored ones included, with its plain-open flag."""
  if not cash_account_ids:
    return []
  params = {"c": str(company_id), "accounts": [str(account) for account in cash_account_ids]}
  stored = await _rows(
    session,
    """
    SELECT id, date, amount, currency, import_source, bank_connection_id, created_at, cash_account_id, is_ignored FROM transactions
     WHERE company_id = CAST(:c AS uuid) AND cash_account_id = ANY(CAST(:accounts AS uuid[])) ORDER BY id
    """,
    params,
  )
  plain_open = await _rows(session, f"SELECT id {_PLAIN_OPEN} AND cash_account_id = ANY(CAST(:accounts AS uuid[]))", params)
  open_ids = {row["id"] for row in plain_open}
  return [{**row, "is_ignored": bool(row["is_ignored"]), "open": row["id"] in open_ids} for row in stored]


async def prepare_move_twins(session: AsyncSession, company_id: Any, moving_cash_account_id: str, target_cash_account_ids: Sequence[str]) -> TwinsPlan:
  """prepareMoveTwins, before a ledger move saves: the copies between the moving account's rows and the rows of the account
  already on the ledger account it moves to, which no import compared. One account on each side: two target accounts could
  be two bank accounts, whose rows would read as one side's movements, so then nothing is planned and the rows stay for a
  person. Read only."""
  moving = str(moving_cash_account_id)
  targets = [target for target in dict.fromkeys(str(t) for t in target_cash_account_ids) if target != moving]
  if len(targets) != 1:
    return {"set_aside": [], "over_booked_buckets": 0}
  rows = await read_account_rows(session, company_id, [moving, *targets])
  return plan_twins([row for row in rows if row["cash_account_id"] == moving], [row for row in rows if row["cash_account_id"] != moving])


async def apply_twins(session: AsyncSession, company_id: Any, plan: TwinsPlan, options: ApplyTwinsOptions) -> list[TwinSetAside]:
  """applyTwins: set aside a plan's rows that are copies on one account now: a row and its twin must sit on the same account
  (after a move, the save merged them), and the row must still be plain open work. Records what it set aside, also when a
  later chunk raises; then re-raises."""
  if not plan["set_aside"]:
    return []
  company = str(company_id)
  done: list[TwinSetAside] = []
  account_of: dict[str, str | None] = {}
  try:
    # Where the rows and their twins are now: only pairs on one account are copies there.
    ids = list(dict.fromkeys(i for pair in plan["set_aside"] for i in (pair["transaction_id"], pair["twin_transaction_id"])))
    for start in range(0, len(ids), _ID_CHUNK):
      for row in await _rows(
        session,
        "SELECT id, cash_account_id FROM transactions WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
        {"c": company, "ids": ids[start : start + _ID_CHUNK]},
      ):
        account_of[row["id"]] = row["cash_account_id"]
    twin_of = {
      pair["transaction_id"]: pair["twin_transaction_id"]
      for pair in plan["set_aside"]
      if account_of.get(pair["transaction_id"]) and account_of.get(pair["transaction_id"]) == account_of.get(pair["twin_transaction_id"])
    }
    aside_ids = list(twin_of)

    for start in range(0, len(aside_ids), _ID_CHUNK):
      live = await _rows(session, f"SELECT id {_PLAIN_OPEN} AND id = ANY(CAST(:ids AS uuid[]))", {"c": company, "ids": aside_ids[start : start + _ID_CHUNK]})
      if not live:
        continue
      written = await _rows(
        session,
        """
        UPDATE transactions SET is_ignored = true
         WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND is_ignored = false AND journal_entry_id IS NULL
        RETURNING id
        """,
        {"c": company, "ids": [row["id"] for row in live]},
      )
      done.extend({"transaction_id": row["id"], "twin_transaction_id": twin_of[row["id"]]} for row in written)
    return done
  finally:
    if done:
      first = done[0]["transaction_id"]
      await _record_set_aside(session, company, account_of.get(first) or first, done, options)


async def _record_set_aside(session: AsyncSession, company_id: str, cash_account_id: str, done: list[TwinSetAside], options: ApplyTwinsOptions) -> None:
  """The record follows the act, best effort like every append: a failure is logged with the ids."""
  try:
    await processing_history.append_processing_history_with_session(
      options.get("history_session") or session,
      processing_history.AppendEventInput(
        company_id=company_id,
        correlation_id=options["correlation_id"],
        aggregate_type="BankTransaction",
        aggregate_id=cash_account_id,
        event_type="BankTransactionTwinsIgnored",
        payload={"cash_account_id": cash_account_id, "reason": options["reason"], "count": len(done), "set_aside": done},
        actor=options["actor"],
        occurred_at=datetime.now(UTC),
      ),
    )
  except Exception as err:
    log.error("bank rows set aside as channel twins without their processing record", {"companyId": company_id, "setAside": done, "error": str(err)})  # noqa: TRY400 - logged as the TS log.error did
