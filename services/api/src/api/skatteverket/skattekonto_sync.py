# ruff: noqa: E501 (the Swedish messages stay on one line, verbatim from the TS)
"""Mirror a company's skattekonto from Skatteverket (extensions/general/skatteverket/lib/skattekonto-sync.ts): saldo and transactions
into skattekonto_transactions and extension_data, then everything that follows from them."""

import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.period_service import get_earliest_fiscal_period_start
from api.bookkeeping.rows import pg_error_message
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.js_json import js_stringify
from api.common.logger import create_logger
from api.companies.org_number import company_redovisare
from api.events.bus import event_bus
from api.events.types import SkattekontoBalanceChanged, SkattekontoConnectionExpired, SkattekontoSynced, SkattekontoTransactionUpcoming, event
from api.integrations.types import ExtensionContext
from api.reconciliation import db
from api.reconciliation.skattekonto_latest import SKATTEKONTO_RECONCILIATION_LATEST_KEY, as_amount
from api.reconciliation.skattekonto_reconciliation import get_skattekonto_reconciliation_status
from api.skatteverket.agi_tax_settlement import settle_agi_tax_payments
from api.skatteverket.api_client import SkvAuth, audit_user_id_for
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.auth_error import SkatteverketAuthError
from api.skatteverket.skattekonto_account import ensure_skattekonto_account_derived
from api.skatteverket.skattekonto_client import Transaktioner, get_saldo, get_transaktioner, is_skattekonto_missing
from api.skatteverket.skattekonto_dedup import compute_dedup_key, content_signature
from api.skatteverket.skattekonto_proposals import refresh_skattekonto_proposals
from api.skatteverket.token_store import keep_written, written

log = create_logger("skattekonto-sync")

SKATTEKONTO_BALANCE_SNAPSHOT_KEY = "skattekonto_balance_snapshot"
SKATTEKONTO_LAST_SYNCED_AT_KEY = "skattekonto_last_synced_at"
SKATTEKONTO_SKIPPED_ROWS_KEY = "skattekonto_skipped_rows"
SKATTEKONTO_UNAVAILABLE_KEY = "skattekonto_unavailable"
"""{reason, since, checkedAt}: Skatteverket would not hand the skattekonto over on the last attempt. Removed by the next sync that works."""

MAX_SKIPPED_ROWS_RETAINED = 50
"""The skipped-row trace mirrors the current response, so this only guards against a pathological payload."""

SKV_DEFAULT_WINDOW_DAYS = 555
"""How far back Skatteverket answers when no datumFrom is sent."""

type RowStatus = Literal["booked", "upcoming"]
type UnavailableReason = Literal["no_account", "not_authorized"]


@dataclass(frozen=True, slots=True)
class SkattekontoSyncResult:
  booked: int
  upcoming: int
  # Rows dropped because Skatteverket omitted a field the table requires.
  skipped: int
  saldo_skatteverket: Decimal
  saldo_kronofogden: Decimal
  synced_at: str


def _now_iso() -> str:
  return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _saldo(value: Any) -> Decimal:
  return as_amount(value) if _is_number(value) else Decimal(0)


def skattekonto_unavailable_reason(err: object) -> UnavailableReason | None:
  """The state an error from a skattekonto read stands for, None for a real failure. no_account: Skatteverket keeps no skattekonto for the
  number yet (newly formed companies). not_authorized: the consenting person lacks Skatteverket's authorization for the company."""
  if is_skattekonto_missing(err):
    return "no_account"
  if isinstance(err, SkatteverketAuthError) and err.code == "BEHORIGHET_SAKNAS":
    return "not_authorized"
  return None


async def _record_unavailable(ctx: ExtensionContext, reason: UnavailableReason) -> None:
  """Best effort: it must never mask the answer the caller is about to raise. `since` stays while the reason does."""
  try:
    previous = await ctx.settings.get(SKATTEKONTO_UNAVAILABLE_KEY)
    now = _now_iso()
    since = previous.get("since") if isinstance(previous, dict) and previous.get("reason") == reason else None
    await ctx.settings.set(SKATTEKONTO_UNAVAILABLE_KEY, {"reason": reason, "since": since or now, "checkedAt": now})
    await keep_written(ctx.session)
  except Exception as err:
    log.warn("skattekonto unavailable state not recorded", {"companyId": ctx.company_id, "reason": reason, "message": str(err)})


