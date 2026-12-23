"""Settle verifikat on one bank account against each other, and undo it (port of src/lib/reconciliation/ledger-settlement.ts,
crm#1074).

A wrong verifikat and the verifikat that takes it back claim nothing together. A storno says so itself; a rättelse booked
by hand or imported does not, so both stayed in "I bokföringen, saknas på banken" for good.

The policy is one sentence: what you can settle is what the list shows, at the amount it shows. Every verifikat must be in
the account's ledger-only list right now, be in no other live settlement, and the open amounts must sum to exactly zero.
Nothing is booked and no verifikat is touched, so period locks and a signed-off reconciliation do not stop it, and a
settlement never moves unexplained_difference. Same function for the dashboard route, the v1 API and the MCP executor.
"""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.db_error import db_error
from api.common.format import format_currency
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.money import ORE_TOLERANCE, round_ore
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import db
from api.reconciliation import ledger_settlement_store as store
from api.reconciliation.schemas import parse_account_key

log = create_logger("reconciliation/ledger-settlement")

type LedgerSettlementRefusal = Literal[
  "UNSUPPORTED_PAIR_SHAPE", "NOT_FOUND", "ENTRY_NOT_FOUND", "ENTRY_REVERSED", "ENTRY_NOT_OPEN", "ALREADY_SETTLED", "PAIR_NOT_CLOSED", "LINK_RACE"
]

MAX_ENTRIES = 50


def _refuse(code: LedgerSettlementRefusal, message: str) -> dict[str, Any]:
  return {"ok": False, "code": code, "message": message}


async def _cash_account(session: AsyncSession, company_id: Any, cash_account_id: str) -> dict[str, Any] | None:
  found, error = await db.attempt(
    session,
    lambda: db.one(
      session,
      "SELECT ledger_account, currency FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
      {"c": str(company_id), "id": cash_account_id},
    ),
  )
  if error:
    raise db_error(error, "Kunde inte läsa bankkontot") from error
  return found


