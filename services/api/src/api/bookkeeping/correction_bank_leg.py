"""A storno + rättelse keeps a bank row's money on the bank row's own account (port of
src/lib/core/bookkeeping/correction-bank-leg.ts, bookkeeping.api.16; ported early: is_bank_ledger_account by
bookkeeping.delta.26, the rest by bookkeeping.delta.28).

A bank row anchors the verifikat that books its money, and the bank says which account the money moved on: the row's
cash account and its ledger account (bank_anchor_settlement_account, the definition the anchor guard uses).
correct_entry moves the row to the corrected verifikat, and guard_cash_transaction_binding refuses that move when the
corrected verifikat no longer books the row's leg there. Two shapes end like that. A correction that takes the bank leg
out, a purchase rebooked as a supplier invoice (cost / 2440), releases the row to Att bokföra, to be matched to the
payment verifikat (crm#1433). A correction that moves the leg to another bank account (1930 to 1931) is refused here,
before anything is written: a released row would invite booking the money a second time.

Read-only. A row with no cash account, a row whose settlement account cannot be resolved, or one whose original
verifikat never booked its leg (anchors from before the guard) is not judged: the release after the correction still
handles it.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.line_side import js_number_or_zero
from api.bookkeeping.service import CorrectionBankAccountChangedError

type Line = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class _AnchoredRow:
  id: str
  amount: float
  currency: str | None
  cash_account_id: str | None


def is_bank_ledger_account(account: str, cash_ledger_accounts: Collection[str]) -> bool:
  """A bank account for both rättelse paths: the chart's kassa och bank class or the ledger account of one of the
  company's cash accounts (a payment provider's or the skattekonto's ledger outside that class)."""
  return account.startswith("19") or account in cash_ledger_accounts


def _books_leg(lines: Sequence[Line], account: str, amount: float) -> bool:
  """The line books the row's direction on the account, as assert_bank_anchor_journal reads it."""
  for line in lines:
    if line["account_number"] != account:
      continue
    debit, credit = js_number_or_zero(line.get("debit_amount")), js_number_or_zero(line.get("credit_amount"))
    if credit > 0 if amount < 0 else debit > 0 if amount > 0 else credit > 0 or debit > 0:
      return True
  return False


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[Any]:
  """The rows of a read whose error the TS left unread (none)."""
  try:
    async with session.begin_nested():
      return list((await session.execute(text(sql), params)).mappings())
  except DBAPIError:
    return []


async def _load_anchored_rows(session: AsyncSession, company: str, entry_id: str) -> list[_AnchoredRow]:
  columns = "SELECT id::text AS id, amount, currency, cash_account_id::text AS cash_account_id FROM transactions WHERE company_id = :c"
  pointer = await _rows(session, f"{columns} AND journal_entry_id = CAST(:e AS uuid)", {"c": company, "e": entry_id})
  rows = {r["id"]: _AnchoredRow(r["id"], float(r["amount"]), r["currency"], r["cash_account_id"]) for r in pointer}
  links = await _rows(
    session,
    "SELECT transaction_id::text AS transaction_id, allocated_amount FROM transaction_voucher_links"
    + " WHERE company_id = :c AND journal_entry_id = CAST(:e AS uuid) AND role = 'bank_line'",
    {"c": company, "e": entry_id},
  )
  linked_ids = [link["transaction_id"] for link in links if link["transaction_id"] not in rows]
  if linked_ids:
    for r in await _rows(session, f"{columns} AND id = ANY(CAST(:ids AS uuid[]))", {"c": company, "ids": linked_ids}):
      # A 1:N slice books the row's share in the slice's direction.
      share = next((link["allocated_amount"] for link in links if link["transaction_id"] == r["id"]), None)
      rows[r["id"]] = _AnchoredRow(r["id"], float(share if share is not None else r["amount"]), r["currency"], r["cash_account_id"])
  return list(rows.values())


async def _settlement_account(session: AsyncSession, company: str, row: _AnchoredRow) -> str | None:
  try:
    async with session.begin_nested():
      return (
        await session.execute(
          text("SELECT public.bank_anchor_settlement_account(CAST(:c AS uuid), CAST(:cash AS uuid), :currency)"),
          {"c": company, "cash": row.cash_account_id, "currency": row.currency},
        )
      ).scalar_one_or_none()
  except DBAPIError:
    return None


async def assert_correction_keeps_bank_account(
  session: AsyncSession, company_id: UUID | str, original_entry_id: str, original_lines: Sequence[Line], corrected_lines: Sequence[Line]
) -> None:
  """Refuse a correction that moves the bank leg of a bank row the original anchors to another bank account
  (CorrectionBankAccountChangedError)."""
  company = str(company_id)
  cash_ledger_accounts: list[str] | None = None
  for row in await _load_anchored_rows(session, company, original_entry_id):
    # A row with no cash account (a CSV import, say) names no account the bank vouches for: its settlement account
    # falls back to the only enabled account or 1930, and a correction naming another account may be the first word on
    # where the money moved. Not judged.
    if not row.cash_account_id:
      continue
    settlement = await _settlement_account(session, company, row)
    if settlement is None or not _books_leg(original_lines, settlement, row.amount) or _books_leg(corrected_lines, settlement, row.amount):
      continue

    if cash_ledger_accounts is None:
      ledgers = await _rows(session, "SELECT ledger_account FROM cash_accounts WHERE company_id = :c", {"c": company})
      cash_ledger_accounts = [r["ledger_account"] for r in ledgers if r["ledger_account"]]
    moved_to = [
      account
      for account in dict.fromkeys(line["account_number"] for line in corrected_lines)
      if account != settlement and is_bank_ledger_account(account, cash_ledger_accounts) and _books_leg(corrected_lines, account, row.amount)
    ]
    if not moved_to:
      continue

    raise CorrectionBankAccountChangedError(
      settlement,
      moved_to,
      f"Verifikationen är kopplad till en banktransaktion på konto {settlement}, och banken visar att pengarna rörde sig där. "
      + f"Rättelsen flyttar beloppet till {', '.join(moved_to)}. Behåll beloppet på {settlement}. "
      + "Hör banktransaktionen inte till verifikationen (till exempel en dubblett), makulera verifikationen i stället, så kommer transaktionen "
      + "tillbaka till Att bokföra.",
    )