def _clamp_datum_from(earliest_period_start: str | None) -> str | None:
  """The bookkeeping start as datumFrom, only when it lies inside Skatteverket's default window: an older one would widen the fetch, and
  past some 915 days be refused (felkod 2)."""
  if not earliest_period_start:
    return None
  return earliest_period_start if earliest_period_start > add_days_iso(today_iso_stockholm(), -SKV_DEFAULT_WINDOW_DAYS) else None


def _missing_required_fields(tx: Mapping[str, Any]) -> list[str]:
  """What the row lacks of the table's NOT NULL columns. Skatteverket has returned rows without beloppSkatteverket, and one such row failed
  the whole upsert, every hour. Skipped, not stored as 0 kr: that would be bookable with an invented amount."""
  missing = [name for name in ("transaktionsdatum", "transaktionstext") if not (isinstance(tx.get(name), str) and tx[name])]
  return missing if _is_number(tx.get("beloppSkatteverket")) else [*missing, "beloppSkatteverket"]


def _skipped_row_key(status: str, row: Mapping[str, Any]) -> str:
  """A skipped row's identity inside the trace; never a dedup key."""
  if row.get("transaktionsidentitet") is not None:
    return f"id:{row['transaktionsidentitet']}"
  return f"raw:{status}:{js_stringify([row.get('transaktionsdatum'), row.get('transaktionstext'), row.get('forfallodatum')])}"


@dataclass(slots=True)
class _SkippedTrace:
  """The rows a sync could not store, kept raw in the company's own extension_data so the omission stays reconcilable (BFL 5 kap, BFNAR
  2013:2 kap 8). Merged across syncs: an entry leaves only when its transaktionsidentitet shows up among the stored rows, or a row that
  ages out of Skatteverket's window would take its only record with it. The log carries no text or amounts."""

  now: str
  entries: list[dict[str, Any]]
  open_entries: list[dict[str, Any]]

  @classmethod
  def merge(cls, previous: Any, skipped: Sequence[tuple[RowStatus, dict[str, Any]]], stored_ids: set[Any]) -> "_SkippedTrace":
    now = _now_iso()
    stored = previous.get("rows") if isinstance(previous, dict) else None
    by_key = {_skipped_row_key(entry["status"], entry["row"]): entry for entry in stored or []}
    for status, row in skipped:
      key = _skipped_row_key(status, row)
      first_seen = (by_key.get(key) or {}).get("firstSeenAt") or now
      by_key[key] = {"status": status, "missing": _missing_required_fields(row), "row": row, "firstSeenAt": first_seen, "lastSeenAt": now}
    entries = list(by_key.values())
    return cls(now, entries, [entry for entry in entries if entry["row"].get("transaktionsidentitet") not in stored_ids])

  @property
  def resolves(self) -> bool:
    return len(self.open_entries) != len(self.entries)

  def record(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
    truncated = {"truncated": True} if len(entries) > MAX_SKIPPED_ROWS_RETAINED else {}
    return {"updatedAt": self.now, **truncated, "rows": entries[:MAX_SKIPPED_ROWS_RETAINED]}


def _to_row(company_id: str, status: RowStatus, tx: Mapping[str, Any]) -> dict[str, Any]:
  """The upsert's row. Without file_import_id and is_ignored: the provenance of a taken-over file row and the user's decision survive."""
  return {
    "company_id": company_id,
    "transaktionsidentitet": tx.get("transaktionsidentitet"),
    "dedup_key": compute_dedup_key(tx),
    "transaktionsdatum": tx["transaktionsdatum"],
    "forfallodatum": tx.get("forfallodatum") if status == "upcoming" else None,
    "ranteberakningsdatum": tx.get("ranteberakningsdatum"),
    "transaktionstext": tx["transaktionstext"],
    "belopp_skatteverket": tx["beloppSkatteverket"],
    "belopp_kronofogden": tx.get("beloppKronofogden"),
    "status": status,
    "source": "api",
  }


def _one_row_per_dedup_key(rows: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], dict[str, Any]]]]:
  """One row per key, and each row left out with the one kept: Postgres refuses an upsert that proposes a key twice. A booked row wins over
  an upcoming one, which only predicts it; of two alike the first stays."""
  kept: dict[str, dict[str, Any]] = {}
  for row in rows:
    held = kept.get(row["dedup_key"])
    if held is None or (held["status"] == "upcoming" and row["status"] == "booked"):
      kept[row["dedup_key"]] = row
  return list(kept.values()), [(row, kept[row["dedup_key"]]) for row in rows if kept[row["dedup_key"]] is not row]


