"""Confirm or reject the journal-entry match suggestions the SIE reconciliation sweep wrote (port of
src/lib/reconciliation/suggestions.ts, ported early by reconciliation.api.01). Confirming links each transaction to its
suggested verifikat through manual_link with full revalidation per pair; a pair that went stale is skipped and
reported, never a failed batch."""

import math
from dataclasses import dataclass, field
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.uuid import is_uuid
from api.invoices import service as invoicing
from api.money import to_double
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import db
from api.reconciliation.cash_account_scope import DEFAULT_SETTLEMENT_ACCOUNT
from api.transactions.voucher_bank_leg import holders_on_account, read_bank_leg_holders

type SuggestionSkipReason = Literal["not_found", "no_suggestion", "already_linked", "voucher_consumed", "amount_mismatch", "link_failed"]

CONFIRM_AMOUNT_TOLERANCE = 0.011
"""The TS's double bound on |(|tx| - |movement|)|."""


def _js_sign(value: float) -> int:
  """`Math.sign(x) !== Math.sign(y)` on finite doubles: -0 and 0 compare equal under ===."""
  return (value > 0) - (value < 0)


@dataclass
class SuggestionSkip:
  transaction_id: str
  reason: SuggestionSkipReason
  message: str | None = None


@dataclass
class SuggestionActionResult:
  confirmed: list[str] = field(default_factory=list)
  rejected: list[str] = field(default_factory=list)
  skipped: list[SuggestionSkip] = field(default_factory=list)


async def _fetch_suggestion_row(session: AsyncSession, company_id: Any, transaction_id: str) -> dict[str, Any] | None:
  if not is_uuid(transaction_id):
    return None
  return await db.one(
    session,
    """
    SELECT id, amount, currency, journal_entry_id, potential_journal_entry_id, potential_match_method,
           potential_match_confidence, cash_account_id
      FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
    """,
    {"id": transaction_id, "c": str(company_id)},
  )


async def _resolve_settlement_account(session: AsyncSession, company_id: Any, cash_account_id: str | None) -> str:
  """The row's own cash account's ledger, else the primary's, else 1930."""
  if cash_account_id:
    found = await db.rows(
      session,
      "SELECT ledger_account FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
      {"c": str(company_id), "id": cash_account_id},
    )
  else:
    found = await db.rows(session, "SELECT ledger_account FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND is_primary = true", {"c": str(company_id)})
  # .maybeSingle(): more than one row is an error, read as no row.
  return (found[0].get("ledger_account") if len(found) == 1 else None) or DEFAULT_SETTLEMENT_ACCOUNT


async def _verify_suggested_amount(session: AsyncSession, company_id: Any, tx: dict[str, Any], account_number: str) -> str | None:
  # journal_entry_lines has no company_id; the EXISTS scopes the read to the company's verifikat (Accounted had RLS).
  lines = await db.rows(
    session,
    """
    SELECT debit_amount, credit_amount, currency, amount_in_currency FROM journal_entry_lines
     WHERE journal_entry_id = CAST(:je AS uuid) AND account_number = :acct
       AND EXISTS (SELECT 1 FROM journal_entries je WHERE je.id = CAST(:je AS uuid) AND je.company_id = CAST(:c AS uuid))
    """,
    {"je": tx["potential_journal_entry_id"], "acct": account_number, "c": str(company_id)},
  )
  if not lines:
    return f"Verifikationen saknar rad på {account_number}"
  tx_currency = tx.get("currency") or "SEK"
  # The TS sums and compares doubles (`movement += amount`, `Number(tx.amount)`): transactions.amount and the line
  # amounts are unbounded numeric, so a sub-öre value can sit on the 0.011 bound, where the double and the exact sum
  # disagree (DECISIONS, reconciliation.api.03).
  movement = 0.0
  for line in lines:
    amount = bank.ledger_line_amount_in(line, tx_currency)
    if amount is None:
      return "Verifikationens belopp kan inte jämföras i transaktionens valuta"
    movement += to_double(amount)
  # Number(tx.amount): a NULL amount is 0 (finite); amount is NOT NULL in the schema but takes 'NaN'.
  raw = tx.get("amount")
  tx_amount = 0.0 if raw is None else to_double(raw)
  if not math.isfinite(tx_amount):
    return "Transaktionens belopp kunde inte läsas"
  if abs(abs(tx_amount) - abs(movement)) > CONFIRM_AMOUNT_TOLERANCE:
    return "Beloppet stämmer inte längre med verifikationen"
  if _js_sign(tx_amount) != _js_sign(movement):
    return "Riktningen stämmer inte längre med verifikationen"
  return None


