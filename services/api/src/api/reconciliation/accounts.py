"""The account-keyed reconciliation surface's reads (port of src/lib/reconciliation/service.ts, ported early by
reconciliation.api.01): the side list of the Avstämning page (every account with an outside truth and its status) and
one account's status with its bridge. The dashboard routes, v1 and MCP share them. Re-exported from
api.reconciliation.service."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.twins import superseded_twins
from api.common.dates import days_between_iso, today_iso_stockholm
from api.common.logger import create_logger
from api.money import round_ore
from api.reconciliation import bank_balance_check, db, manual_reconciliation, signoff_store
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.bank_logos import bank_logo_url
from api.reconciliation.manual_reconciliation import BalanceSheetSnapshot
from api.reconciliation.schemas import SKATTEKONTO_ACCOUNT_KEY, STALE_AFTER_DAYS, bank_account_key, parse_account_key

log = create_logger("reconciliation/service")

_CASH_COLUMNS = """
  id, name, ledger_account, currency, iban, enabled, is_primary, source, bank_connection_id, balance, available_balance,
  balance_updated_at, balance_reference, created_at
"""


def _now_iso() -> str:
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _default_window(today: str) -> dict[str, str]:
  return {"from": f"{today[:4]}-01-01", "to": today}


async def _latest_bank_sync_at(session: AsyncSession, company_id: Any, account: dict[str, Any], connection_synced_at: Any = ...) -> str | None:
  """The later of the account's newest transaction and its connection's last sync (read here when not given)."""
  found = await db.guarded(
    session,
    lambda: db.rows(
      session,
      "SELECT created_at FROM transactions WHERE company_id = CAST(:c AS uuid) AND cash_account_id = CAST(:a AS uuid) ORDER BY created_at DESC LIMIT 1",
      {"c": str(company_id), "a": account["id"]},
    ),
    [],
  )
  last_tx = found[0]["created_at"] if found else None
  last_synced = None if connection_synced_at is ... else connection_synced_at
  if connection_synced_at is ... and account.get("bank_connection_id"):
    conn = await db.guarded(
      session,
      lambda: db.rows(
        session,
        "SELECT last_synced_at FROM bank_connections WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": account["bank_connection_id"], "c": str(company_id)},
      ),
      [],
    )
    last_synced = conn[0]["last_synced_at"] if len(conn) == 1 else None
  if not last_synced:
    return last_tx
  if not last_tx:
    return last_synced
  return last_synced if last_synced > last_tx else last_tx


def _is_stale(synced_at: str | None, today: str) -> bool:
  if not synced_at:
    return True
  days = days_between_iso(synced_at[:10], today)
  return not (isinstance(days, float) and days != days) and days > STALE_AFTER_DAYS


def _bank_bridge(status: dict[str, Any], account_number: str) -> list[dict[str, Any]]:
  lines: list[dict[str, Any]] = [
    {
      "key": "bank_transactions",
      "label_sv": "Rörelse på banken i perioden",
      "label_en": "Movement on the bank in the period",
      "amount": status["bank_transaction_total"],
      "count": None,
      "items_bucket": None,
    },
    {
      "key": "unmatched_external",
      "label_sv": "Omatchade banktransaktioner",
      "label_en": "Unmatched bank transactions",
      "amount": round_ore(-status["unmatched_transaction_total"]),
      "count": status["unmatched_transaction_count"],
      "items_bucket": "unmatched_external",
    },
  ]
  if status["unmatched_gl_line_total"] is not None:
    lines.append(
      {
        "key": "unmatched_ledger",
        "label_sv": f"Verifikationer på {account_number} utan banktransaktion",
        "label_en": f"Vouchers on {account_number} without a bank transaction",
        "amount": status["unmatched_gl_line_total"],
        "count": status["unmatched_gl_line_count"],
        "items_bucket": "unmatched_ledger",
      }
    )
  # Verifikat settled against a verifikat dated outside the window (a wrong booking corrected the month after):
  # explained, so not in the line above, but their amounts are still part of this period's difference.
  if (status.get("settled_gl_entry_count") or 0) > 0:
    lines.append(
      {
        "key": "settled_ledger",
        "label_sv": f"Verifikationer på {account_number} kopplade mot verifikat utanför perioden",
        "label_en": f"Vouchers on {account_number} settled against vouchers outside the period",
        "amount": status["settled_gl_line_total"],
        "count": status["settled_gl_entry_count"],
        "items_bucket": "matched",
      }
    )
  if status["ignored_transaction_count"] > 0:
    lines.append(
      {
        "key": "ignored",
        "label_sv": "Ignorerade transaktioner",
        "label_en": "Ignored transactions",
        "amount": status["ignored_transaction_total"],
        "count": status["ignored_transaction_count"],
        "items_bucket": "ignored",
      }
    )
  # Verifikat dated before the bank's history are outside the comparison (crm#1221): the ledger side then starts where
  # the bank's does. They are no bridge line; the bank block carries their count and total.
  from_ = status["history_start"] if (status.get("before_history_count") or 0) > 0 else None
  lines.append(
    {
      "key": "ledger_balance",
      "label_sv": f"Bokfört på {account_number} från {from_}" if from_ else f"Bokfört på {account_number} i perioden",
      "label_en": f"Booked on {account_number} from {from_}" if from_ else f"Booked on {account_number} in the period",
      "amount": status["gl_1930_period_movement"],
      "count": None,
      "items_bucket": None,
    }
  )
  return lines


async def _bank_status(
  session: AsyncSession, company_id: Any, account: dict[str, Any], window: dict[str, str], today: str, synced_at: str | None
) -> dict[str, Any]:
  currency = account.get("currency") or "SEK"
  raw = await bank.get_reconciliation_status(
    session, company_id, window["from"], window["to"], account["ledger_account"], currency, account["id"], bool(account.get("is_primary"))
  )
  # The bank-reported balance lives only in the bank block, never in external_balance (PR #2118); exposed only with
  # its timestamp.
  reported = None if account.get("balance") is None or account.get("balance_updated_at") is None else db.num(account["balance"])
  available = None if reported is None or account.get("available_balance") is None else db.num(account["available_balance"])
  # No bank row at all on the account, from any source (the feed, a bank file, the API): there is no outside side to
  # compare with, so nothing is avstämt, however equal two zeros are (PH 195).
  no_bank_rows = raw.get("history_start") is None and raw.get("bank_transaction_count") == 0 and raw["ignored_transaction_count"] == 0
  return {
    "account_key": bank_account_key(account["id"]),
    "kind": "bank",
    "account_number": account["ledger_account"],
    "currency": currency,
    "window": {"from": window["from"], "to": window["to"]},
    "as_of": _now_iso(),
    "stale": _is_stale(synced_at, today),
    "external_balance": None,
    "ledger_balance": raw["gl_1930_period_movement"],
    "difference": raw["difference"],
    "unexplained_difference": raw["unexplained_difference"],
    "is_reconciled": raw["is_reconciled"] and not no_bank_rows,
    "bridge": _bank_bridge(raw, account["ledger_account"]),
    "counts": {
      "proposed": 0,
      "unmatched_external": raw["unmatched_transaction_count"],
      "unmatched_ledger": raw["unmatched_gl_line_count"],
      "matched": raw["matched_count"],
      "ignored": raw["ignored_transaction_count"],
    },
    "skattekonto": None,
    "bank": {
      **raw,
      "bank_reported_balance": reported,
      "bank_reported_available_balance": available,
      "bank_balance_updated_at": None if reported is None else account.get("balance_updated_at"),
      # The page says this instead of a verdict (PH 195).
      "no_bank_rows": no_bank_rows,
    },
  }


def _state_of(status: dict[str, Any] | None) -> dict[str, Any] | None:
  if not status:
    return None
  state = "reconciled" if status["is_reconciled"] else "stale" if status["stale"] else "open"
  return {
    "state": state,
    "as_of": status["as_of"],
    "unexplained_difference": status["unexplained_difference"],
    "open_counts": {
      "proposed": status["counts"]["proposed"],
      "unmatched_external": status["counts"]["unmatched_external"],
      "unmatched_ledger": status["counts"]["unmatched_ledger"],
    },
  }


async def list_reconciliation_accounts(
  session: AsyncSession,
  company_id: Any,
  *,
  today: str | None = None,
  with_status: bool = True,
  window_from: str | None = None,
  window_to: str | None = None,
  balance_sheet: BalanceSheetSnapshot | None = None,
) -> list[dict[str, Any]]:
  """listReconciliationAccounts: the enabled cash accounts (primary first, then ledger order), the skattekonto when it
  is configured, then the manual balance accounts. A failed status, skattekonto or manual read costs only that part,
  never the list. `balance_sheet`: the balances through window_to when the caller has read
  them, for the manual accounts."""
  today = today or today_iso_stockholm()
  window = {"from": window_from or _default_window(today)["from"], "to": window_to or _default_window(today)["to"]}

  try:
    async with session.begin_nested():
      cash_accounts = await db.rows(
        session,
        f"SELECT {_CASH_COLUMNS} FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND enabled = true ORDER BY is_primary DESC, ledger_account ASC",
        {"c": str(company_id)},
      )
  except Exception as err:
    raise RuntimeError(f"Kunde inte hämta kassakonton: {err}") from err

  # Reconnect duplicates: a rail folds the superseded row away, never drops it silently, it may still hold unlinked rows.
  twins = await superseded_twins(session, company_id, cash_accounts)
  superseded_by = {row_id: bank_account_key(keeper) for row_id, keeper in twins.items()}

  signoffs: dict[str, dict[str, Any]] = {}
  try:
    signoffs = await signoff_store.get_latest_signoffs(session, company_id)
  except Exception as err:
    log.warn("sign-off read failed", {"companyId": str(company_id), "error": str(err)})

  bank_name_by_connection: dict[str, str] = {}
  synced_at_by_connection: dict[str, str | None] = {}
  connection_ids = list(dict.fromkeys(a["bank_connection_id"] for a in cash_accounts if a.get("bank_connection_id")))
  if connection_ids:
    conn_rows, conn_error = await db.attempt(
      session,
      lambda: db.rows(
        session,
        "SELECT id, bank_name, last_synced_at FROM bank_connections WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)",
        {"ids": connection_ids, "c": str(company_id)},
      ),
    )
    if conn_error is not None:
      log.warn("bank_connections read failed; monograms instead of logos", {"companyId": str(company_id), "error": str(conn_error.orig)})
    for r in conn_rows or []:
      if r.get("bank_name"):
        bank_name_by_connection[r["id"]] = r["bank_name"]
      synced_at_by_connection[r["id"]] = r.get("last_synced_at")

  bank_accounts: list[dict[str, Any]] = []
  for a in cash_accounts:
    status = None
    connection_synced_at = synced_at_by_connection.get(a["bank_connection_id"]) if a.get("bank_connection_id") else None
    # One read of the sync time serves both the status and the row.
    synced_at = await _latest_bank_sync_at(session, company_id, a, connection_synced_at)
    if with_status:
      try:
        async with session.begin_nested():
          status = await _bank_status(session, company_id, a, window, today, synced_at)
      except Exception as err:
        log.warn("bank status failed for account", {"companyId": str(company_id), "cashAccountId": a["id"], "error": str(err)})
    key = bank_account_key(a["id"])
    bank_accounts.append(
      {
        "account_key": key,
        "kind": "bank",
        "account_number": a["ledger_account"],
        # `a.name ?? ...`: only a NULL name falls back; an empty name stays empty.
        "name": a["name"] if a.get("name") is not None else f"Bankkonto {a['ledger_account']}",
        "currency": a.get("currency") or "SEK",
        "logo_url": bank_logo_url(bank_name_by_connection.get(a["bank_connection_id"]) if a.get("bank_connection_id") else None, a.get("name")),
        "source": {
          "type": "psd2" if a.get("bank_connection_id") else "bank_file" if a.get("source") == "file" else "manual",
          "synced_at": synced_at,
          "stale": _is_stale(synced_at, today),
        },
        "status": _state_of(status),
        "superseded_by": superseded_by.get(a["id"]),
        "signed_off_through": (signoffs.get(key) or {}).get("through_date"),
        "balance": None if a.get("balance") is None else db.num(a["balance"]),
        "balance_at": a.get("balance_updated_at"),
      }
    )

  skattekonto_account: dict[str, Any] | None = None
  try:
    async with session.begin_nested():
      result = await skattekonto.get_skattekonto_reconciliation_status(session, company_id, today=today)
    if result:
      s = result.status
      fetched_at = (s.get("skattekonto") or {}).get("fetched_at")
      state = _state_of(s)
      skattekonto_account = {
        "account_key": SKATTEKONTO_ACCOUNT_KEY,
        "kind": "skattekonto",
        "account_number": s["account_number"],
        "name": "Skattekonto",
        "currency": "SEK",
        # Skatteverket's API terms forbid its logo: the row shows a monogram.
        "logo_url": None,
        "source": {"type": "skatteverket_api", "synced_at": fetched_at, "stale": s["stale"]},
        "status": state if fetched_at else {**(state or {}), "state": "not_configured"},
        "superseded_by": None,
        "signed_off_through": (signoffs.get(SKATTEKONTO_ACCOUNT_KEY) or {}).get("through_date"),
        # Skatteverket's saldo: the skattekonto has no cash account to read it from.
        "balance": s.get("external_balance"),
        "balance_at": fetched_at,
      }
  except Exception as err:
    log.warn("skattekonto status failed", {"companyId": str(company_id), "error": str(err)})

  manual_accounts: list[dict[str, Any]] = []
  try:
    exclude = {a["ledger_account"] for a in cash_accounts}
    async with session.begin_nested():
      manual_accounts = await manual_reconciliation.list_manual_accounts(
        session, company_id, as_of=window["to"], exclude=exclude, signoffs=dict(signoffs), with_status=with_status, balance_sheet=balance_sheet
      )
    # The skattekonto row owns its own account.
    if skattekonto_account:
      manual_accounts = [a for a in manual_accounts if a["account_number"] != skattekonto_account["account_number"]]
  except Exception as err:
    log.warn("manual accounts failed", {"companyId": str(company_id), "error": str(err)})

  return [*bank_accounts, *([skattekonto_account] if skattekonto_account else []), *manual_accounts]


async def _balance_check(session: AsyncSession, company_id: Any, account: dict[str, Any], on: str | None) -> dict[str, Any]:
  """The bank's balance against the books on the bank's own day (or on `on`), beside the movement bridge
  (bank_balance_check.py). Read for one account only: the rail stays one status read per account. A failed read costs
  this block, never the status."""
  options = {"on": on} if on else {}
  try:
    async with session.begin_nested():
      result = await bank_balance_check.check_bank_balance(session, company_id, account, **options)
  except Exception as err:
    log.warn("bank balance check failed", {"companyId": str(company_id), "cashAccountId": account["id"], "error": str(err)})
    return {"balance_check": None, "balance_check_refusal": None}
  return {"balance_check": result["check"], "balance_check_refusal": result["refusal"]}


async def get_account_status(
  session: AsyncSession,
  company_id: Any,
  account_key: str,
  *,
  today: str | None = None,
  window_from: str | None = None,
  window_to: str | None = None,
  balance_check_on: str | None = None,
) -> dict[str, Any] | None:
  """getAccountStatus: one account's bridge (for the skattekonto with the item buckets the page renders under it),
  with its latest active sign-off. None for an unknown key or an account the company does not have. `balance_check_on`:
  a bank account's balance_check is read at the end of this day instead of the bank's own day for its last balance (a
  sign-off's through_date)."""
  parsed = parse_account_key(account_key)
  if not parsed:
    return None
  today = today or today_iso_stockholm()

  status: dict[str, Any] | None = None
  if parsed.kind == "skattekonto":
    result = await skattekonto.get_skattekonto_reconciliation_status(session, company_id, today=today, window_from=window_from, window_to=window_to)
    status = result.as_dict() if result else None
  if parsed.kind == "bank":
    try:
      async with session.begin_nested():
        found = await db.rows(
          session,
          f"SELECT {_CASH_COLUMNS} FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
          {"c": str(company_id), "id": parsed.cash_account_id},
        )
    except Exception as err:
      raise RuntimeError(f"Kunde inte hämta kassakonto: {err}") from err
    if not found:
      return None
    window = {"from": window_from or _default_window(today)["from"], "to": window_to or _default_window(today)["to"]}
    account = found[0]
    status = await _bank_status(session, company_id, account, window, today, await _latest_bank_sync_at(session, company_id, account))
    status["bank"] = {**status["bank"], **await _balance_check(session, company_id, account, balance_check_on)}
  if parsed.kind == "manual":
    status = await manual_reconciliation.get_manual_reconciliation_status(
      session, company_id, parsed.account_number or "", today=today, as_of=window_to or today
    )
  if not status:
    return None

  try:
    status["signoff"] = await signoff_store.get_latest_signoff(session, company_id, account_key)
  except Exception as err:
    log.warn("sign-off read failed", {"companyId": str(company_id), "accountKey": account_key, "error": str(err)})
    status["signoff"] = None

  signoff = status["signoff"]
  if (
    status["kind"] == "manual"
    and status["external_balance"] is None
    and signoff
    and signoff.get("external_balance") is not None
    and signoff["through_date"] == status["as_of"][:10]
  ):
    external: Decimal = signoff["external_balance"]
    difference = None if status["ledger_balance"] is None else round_ore(status["ledger_balance"] - external)
    status["external_balance"] = external
    status["difference"] = difference
    status["unexplained_difference"] = difference
    status["is_reconciled"] = difference is not None and abs(difference) < Decimal("0.005")
  return status