async def _read_stored_statuses(session: AsyncSession, company_id: str, dedup_keys: list[str]) -> dict[str, str]:
  """The stored rows among the response's. A failed read fails the sync: read as "nothing stored", every upcoming row would be announced
  again and could overwrite a booked one."""
  if not dedup_keys:
    return {}
  try:
    async with session.begin_nested():
      found = await db.rows(
        session,
        "SELECT dedup_key, status FROM skattekonto_transactions WHERE company_id = CAST(:c AS uuid) AND dedup_key = ANY(CAST(:keys AS text[]))",
        {"c": company_id, "keys": dedup_keys},
      )
  except DBAPIError as e:
    message = pg_error_message(e)
    log.error("stored rows read failed", {"companyId": company_id, "message": message})  # noqa: TRY400 - the TS log.error
    raise RuntimeError(f"Kunde inte läsa sparade skattekonto-transaktioner: {message}") from e
  return {row["dedup_key"]: row["status"] for row in found}


async def _take_over_hash_rows(session: AsyncSession, company_id: str, incoming: Sequence[dict[str, Any]]) -> set[str]:
  """Give rows keyed by content the id Skatteverket now answers with. A file import writes `h:` keys, so connecting the API after one would
  double every imported row; rewriting the key keeps the row and its verifikat link. Pairs one to one on equal content, booked rows before
  stale upcoming ones. Answers the keys taken over."""
  dates = [row["transaktionsdatum"] for row in incoming]
  async with session.begin_nested():
    hash_rows = await db.rows(
      session,
      """
      SELECT id, transaktionsdatum, transaktionstext, belopp_skatteverket FROM skattekonto_transactions
       WHERE company_id = CAST(:c AS uuid) AND dedup_key LIKE 'h:%'
         AND transaktionsdatum BETWEEN CAST(CAST(:from AS text) AS date) AND CAST(CAST(:to AS text) AS date)
       ORDER BY (status <> 'booked'), id
      """,
      {"c": company_id, "from": min(dates), "to": max(dates)},
    )
  by_signature: dict[str, list[str]] = {}
  for row in hash_rows:
    by_signature.setdefault(content_signature(row["transaktionsdatum"], row["belopp_skatteverket"], row["transaktionstext"]), []).append(row["id"])

  taken_over: set[str] = set()
  for row in incoming:
    queue = by_signature.get(content_signature(row["transaktionsdatum"], row["belopp_skatteverket"], row["transaktionstext"]))
    if not queue:
      continue
    row_id = queue.pop(0)
    params = {"key": row["dedup_key"], "skv_id": row["transaktionsidentitet"], "id": row_id, "c": company_id}
    try:
      await written(session, lambda params=params: _rewrite_identity(session, params))  # type: ignore[misc]
    except DBAPIError as e:
      # The upsert then inserts a fresh row: a duplicate, but never data loss.
      log.warn("hash-row takeover failed", {"companyId": company_id, "rowId": row_id, "message": pg_error_message(e)})
      continue
    taken_over.add(row["dedup_key"])
  if taken_over:
    log.info("took over file-imported rows", {"companyId": company_id, "takenOver": len(taken_over)})
  return taken_over


async def _rewrite_identity(session: AsyncSession, params: dict[str, Any]) -> None:
  await session.execute(
    text("UPDATE skattekonto_transactions SET dedup_key = :key, transaktionsidentitet = :skv_id, source = 'api' WHERE id = :id AND company_id = :c"), params
  )


