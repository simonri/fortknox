"""A verifikat posted on a bank account meets the bank rows that are already in (port of
src/lib/reconciliation/voucher-bank-link.ts).

The bank matcher links a bank row to the verifikat that books it when the row arrives (a bank sync, a bank file) or
when the books do (a SIE import). A verifikat typed afterwards met nothing: its row stayed under Att bokföra with
Bokför beside the verifikat that books it, which invites booking the money twice (crm#1958). So every door that posts a
typed verifikat runs the same matcher for it, and so does every rättelse (link_open_bank_rows_to_corrected_voucher).
What a match is stays the matcher's answer, at the unattended floor and with every other sweep's writes: the same
amount on the same date links the row, a date a few days off leaves a suggestion.

It never guesses: the run covers every open row and every unlinked verifikat of the account inside the window and keeps
this verifikat's match only when nothing there rivals it (run_reconciliation's only_journal_entry_ids). Which accounts
carry bank rows is cash_accounts' answer, never an account range; a company without a row for the account is left as it
was. A verifikat between two such accounts gets a row on each, the second as a second leg.

A door that books a bank row asks the same for the verifikat it posted, on its other accounts only
(link_other_account_rows): the row it booked holds the line on its own account.

Best-effort: the verifikat is posted whatever happens here. A failure rolls back to its savepoint, is logged, and the
row stays open for Matcha mot befintlig verifikation. `voucher` is {journal_entry_id, entry_date, lines:
[{account_number}]}; `log` is a structlog logger; the answer is {linked, suggested}.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.correction_chain import MAX_CHAIN_WALK
from api.common.dates import add_days_iso
from api.reconciliation import db
from api.reconciliation.bank_reconciliation import MATCH_DATE_RANGE_DAYS
from api.reconciliation.unattended_sweep import run_unattended_reconciliation_sweep


def _nothing() -> dict[str, int]:
  return {"linked": 0, "suggested": 0}


async def link_open_bank_rows_to_voucher(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, voucher: Mapping[str, Any], log: Any
) -> dict[str, int]:
  """linkOpenBankRowsToVoucher: {linked, suggested}, the open bank rows now linked to the verifikat and those that
  carry it as a suggestion."""
  ledger_accounts = list(dict.fromkeys(line["account_number"] for line in voucher["lines"]))
  if not ledger_accounts:
    return _nothing()
  journal_entry_id = str(voucher["journal_entry_id"])
  entry_date = str(voucher["entry_date"])
  about = {"companyId": str(company_id), "journalEntryId": journal_entry_id}
  try:
    async with session.begin_nested():
      sweep = await run_unattended_reconciliation_sweep(
        session,
        company_id,
        user_id,
        date_from=add_days_iso(entry_date, -MATCH_DATE_RANGE_DAYS),
        date_to=add_days_iso(entry_date, MATCH_DATE_RANGE_DAYS),
        ledger_accounts=ledger_accounts,
        journal_entry_ids=[journal_entry_id],
      )
  except Exception as err:
    log.error("typed verifikat posted but the bank matcher failed; its bank row stays open", error=str(err), **about)  # noqa: TRY400 - logged as the TS log.error did
    return _nothing()
  if sweep.errors > 0:
    log.warning("typed verifikat posted, the bank matcher ran with errors; a bank row may still be open", errors=sweep.errors, **about)
  if sweep.applied > 0 or sweep.suggested > 0:
    log.info("typed verifikat met its open bank rows", linked=sweep.applied, suggested=sweep.suggested, **about)
  return {"linked": sweep.applied, "suggested": sweep.suggested}


async def link_other_account_rows(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, voucher: Mapping[str, Any], booked_accounts: Sequence[str], log: Any
) -> dict[str, int]:
  """linkOtherAccountRows: the bank matcher for `voucher` on its lines outside `booked_accounts` (the booked rows' own
  ledger accounts, whose rows hold their lines already)."""
  own = set(booked_accounts)
  lines = [line for line in voucher["lines"] if line["account_number"] not in own]
  return await link_open_bank_rows_to_voucher(session, company_id, user_id, {**voucher, "lines": lines}, log)


async def link_open_bank_rows_to_corrected_voucher(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, journal_entry_id: UUID | str, log: Any
) -> dict[str, int]:
  """linkOpenBankRowsToCorrectedVoucher: the same meeting for a posted verifikat a rättelse left, one an inline
  rättelse changed inside itself or the corrected verifikat a storno rättelse or a move to another date posted. It is
  read as the rättelse left it. Left to a person, and so meeting nothing:
    - a verifikat no longer posted;
    - one somebody once unlinked from a bank row (koppla bort), or a later rättelse of one they did, however many steps
      down the chain: no unattended run gives a person's answer again;
    - one behind a chain longer than the walk reads (MAX_CHAIN_WALK);
    - a rättelse whose original still stands (a locked year's verifikat corrected in the first open period), or a later
      rättelse of one: its bank line restates the original's, whose money moved with the original's own row."""
  entry_id = str(journal_entry_id)
  about = {"companyId": str(company_id), "journalEntryId": entry_id}
  try:
    async with session.begin_nested():
      entry = await db.one(
        session,
        """
        SELECT je.entry_date, je.status, je.correction_of_id,
               ARRAY(SELECT l.account_number FROM journal_entry_lines l WHERE l.journal_entry_id = je.id ORDER BY l.sort_order, l.id) AS accounts
        FROM journal_entries je
        WHERE je.id = CAST(:id AS uuid) AND je.company_id = CAST(:c AS uuid)
        """,
        {"id": entry_id, "c": str(company_id)},
      )
      if entry is None or entry["status"] != "posted":
        return _nothing()
      chain = await _correction_chain_of(session, company_id, entry["correction_of_id"])
      if not chain.complete:
        log.info("verifikat corrected; its rättelse chain runs past what the walk reads, so the bank matcher leaves it to a person", **about)
        return _nothing()
      if chain.original_stands:
        log.info("verifikat corrected; a rättelse of a verifikat that still stands, so its bank row stays with that verifikat", **about)
        return _nothing()
      if await _any_unlinked_from_bank_row(session, [entry_id, *chain.ids]):
        log.info("verifikat corrected; once unlinked from a bank row, so the bank matcher leaves it to a person", **about)
        return _nothing()
  except Exception as err:
    log.error("verifikat corrected but reading it for the bank matcher failed; its bank row stays open", error=str(err), **about)  # noqa: TRY400 - logged as the TS log.error did
    return _nothing()
  voucher = {"journal_entry_id": entry_id, "entry_date": entry["entry_date"], "lines": [{"account_number": a} for a in entry["accounts"]]}
  return await link_open_bank_rows_to_voucher(session, company_id, user_id, voucher, log)


@dataclass(frozen=True, slots=True)
class _Chain:
  ids: list[str]
  # One of them is still posted: a rättelse moved to the first open period leaves its original so.
  original_stands: bool
  # False when the chain goes on past MAX_CHAIN_WALK steps: what was not read could be unlinked or still stand.
  complete: bool


async def _correction_chain_of(session: AsyncSession, company_id: UUID | str, parent_id: str | None) -> _Chain:
  """correctionChainOf: the verifikat a rättelse chain leads back through, by correction_of_id, from `parent_id` to the
  chain's start. A cycle or a parent not found ends the walk."""
  ids: list[str] = []
  original_stands = False
  next_id = parent_id
  while next_id and next_id not in ids:
    if len(ids) == MAX_CHAIN_WALK:
      return _Chain(ids, original_stands, complete=False)
    row = await db.one(
      session,
      "SELECT id, status, correction_of_id FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": next_id, "c": str(company_id)},
    )
    if row is None:
      break
    original_stands = original_stands or row["status"] == "posted"
    ids.append(row["id"])
    next_id = row["correction_of_id"]
  return _Chain(ids, original_stands, complete=True)


async def _any_unlinked_from_bank_row(session: AsyncSession, journal_entry_ids: Sequence[str]) -> bool:
  """wasUnlinkedFromBankRow, for each id: koppla bort leaves an 'unmatched' row in the behandlingshistorik that names
  the verifikat as the row's pointer (journal_entry_id) or among a split row's (journal_entry_ids). A row with a reason
  is not one: ignoring a bank row releases its pointer and says nothing about the verifikat's own bank line. Most rows
  of that log carry no company_id, so it is read by the verifikat's id alone: the caller has read the verifikat in its
  company."""
  for journal_entry_id in journal_entry_ids:
    found = await db.one(
      session,
      """
      SELECT id FROM payment_match_log
      WHERE action = 'unmatched' AND previous_state->>'reason' IS NULL
        AND (previous_state->>'journal_entry_id' = :id OR previous_state @> CAST(:among AS jsonb))
      LIMIT 1
      """,
      {"id": journal_entry_id, "among": json.dumps({"journal_entry_ids": [journal_entry_id]})},
    )
    if found:
      return True
  return False
