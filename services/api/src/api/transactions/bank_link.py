"""The one "link a bank row to a posted verifikat" core (port of src/lib/transactions/bank-link.ts, body ported ahead by
reconciliation.delta.04 for manualLink; banking.delta.14 moved link_transaction_to_journal_entry onto it; banking.api.18 owns it).

Two doors link a bank transaction to a verifikat that already exists: manual_link (api.reconciliation.bank_reconciliation)
and link_transaction_to_journal_entry (link_journal_entry.py). Both validate the pair with `prepare_bank_link` and write
the pointer with `write_bank_link`, so a pair one door refuses the other refuses too. What differs stays with the door.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.cash_accounts import service as cash_accounts
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.reconciliation import db
from api.transactions import service as transactions_service
from api.transactions.voucher_bank_leg import (
  BankLegVerdict,
  bank_leg_consumed_message,
  bank_leg_direction_message,
  bank_leg_room,
  books_direction,
  fits_bank_leg,
  holders_on_account,
  read_bank_leg_holders,
)

log = create_logger("transactions/bank-link")

type BankLinkRefusalCode = Literal[
  "TRANSACTION_NOT_FOUND",
  # Bound to a cash account on another ledger account than the one reconciled.
  "TRANSACTION_OTHER_ACCOUNT",
  "TRANSACTION_IGNORED",
  "TRANSACTION_ALREADY_LINKED",
  # The row's bank account is in another currency than the row.
  "CURRENCY_MISMATCH",
  "ENTRY_NOT_FOUND",
  # A draft or a cancelled draft: not in the ledger.
  "ENTRY_NOT_POSTED",
  "ENTRY_REVERSED",
  # An opening balance or a storno: is_bank_movement_entry.
  "ENTRY_NOT_BANK_MOVEMENT",
  # The verifikat does not settle the row on the account: no line there, or the amounts differ.
  "NOT_SETTLED",
  "INVALID_SPLIT",
  # Someone else linked the row between the read and the write.
  "LINK_RACE",
  # The database's bank-anchor guard refused the write (PT409 BANK_ANCHOR_*): the same request can never succeed.
  "BANK_ANCHOR_REFUSED",
  # A 1:N slice asks a verifikat for more than other bank rows leave of it on the account.
  "OVER_ALLOCATED",
  # Other rows already hold the verifikat's bank leg in the row's direction (voucher_bank_leg.py, GitHub #3507).
  "VOUCHER_BANK_LEG_CONSUMED",
  "WRITE_FAILED",
]
"""Why a bank link was refused. Stable: a caller branches on the code, never on the Swedish sentence."""

ALREADY_LINKED = "Transaktionen är redan kopplad till en verifikation."


@dataclass(frozen=True, slots=True)
class PreparedBankLink:
  tx: dict[str, Any]
  # id, status, voucher_series, voucher_number, entry_date, source_type, source_id
  entry: dict[str, Any]
  # The ledger account the link settles on.
  account_number: str
  # Set when the voucher's bank leg sits on a sibling ledger the row moves to.
  repoint_cash_account_id: str | None
  # The pointer the write locks on: None, or a stale reversed-entry id.
  previous_journal_entry_id: str | None


@dataclass(frozen=True, slots=True)
class BankLinkRefusal:
  code: BankLinkRefusalCode
  error: str
  # The live link that blocks this one (TRANSACTION_ALREADY_LINKED).
  existing_journal_entry_id: str | None = None
  # The verifikat's status (ENTRY_NOT_POSTED, ENTRY_REVERSED).
  entry_status: str | None = None
  # VOUCHER_BANK_LEG_CONSUMED: what the verifikat books in the row's direction, what other rows hold, what is left.
  bank_leg: BankLegVerdict | None = None


def is_bank_movement_entry(entry: Mapping[str, Any]) -> bool:
  """isBankMovementEntry: can this verifikat be a bank row's movement? An opening balance predates the feed (a link to
  one is a permanent phantom difference) and a storno cancels a verifikat, so neither is a match candidate, and neither
  may be named by id. A verifikat labelled opening_balance off a fiscal year's first day is listed among the verifikat
  without a bank row, but it stays refused here and at the write."""
  return entry.get("source_type") not in ("opening_balance", "storno")


async def prepare_bank_link(
  session: AsyncSession,
  company_id: Any,
  *,
  transaction_id: str,
  journal_entry_id: str,
  account_number: str | None,
  bank_leg_overrun: Decimal | None = None,
) -> PreparedBankLink | BankLinkRefusal:
  """prepareBankLink: every check a bank link needs, on reads only.

  `account_number` is the ledger account the link settles on: the account being reconciled, or None for the row's own
  bank account. `bank_leg_overrun` is a signed amount the row may take beyond the verifikat's bank leg because the same
  act books it (the residual of book_residual_and_link); never a default."""
  company = str(company_id)
  tx = (
    await db.one(session, "SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": transaction_id, "c": company})
    if is_uuid(transaction_id)
    else None
  )
  if tx is None:
    return BankLinkRefusal("TRANSACTION_NOT_FOUND", "Transaktionen kunde inte hittas.")
  # A row split over several verifikat or bulk-booked carries no pointer. Only 'bank_line' rows count: a residual
  # booking's row (role 'other') is supplementary and must not strand the row after a storno of its main verifikat.
  junction = await db.rows(
    session, "SELECT journal_entry_id, role FROM transaction_voucher_links WHERE transaction_id = CAST(:id AS uuid)", {"id": transaction_id}
  )
  if transactions_service.has_bank_line_junction_row(junction):
    bank_line = next(row for row in junction if (row.get("role") or "bank_line") == "bank_line")
    return BankLinkRefusal("TRANSACTION_ALREADY_LINKED", ALREADY_LINKED, existing_journal_entry_id=bank_line["journal_entry_id"])
  if tx["is_ignored"] is True:
    return BankLinkRefusal("TRANSACTION_IGNORED", "Transaktionen är ignorerad. Återställ den innan du kopplar.")
  # Only a LIVE (posted) pointer blocks: a row still pointing at a reversed verifikat reads as unlinked (issue #988).
  previous: str | None = tx["journal_entry_id"]
  if previous is not None and await transactions_service.has_live_journal_entry_link(session, company_id, previous):
    return BankLinkRefusal("TRANSACTION_ALREADY_LINKED", ALREADY_LINKED, existing_journal_entry_id=previous)

  entry = (
    await db.one(
      session,
      """
      SELECT id, status, voucher_series, voucher_number, entry_date, source_type, source_id FROM journal_entries
       WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
      """,
      {"id": journal_entry_id, "c": company},
    )
    if is_uuid(journal_entry_id)
    else None
  )
  if entry is None:
    return BankLinkRefusal("ENTRY_NOT_FOUND", "Verifikationen kunde inte hittas.")
  if entry["status"] == "reversed":
    return BankLinkRefusal("ENTRY_REVERSED", "Verifikationen är makulerad och kan inte kopplas.", entry_status=entry["status"])
  if entry["status"] != "posted":
    return BankLinkRefusal("ENTRY_NOT_POSTED", "Verifikationen är inte bokförd ännu.", entry_status=entry["status"])
  if not is_bank_movement_entry(entry):
    return BankLinkRefusal("ENTRY_NOT_BANK_MOVEMENT", "Verifikationen är en ingående balans eller en storno och kan inte kopplas.")

  cash_account_id: str | None = tx["cash_account_id"]
  currency: str = tx["currency"] or "SEK"
  if account_number is None:
    # The link anchors the row on its own ledger, which refuses an account in another currency than the row: asked here,
    # the refusal is a code on a dry run and an approval alike.
    try:
      account_number = await resolve_settlement_account(session, company_id, cash_account_id, log, tx["currency"] if tx["currency"] is not None else "SEK")
    except Exception as err:
      if getattr(err, "code", None) != "BANK_BOOKING_CURRENCY_MISMATCH":
        raise
      return BankLinkRefusal("CURRENCY_MISMATCH", str(err))
  elif cash_account_id:
    own = await db.one(
      session,
      "SELECT ledger_account FROM cash_accounts WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": cash_account_id, "c": company},
    )
    if own and own["ledger_account"] and own["ledger_account"] != account_number:
      return BankLinkRefusal("TRANSACTION_OTHER_ACCOUNT", f"Transaktionen hör till {own['ledger_account']}, inte {account_number}")

  # Sibling ledgers of the SAME physical account (one IBAN, one currency) are accepted for the line check (#1643).
  allowed = [account_number]
  sibling_info = await cash_accounts.describe_cash_account_siblings(session, company_id, cash_account_id) if cash_account_id else None
  siblings: list[dict[str, Any]] = (sibling_info or {}).get("siblings") or []
  if siblings:
    allowed = list(dict.fromkeys([account_number, *(row["ledger_account"] for row in siblings)]))
  lines = await db.rows(
    session,
    """
    SELECT debit_amount, credit_amount, account_number, currency, amount_in_currency FROM journal_entry_lines
     WHERE journal_entry_id = CAST(:je AS uuid) AND account_number = ANY(:accts) ORDER BY id
    """,
    {"je": journal_entry_id, "accts": allowed},
  )
  if not lines:
    return BankLinkRefusal("NOT_SETTLED", f"Verifikationen saknar rad på {' eller '.join(allowed)}")

  # A voucher whose bank leg sits on a sibling ledger only moves the row there in the same write: when that sibling is
  # live, or when the row's own holder is gone and no sibling is live. A voucher booked only on a dead sibling is what is
  # wrong, so it is refused.
  repoint: str | None = None
  settling_ledger = account_number
  if not any(line["account_number"] == account_number for line in lines):
    sibling_ledgers = list(dict.fromkeys(line["account_number"] for line in lines))
    found = [next((row for row in siblings if row["ledger_account"] == ledger), None) for ledger in sibling_ledgers]
    movable = [row for row in found if row is not None and sibling_info is not None and cash_accounts.should_repoint_to_sibling(sibling_info, row)]
    destination = next((row for row in movable if row.get("live")), None) or (movable[0] if movable else None)
    if destination is None:
      log.warn(
        "refused a link to a voucher booked only on a dead sibling ledger",
        {"companyId": company, "transactionId": transaction_id, "accountNumber": account_number, "siblingLedgers": sibling_ledgers},
      )
      return BankLinkRefusal(
        "NOT_SETTLED",
        f"Verifikationen är bokförd på {' och '.join(sibling_ledgers)}, som inte är transaktionens konto ({account_number}). "
        + "Rätta verifikationen eller flytta transaktionen först.",
      )
    repoint = destination["id"]
    settling_ledger = destination["ledger_account"]

  # N:1 is allowed (a salary run paid in several transfers), but only within what the verifikat books on the account: a
  # row that does not fit in what other rows leave is a separate affärshändelse (GitHub #3507).
  held = await read_bank_leg_holders(session, company_id, [journal_entry_id], [transaction_id])
  if held is None:
    return BankLinkRefusal("WRITE_FAILED", "Kunde inte läsa verifikationens befintliga kopplingar. Försök igen.")
  holders = held.get(str(journal_entry_id), [])
  # A row with no cash account (legacy) settles on the ledger resolved above; the rows bound to that ledger's cash
  # account hold it as well.
  settling_cash_account_id = repoint or cash_account_id
  if settling_cash_account_id is None and any(h.cash_account_id is not None for h in holders):
    on_ledger = await db.one(
      session,
      "SELECT id FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND ledger_account = :acct",
      {"c": company, "acct": settling_ledger},
    )
    settling_cash_account_id = on_ledger["id"] if on_ledger else None
  room = bank_leg_room(
    [line for line in lines if line["account_number"] == settling_ledger],
    holders_on_account(holders, cash_account_id=settling_cash_account_id, currency=currency),
    currency,
  )
  amount = db.num(tx["amount"])
  voucher_label = format_voucher(entry) if entry["voucher_number"] is not None else str(journal_entry_id)
  # The bank-anchor guard's question, asked before the write so the refusal names the verifikat and the way through.
  if not books_direction(room, amount):
    return BankLinkRefusal("BANK_ANCHOR_REFUSED", bank_leg_direction_message(voucher_label=voucher_label, account_number=settling_ledger, amount=amount))
  verdict = fits_bank_leg(room, amount, bank_leg_overrun)
  if not verdict.fits:
    log.warn(
      "refused a link to a verifikat whose bank leg other rows already hold",
      {
        "companyId": company,
        "transactionId": transaction_id,
        "journalEntryId": journal_entry_id,
        "settlingLedger": settling_ledger,
        "remaining": verdict.remaining,
      },
    )
    return BankLinkRefusal(
      "VOUCHER_BANK_LEG_CONSUMED",
      bank_leg_consumed_message(voucher_label=voucher_label, account_number=settling_ledger, amount=amount, verdict=verdict),
      bank_leg=verdict,
    )

  return PreparedBankLink(tx, entry, account_number, repoint, previous)


def bank_link_method(entry: Mapping[str, Any], transaction_id: str) -> Literal["manual"] | None:
  """bankLinkMethod: the reconciliation_method write_bank_link records. A row put back on the verifikat booked from it
  (isBookedFromRow) restores that booking, which records no method; any other is a reconciliation link."""
  booked_from_row = entry.get("source_type") == "bank_transaction" and str(entry.get("source_id")) == str(transaction_id)
  return None if booked_from_row else "manual"


async def write_bank_link(
  session: AsyncSession,
  company_id: Any,
  *,
  transaction_id: str,
  journal_entry_id: str,
  prepared: PreparedBankLink,
  link_basis: str | Mapping[str, Any],
  fields: Mapping[str, str | None] | None = None,
) -> Literal["race"] | DBAPIError | None:
  """writeBankLink: write the pointer prepare_bank_link validated. The write re-checks the pointer it read (NULL, or the
  stale reversed-entry id being detached), so a concurrent re-link matches no row: "race". The database's error when it
  refused the write, None when it is linked. `link_basis` is why the door links the pair: a door, or `{basis, evidence?}`.
  `fields` are the door's own pointers written in the same update (invoice_id, the potential_* suggestions): uuid columns."""
  basis = (
    bookkeeping.link_basis_columns(link_basis)
    if isinstance(link_basis, str)
    else bookkeeping.link_basis_columns(link_basis["basis"], link_basis.get("evidence"))
  )
  sets = (
    "journal_entry_id = CAST(:je AS uuid), is_business = true, reconciliation_method = :method, link_basis = :basis, link_evidence = CAST(:evidence AS jsonb)"
  )
  params: dict[str, Any] = {
    "je": journal_entry_id,
    "method": bank_link_method(prepared.entry, transaction_id),
    "basis": basis["link_basis"],
    "evidence": None if basis["link_evidence"] is None else json.dumps(basis["link_evidence"]),
    "id": transaction_id,
    "c": str(company_id),
  }
  for column, value in (fields or {}).items():
    sets += f", {column} = CAST(:{column} AS uuid)"
    params[column] = value
  if prepared.repoint_cash_account_id:
    sets += ", cash_account_id = CAST(:ca AS uuid)"
    params["ca"] = prepared.repoint_cash_account_id
  lock = "journal_entry_id IS NULL"
  if prepared.previous_journal_entry_id is not None:
    lock = "journal_entry_id = CAST(:prev AS uuid)"
    params["prev"] = prepared.previous_journal_entry_id
  updated, error = await db.attempt(
    session,
    lambda: db.rows(session, f"UPDATE transactions SET {sets} WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND {lock} RETURNING id", params),
  )
  if error is not None:
    return error
  return None if updated else "race"