async def _upsert_rows(session: AsyncSession, company_id: str, rows: Sequence[dict[str, Any]]) -> None:
  async def upsert() -> None:
    await session.execute(
      text("""
        INSERT INTO skattekonto_transactions
          (company_id, transaktionsidentitet, dedup_key, transaktionsdatum, forfallodatum, ranteberakningsdatum, transaktionstext,
           belopp_skatteverket, belopp_kronofogden, status, source)
        SELECT company_id, transaktionsidentitet, dedup_key, transaktionsdatum, forfallodatum, ranteberakningsdatum, transaktionstext,
               belopp_skatteverket, belopp_kronofogden, status, source
          FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(
            company_id uuid, transaktionsidentitet bigint, dedup_key text, transaktionsdatum date, forfallodatum date, ranteberakningsdatum date,
            transaktionstext text, belopp_skatteverket numeric, belopp_kronofogden numeric, status text, source text)
        ON CONFLICT (company_id, dedup_key) DO UPDATE SET
          transaktionsidentitet = EXCLUDED.transaktionsidentitet, transaktionsdatum = EXCLUDED.transaktionsdatum, forfallodatum = EXCLUDED.forfallodatum,
          ranteberakningsdatum = EXCLUDED.ranteberakningsdatum, transaktionstext = EXCLUDED.transaktionstext,
          belopp_skatteverket = EXCLUDED.belopp_skatteverket, belopp_kronofogden = EXCLUDED.belopp_kronofogden, status = EXCLUDED.status, source = EXCLUDED.source
      """),
      {"rows": js_stringify(list(rows))},
    )

  try:
    await written(session, upsert)
  except DBAPIError as e:
    message = pg_error_message(e)
    log.error("upsert failed", {"companyId": company_id, "message": message})  # noqa: TRY400 - the TS log.error
    raise RuntimeError(f"Kunde inte spara skattekonto-transaktioner: {message}") from e


async def _remove_withdrawn_upcoming_rows(session: AsyncSession, company_id: str, current_keys: list[str]) -> None:
  """The kommande list is Skatteverket's whole forecast, so a stored upcoming row it no longer carries was withdrawn there. Only rows the API
  wrote and nobody acted on: a linked or ignored row is a step in the books and stays. Best effort: stale rows stay until the next sync."""

  async def remove() -> int:
    result = await session.execute(
      text("""
        DELETE FROM skattekonto_transactions
         WHERE company_id = :c AND status = 'upcoming' AND source = 'api' AND journal_entry_id IS NULL AND NOT is_ignored
           AND NOT dedup_key = ANY(CAST(:keys AS text[]))
        RETURNING id
      """),
      {"c": company_id, "keys": current_keys},
    )
    return len(result.all())

  try:
    removed = await written(session, remove)
  except DBAPIError as e:
    log.warn("withdrawn upcoming rows not removed", {"companyId": company_id, "message": pg_error_message(e)})
    return
  if removed:
    log.info("removed upcoming rows Skatteverket withdrew", {"companyId": company_id, "removed": removed})


async def _persist_reconciliation_summary(ctx: ExtensionContext, account: str | None) -> None:
  """So the Hem notice can say "skattekontot stämmer inte med bokföringen" without recomputing the bridge on every render. Best effort."""
  try:
    result = await get_skattekonto_reconciliation_status(ctx.session, ctx.company_id, account=account)
    if not result:
      return
    status = result.status
    latest = {
      "as_of": status["as_of"],
      "computed_at": _now_iso(),
      "external_balance": status["external_balance"],
      "ledger_balance": status["ledger_balance"],
      "unexplained_difference": status["unexplained_difference"],
      "counts": {name: status["counts"][name] for name in ("proposed", "unmatched_external", "unmatched_ledger")},
    }
    await ctx.settings.set(SKATTEKONTO_RECONCILIATION_LATEST_KEY, latest)
    await keep_written(ctx.session)
  except Exception as err:
    log.warn("reconciliation summary not persisted", {"companyId": ctx.company_id, "message": str(err)})