async def settle_ledger_entries(
  session: AsyncSession, company_id: Any, user_id: Any, account_key: str, journal_entry_ids: Sequence[str], *, dry_run: bool = False
) -> dict[str, Any]:
  """settleLedgerEntries: `{ok: True, settlement: {settlement_id, account_number, entries}}` (settlement_id None on a dry
  run) or `{ok: False, code, message}`. Raises on a failed read or write."""
  ids = list(dict.fromkeys(journal_entry_ids))
  if len(ids) < 2:
    return _refuse("UNSUPPORTED_PAIR_SHAPE", "Det behövs minst två olika verifikat för att koppla dem mot varandra.")
  if len(ids) > MAX_ENTRIES:
    return _refuse("UNSUPPORTED_PAIR_SHAPE", f"Högst {MAX_ENTRIES} verifikat kan kopplas mot varandra åt gången.")

  parsed = parse_account_key(account_key)
  if not parsed or parsed.kind != "bank":
    return _refuse("UNSUPPORTED_PAIR_SHAPE", "Verifikat kan bara kopplas mot varandra på ett bankkonto. Ett par på det här kontot behöver minst en händelse.")
  account = await _cash_account(session, company_id, parsed.cash_account_id)
  if not account:
    return _refuse("NOT_FOUND", "Bankkontot finns inte i företaget.")
  if (account.get("currency") or "SEK") != "SEK":
    # The candidate list carries SEK amounts only, so "nets to zero" cannot be judged in the account's own currency yet.
    return _refuse("UNSUPPORTED_PAIR_SHAPE", "Verifikat kan ännu bara kopplas mot varandra på bankkonton i SEK.")
  ledger_account: str = account["ledger_account"]

  entry_rows, error = await db.attempt(
    session,
    lambda: db.rows(
      session,
      """
      SELECT id, status, entry_date, voucher_series, voucher_number FROM journal_entries
       WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
      """,
      {"c": str(company_id), "ids": [i for i in ids if is_uuid(i)]},
    ),
  )
  if error:
    raise db_error(error, "Kunde inte läsa verifikaten") from error
  entries = {e["id"]: e for e in entry_rows or []}
  for i in ids:
    entry = entries.get(i)
    if not entry:
      return _refuse("ENTRY_NOT_FOUND", f"Verifikationen {i} finns inte i företaget. Kontrollera id:t.")
    if entry["status"] == "reversed":
      return _refuse("ENTRY_REVERSED", f"Verifikat {format_voucher(entry)} ({i}) är makulerat: makuleringen tar redan ut det.")
    if entry["status"] != "posted":
      return _refuse("ENTRY_NOT_FOUND", f"Verifikationen {i} är inte bokförd.")

  live = await store.fetch_live_ledger_settlements(session, company_id, ledger_account)
  taken = next((m for m in live if m.journal_entry_id in entries), None)
  if taken:
    return _refuse(
      "ALREADY_SETTLED",
      f"Verifikat {format_voucher(entries[taken.journal_entry_id])} är redan kopplat mot ett annat verifikat på konto {ledger_account}. "
      + f"Koppla bort det först ({taken.settlement_id}).",
    )

  # The same list the page shows, over the dates the verifikat span: being in it IS the definition of ledger-only.
  dates = sorted(entries[i]["entry_date"] for i in ids)
  open_ = bank.open_amount_by_entry(await bank.fetch_unlinked_gl_lines(session, company_id, ledger_account, dates[0], dates[-1]), "SEK")
  total = Decimal(0)
  settled: list[dict[str, Any]] = []
  for i in ids:
    amount = open_.get(i)
    if amount is None:
      return _refuse(
        "ENTRY_NOT_OPEN",
        f"Verifikat {format_voucher(entries[i])} står inte bland verifikaten utan bankrad på konto {ledger_account}: det är redan kopplat till en bankrad, "
        + "saknar rad på kontot, eller är en ingående balans eller en makulering.",
      )
    total += amount
    entry = entries[i]
    settled.append(
      {
        "journal_entry_id": i,
        "voucher_series": entry["voucher_series"],
        "voucher_number": entry["voucher_number"],
        "entry_date": entry["entry_date"],
        "amount": amount,
      }
    )
  net = round_ore(total)
  if abs(net) >= ORE_TOLERANCE:
    return _refuse(
      "PAIR_NOT_CLOSED",
      f"Verifikaten tar inte ut varandra på konto {ledger_account}: tillsammans lämnar de {format_currency(net)}. "
      + "Bara verifikat som summerar till exakt 0 kan kopplas mot varandra.",
    )
  if dry_run:
    return {"ok": True, "settlement": {"settlement_id": None, "account_number": ledger_account, "entries": settled}}

  settlement_id = str(uuid4())
  written = await store.insert_ledger_settlement(
    session, company_id, settlement_id=settlement_id, account_number=ledger_account, settled_by=user_id, entries=settled
  )
  if not written.ok:
    if written.duplicate:
      return _refuse("LINK_RACE", "Ett av verifikaten kopplades precis av någon annan. Ladda om och försök igen.")
    raise RuntimeError(f"Kunde inte koppla verifikaten: {written.message}")
  log.info("ledger entries settled", {"companyId": str(company_id), "accountKey": account_key, "settlementId": settlement_id, "entries": len(settled)})
  return {"ok": True, "settlement": {"settlement_id": settlement_id, "account_number": ledger_account, "entries": settled}}


async def undo_ledger_settlement(session: AsyncSession, company_id: Any, user_id: Any, account_key: str, settlement_id: str) -> dict[str, Any] | None:
  """undoLedgerSettlement: its verifikat return to the ledger-only list; `{settlement_id, journal_entry_ids}`. None when
  the id is no live settlement on this account, so a caller can fall through to whatever else the id might be."""
  parsed = parse_account_key(account_key)
  if not parsed or parsed.kind != "bank":
    return None
  account = await _cash_account(session, company_id, parsed.cash_account_id)
  if not account:
    return None
  journal_entry_ids = await store.stamp_ledger_settlement_undone(session, company_id, account["ledger_account"], settlement_id, user_id)
  if not journal_entry_ids:
    return None
  log.info(
    "ledger settlement undone", {"companyId": str(company_id), "accountKey": account_key, "settlementId": settlement_id, "entries": len(journal_entry_ids)}
  )
  return {"settlement_id": settlement_id, "journal_entry_ids": journal_entry_ids}