async def confirm_journal_entry_suggestions(session: AsyncSession, company_id: Any, user_id: Any, transaction_ids: list[str]) -> SuggestionActionResult:
  """confirmJournalEntrySuggestions: link each row to its suggested verifikat, skipping stale pairs with a reason."""
  result = SuggestionActionResult()
  for transaction_id in transaction_ids:
    tx = await _fetch_suggestion_row(session, company_id, transaction_id)
    if not tx:
      result.skipped.append(SuggestionSkip(transaction_id, "not_found"))
      continue
    if tx.get("journal_entry_id"):
      result.skipped.append(SuggestionSkip(transaction_id, "already_linked"))
      continue
    if not tx.get("potential_journal_entry_id"):
      result.skipped.append(SuggestionSkip(transaction_id, "no_suggestion"))
      continue
    # A verifikat another transaction already settles is not offered twice. A suggestion is one row for the voucher's whole
    # bank movement, so any other row holding it on this account in this direction, by its pointer or by a bank_line slice
    # (a bulk-booked samlingsverifikat, a 1:N split), leaves no room for it (GitHub #3507).
    voucher_id = str(tx["potential_journal_entry_id"])
    held = await read_bank_leg_holders(session, company_id, [voucher_id], [transaction_id])
    if held is None:
      result.skipped.append(SuggestionSkip(transaction_id, "link_failed", "Kunde inte läsa verifikationens befintliga kopplingar. Försök igen."))
      continue
    # Number(tx.amount): a NULL amount is 0.
    tx_sign = _js_sign(0.0 if tx.get("amount") is None else to_double(tx["amount"]))
    on_account = holders_on_account(held.get(voucher_id, []), cash_account_id=tx.get("cash_account_id"), currency=tx.get("currency") or "SEK")
    if any(_js_sign(to_double(holder.amount)) == tx_sign for holder in on_account):
      result.skipped.append(SuggestionSkip(transaction_id, "voucher_consumed"))
      continue
    account_number = await _resolve_settlement_account(session, company_id, tx.get("cash_account_id"))
    problem = await _verify_suggested_amount(session, company_id, tx, account_number)
    if problem:
      result.skipped.append(SuggestionSkip(transaction_id, "amount_mismatch", problem))
      continue
    method, confidence = tx.get("potential_match_method"), tx.get("potential_match_confidence")
    link = await bank.manual_link(
      session,
      company_id,
      transaction_id,
      tx["potential_journal_entry_id"],
      user_id,
      account_number,
      # A person confirmed the matcher's suggestion: the matcher and its score are the evidence, the confirmation is the
      # basis.
      link_basis={
        "basis": "user_confirmed",
        "evidence": {**({"rule_id": method} if method else {}), **({"score": float(confidence)} if confidence is not None else {})},
      },
    )
    if not link["success"]:
      # Another row took the bank leg between the check above and the link.
      reason: SuggestionSkipReason = "voucher_consumed" if link.get("code") == "VOUCHER_BANK_LEG_CONSUMED" else "link_failed"
      result.skipped.append(SuggestionSkip(transaction_id, reason, link.get("error")))
      continue
    result.confirmed.append(transaction_id)
    await invoicing.log_match_event(
      session,
      user_id,
      transaction_id,
      "linked_to_existing_voucher",
      {
        "matchMethod": method,
        "matchConfidence": float(confidence) if confidence is not None else None,
        "newState": {"journal_entry_id": tx["potential_journal_entry_id"], "reconciliation_method": "manual", "confirmed_suggestion": True},
      },
    )
  return result


async def reject_journal_entry_suggestions(session: AsyncSession, company_id: Any, user_id: Any, transaction_ids: list[str]) -> SuggestionActionResult:
  """rejectJournalEntrySuggestions: clear each row's suggestion."""
  result = SuggestionActionResult()
  for transaction_id in transaction_ids:
    tx = await _fetch_suggestion_row(session, company_id, transaction_id)
    if not tx:
      result.skipped.append(SuggestionSkip(transaction_id, "not_found"))
      continue
    if not tx.get("potential_journal_entry_id"):
      result.skipped.append(SuggestionSkip(transaction_id, "no_suggestion"))
      continue
    _, error = await db.attempt(
      session,
      lambda transaction_id=transaction_id: db.execute(
        session,
        """
        UPDATE transactions SET potential_journal_entry_id = NULL, potential_match_method = NULL, potential_match_confidence = NULL
         WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
        """,
        {"id": transaction_id, "c": str(company_id)},
      ),
    )
    if error:
      result.skipped.append(SuggestionSkip(transaction_id, "link_failed", str(error.orig)))
      continue
    result.rejected.append(transaction_id)
    await invoicing.log_match_event(
      session,
      user_id,
      transaction_id,
      "suggestion_cleared",
      {
        "previousState": {
          "potential_journal_entry_id": tx["potential_journal_entry_id"],
          "potential_match_method": tx.get("potential_match_method"),
          "potential_match_confidence": tx.get("potential_match_confidence"),
        }
      },
    )
  return result