async def _fetch(ctx: ExtensionContext, auth: SkvAuth, audit_user_id: str | None) -> tuple[dict[str, Any], Transaktioner]:
  omfragad = await company_redovisare(ctx.session, ctx.company_id)
  if not omfragad:
    raise RuntimeError("Organisationsnummer saknas i företagsinställningar")
  # From the bookkeeping start: an enskild firma's skattekonto is the owner's personal one, and Skatteverket's default window would bring
  # in private rows from before the firma that no fiscal period covers.
  datum_from = _clamp_datum_from(await get_earliest_fiscal_period_start(ctx.session, ctx.company_id))
  actor = SkvAuditActor(ctx.company_id, audit_user_id)
  try:
    saldo = await get_saldo(ctx.session, auth, omfragad, actor)
    return saldo, await get_transaktioner(ctx.session, auth, omfragad, datum_from, actor)
  except Exception as err:
    unavailable = skattekonto_unavailable_reason(err)
    if unavailable:
      await _record_unavailable(ctx, unavailable)
    if isinstance(err, SkatteverketAuthError) and err.code in ("REFRESH_EXHAUSTED", "SESSION_EXPIRED", "TOKEN_CORRUPTED"):
      # To the token's owner, not whoever triggered the sync: only the owner can redo the BankID consent.
      owner = auth.user_id if auth.mode == "user" else ctx.user_id
      await event_bus.emit(event(SkattekontoConnectionExpired(reason=err.code, user_id=owner, company_id=ctx.company_id)), session=ctx.session)
      await keep_written(ctx.session)
    raise


def _warn_of_skipped(company_id: str, skipped: int, record: dict[str, Any]) -> None:
  rows = [
    {
      "status": entry["status"],
      "missing": entry["missing"],
      "transaktionsidentitet": entry["row"].get("transaktionsidentitet"),
      "transaktionsdatum": entry["row"]["transaktionsdatum"] if isinstance(entry["row"].get("transaktionsdatum"), str) else None,
    }
    for entry in record["rows"]
  ]
  fields = {"companyId": company_id, "skipped": skipped, "traceTruncated": record.get("truncated") is True, "rows": rows}
  log.warn("skipped transaktioner rows missing required fields", fields)


def _warn_of_repeated(company_id: str, dropped: Sequence[tuple[dict[str, Any], dict[str, Any]]]) -> None:
  rows = [
    {
      "transaktionsidentitet": row["transaktionsidentitet"],
      "transaktionsdatum": row["transaktionsdatum"],
      "droppedStatus": row["status"],
      "keptStatus": kept["status"],
      "amountDiffers": row["belopp_skatteverket"] != kept["belopp_skatteverket"],
    }
    for row, kept in dropped
  ]
  log.warn("skattekonto response repeated a transaction, one row kept per key", {"companyId": company_id, "rows": rows})


async def sync_skattekonto(ctx: ExtensionContext, auth: SkvAuth | None = None, *, audit_user_id: str | None = None) -> SkattekontoSyncResult:
  """Sync the company of `ctx`: fetch saldo and transactions, upsert the rows by dedup key (a kommande row that settles is updated in
  place), drop the withdrawn ones, settle AGI payments, refresh the match proposals, store the saldo and the reconciliation summary, and
  emit the events.

  `auth` defaults to the ctx user's own token. `audit_user_id` names the person who asked for a sync on the system credentials; without
  one the audit names the token's user, or nobody."""
  session, company_id = ctx.session, ctx.company_id
  auth = auth or SkvAuth("user", ctx.user_id, company_id)
  saldo, transaktioner = await _fetch(ctx, auth, audit_user_id or audit_user_id_for(auth))

  previous = await ctx.settings.get(SKATTEKONTO_BALANCE_SNAPSHOT_KEY)
  previous_balance = previous["saldo"].get("saldoSkatteverket") if isinstance(previous, dict) and isinstance(previous.get("saldo"), dict) else None

  incoming: list[tuple[RowStatus, dict[str, Any]]] = [
    *(("booked", tx) for tx in transaktioner.tidigare),
    *(("upcoming", tx) for tx in transaktioner.kommande),
  ]
  usable = [(status, tx) for status, tx in incoming if not _missing_required_fields(tx)]
  skipped = [(status, tx) for status, tx in incoming if _missing_required_fields(tx)]

  stored_ids = {tx["transaktionsidentitet"] for _, tx in usable if tx.get("transaktionsidentitet") is not None}
  trace = _SkippedTrace.merge(await ctx.settings.get(SKATTEKONTO_SKIPPED_ROWS_KEY), skipped, stored_ids)
  skipped_record = trace.record(trace.open_entries)
  # Resolved entries stay in the trace until the upsert has stored their rows: a sync that fails in between keeps their only record.
  await ctx.settings.set(SKATTEKONTO_SKIPPED_ROWS_KEY, trace.record(trace.entries) if trace.resolves else skipped_record)
  await keep_written(session)
  if skipped:
    _warn_of_skipped(company_id, len(skipped), skipped_record)

  all_rows, dropped = _one_row_per_dedup_key([_to_row(company_id, status, tx) for status, tx in usable])
  if dropped:
    _warn_of_repeated(company_id, dropped)
  booked_rows = [row for row in all_rows if row["status"] == "booked"]
  upcoming_rows = [row for row in all_rows if row["status"] == "upcoming"]

  stored_status = await _read_stored_statuses(session, company_id, [row["dedup_key"] for row in all_rows])
  new_with_id = [row for row in booked_rows if row["transaktionsidentitet"] is not None and row["dedup_key"] not in stored_status]
  if new_with_id:
    stored_status.update(dict.fromkeys(await _take_over_hash_rows(session, company_id, new_with_id), "booked"))

  # A booked row is never flipped back: a file-imported one hashes on the same material as a kommande row without an id.
  safe_rows = [row for row in all_rows if row["status"] == "booked" or stored_status.get(row["dedup_key"]) != "booked"]
  if safe_rows:
    await _upsert_rows(session, company_id, safe_rows)
  if trace.resolves:
    await ctx.settings.set(SKATTEKONTO_SKIPPED_ROWS_KEY, skipped_record)
    await keep_written(session)

  # Not when the body carried no list (nothing was said) or a kommande row was unusable (it may be one of the stored rows).
  if transaktioner.listed and not any(status == "upcoming" for status, _ in skipped):
    await _remove_withdrawn_upcoming_rows(session, company_id, [row["dedup_key"] for row in upcoming_rows])

  saldo_skatteverket = _saldo(saldo.get("saldoSkatteverket"))
  saldo_kronofogden = _saldo(saldo.get("saldoKronofogden"))
  await settle_agi_tax_payments(session, company_id, booked_rows, saldo_skatteverket)
  account = await ensure_skattekonto_account_derived(
    session, company_id, lambda err: log.warn("skattekonto account not derived", {"companyId": company_id, "message": str(err)})
  )
  proposals = await refresh_skattekonto_proposals(session, company_id, account)
  if proposals.proposed or proposals.cleared:
    log.info(
      "proposals refreshed",
      {
        "companyId": company_id,
        "considered": proposals.considered,
        "proposed": proposals.proposed,
        "cleared": proposals.cleared,
        "unchanged": proposals.unchanged,
      },
    )

  await ctx.settings.set(SKATTEKONTO_BALANCE_SNAPSHOT_KEY, {"saldo": saldo, "fetchedAt": int(time.time() * 1000)})
  await ctx.settings.set(SKATTEKONTO_LAST_SYNCED_AT_KEY, _now_iso())
  await keep_written(session)
  try:
    await ctx.settings.clear(SKATTEKONTO_UNAVAILABLE_KEY)
    await keep_written(session)
  except Exception as err:
    log.warn("skattekonto unavailable state not cleared", {"companyId": company_id, "message": str(err)})
  await _persist_reconciliation_summary(ctx, account)

  ids = {"user_id": ctx.user_id, "company_id": company_id}
  await ctx.emit(
    event(SkattekontoSynced(booked=len(booked_rows), upcoming=len(upcoming_rows), balance_skv=saldo_skatteverket, balance_kfm=saldo_kronofogden, **ids))
  )
  if _is_number(previous_balance) and _sign(as_amount(previous_balance)) != _sign(saldo_skatteverket):
    await ctx.emit(event(SkattekontoBalanceChanged(previous_balance=as_amount(previous_balance), current_balance=saldo_skatteverket, **ids)))
  # First appearances only, one per row stored as upcoming.
  for row in safe_rows:
    if row["status"] == "upcoming" and row["dedup_key"] not in stored_status:
      await ctx.emit(
        event(
          SkattekontoTransactionUpcoming(
            transaktionsdatum=row["transaktionsdatum"],
            forfallodatum=row["forfallodatum"] or "",
            transaktionstext=row["transaktionstext"],
            belopp_skatteverket=as_amount(row["belopp_skatteverket"]),
            **ids,
          )
        )
      )
  await keep_written(session)
  return SkattekontoSyncResult(len(booked_rows), len(upcoming_rows), len(skipped), saldo_skatteverket, saldo_kronofogden, _now_iso())


def _sign(value: Decimal) -> int:
  return (value > 0) - (value < 0)
