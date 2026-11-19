"""What a user can do to one bank transaction before it is booked (port of src/lib/transactions/manage.ts, ported
early by banking.api.01): delete a row typed in by hand, edit its working title, move it to another of the company's
cash accounts, and fill in a missing SEK rate. One implementation behind the dashboard routes and the v1 operations.

- Only a mutable staging row may change: not booked (journal_entry_id), not confirmed-matched (invoice_id /
  supplier_invoice_id). Once booked the row is räkenskapsinformation: the fix is unlink or storno.
- Delete also refuses rows fetched from the bank or imported from a file, and rows whose payment_match_log history
  the immutability trigger protects (BFL 7 kap).
- A move also refuses rows anchored through transaction_voucher_links (bulk-book N>1 sets no journal_entry_id), a
  target outside the company and a target in another currency.

Every UPDATE re-asserts the gate in its WHERE clause, so a row booked or auto-matched between read and write is
refused, never overwritten. A dry run reads, checks and answers a preview; it writes nothing, never calls Riksbanken
and never touches the exchange rate cache.
"""

import re
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from api.cash_accounts.manage import CashAccountOperationContext as OperationContext
from api.cash_accounts.service import reenable_if_unused
from api.currency.riksbanken import fetch_exchange_rate
from api.invoices.service import OperationOutcome
from api.money import round_ore, to_double
from api.transactions.origin import is_imported_transaction

__all__ = ["OperationContext", "delete_transaction", "refresh_transaction_exchange_rate", "update_transaction"]


def _tx_not_found() -> OperationOutcome:
  return OperationOutcome(ok=False, code="TX_CATEGORIZE_TX_NOT_FOUND")


def _failed(error: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


async def _fetch(ctx: OperationContext, columns: str, transaction_id: str) -> dict[str, Any] | None:
  """`.select(columns).eq('id').eq('company_id').single()`: None on any error (a non-UUID id included) or no row."""
  try:
    async with ctx.session.begin_nested():
      row = (
        (
          await ctx.session.execute(
            text(f"SELECT {columns} FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c"), {"id": transaction_id, "c": ctx.company_id}
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    return None
  return dict(row) if row else None


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------

_AUDIT_TRAIL = re.compile(r"Audit log entries cannot be modified or deleted", re.IGNORECASE)


async def delete_transaction(ctx: OperationContext, transaction_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Hard-delete one unbooked transaction the user created in the app. Bank-synced and file-imported rows can only
  be ignored; booked rows need unlink/storno. Success data `{transaction_id, deleted: true}`."""
  row = await _fetch(ctx, "id, journal_entry_id, bank_connection_id, import_source", transaction_id)
  if row is None:
    return _tx_not_found()
  if row["journal_entry_id"]:
    return OperationOutcome(ok=False, code="TRANSACTION_DELETE_BOOKED")
  if is_imported_transaction(row):
    return OperationOutcome(ok=False, code="TRANSACTION_DELETE_IMPORTED")

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "transaction_id": str(row["id"]),
        "would_delete": True,
        "import_source": row["import_source"],
        "note": "A row with payment match history is refused at commit (TRANSACTION_DELETE_HAS_AUDIT_TRAIL): the history is append-only.",
      },
    )

  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(text("DELETE FROM transactions WHERE id = :id AND company_id = :c"), {"id": transaction_id, "c": ctx.company_id})
  except DBAPIError as e:
    # An unbooked row can still carry payment_match_log rows (written at ingest for every auto-suggested match):
    # their FK cascades on delete but the audit-immutability trigger raises P0001.
    code = getattr(e.orig, "sqlstate", None) or getattr(getattr(e.orig, "__cause__", None), "sqlstate", None)
    if code == "P0001" or _AUDIT_TRAIL.search(str(e.orig)):
      return OperationOutcome(ok=False, code="TRANSACTION_DELETE_HAS_AUDIT_TRAIL")
    ctx.log.error("transaction delete failed", transactionId=transaction_id, code=code)  # noqa: TRY400 - logged as the TS log.error did
    return OperationOutcome(ok=False, code="TRANSACTION_DELETE_FAILED")

  ctx.log.info("transaction deleted", transactionId=transaction_id, actor=str(ctx.user_id))
  return OperationOutcome(ok=True, data={"transaction_id": str(row["id"]), "deleted": True})


# ---------------------------------------------------------------------------
# Update: working title and/or cash account
# ---------------------------------------------------------------------------


async def update_transaction(ctx: OperationContext, transaction_id: str, data: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Edit the working title (`description`) and/or move the row to another cash account (`account_number`, the
  target's BAS 19xx ledger account). Both only on an unbooked, unmatched row; the move also refuses a row anchored
  through transaction_voucher_links and a target in another currency, and turns a disabled unused target back on
  first. Passing the bank original as description restores the "not edited" tag. Success data `{id, description,
  title_edited_at, cash_account_id}`."""
  moving = "account_number" in data
  retitling = "description" in data
  locked_code = "TRANSACTION_MOVE_BOOKED" if moving else "TRANSACTION_TITLE_LOCKED"

  transaction = await _fetch(
    ctx, "id, description, original_description, currency, cash_account_id, journal_entry_id, invoice_id, supplier_invoice_id", transaction_id
  )
  if transaction is None:
    return _tx_not_found()

  # Editable only when neither booked nor confirmed-matched (all three checked for defense in depth). An unbooked
  # row has no fiscal period, so the period lock is satisfied implicitly.
  if transaction["journal_entry_id"] or transaction["invoice_id"] or transaction["supplier_invoice_id"]:
    return OperationOutcome(ok=False, code=locked_code)

  target: dict[str, Any] | None = None
  if moving:
    # Bulk-book (N>1) anchors through transaction_voucher_links without setting journal_entry_id.
    try:
      async with ctx.session.begin_nested():
        links = (
          await ctx.session.execute(
            text("SELECT transaction_id FROM transaction_voucher_links WHERE company_id = :c AND transaction_id = :id LIMIT 1"),
            {"c": ctx.company_id, "id": transaction_id},
          )
        ).all()
    except DBAPIError as e:
      return _failed(e)
    if links:
      return OperationOutcome(ok=False, code="TRANSACTION_MOVE_BOOKED")

    try:
      async with ctx.session.begin_nested():
        accounts = (
          (
            await ctx.session.execute(
              text(
                """SELECT id, ledger_account, currency, enabled, bank_connection_id, invoice_payee
                   FROM cash_accounts WHERE company_id = :c AND ledger_account = :l"""
              ),
              {"c": ctx.company_id, "l": data["account_number"]},
            )
          )
          .mappings()
          .all()
        )
    except DBAPIError as e:
      return _failed(e)
    if len(accounts) > 1:  # maybeSingle() on more than one row is an error
      return _failed(RuntimeError("JSON object requested, multiple (or no) rows returned"))
    if not accounts:
      return OperationOutcome(ok=False, code="TRANSACTION_MOVE_UNKNOWN_ACCOUNT")
    target = dict(accounts[0])

    # A cross-currency move would strand the row: every report scope pins the account currency.
    if (transaction["currency"] or "SEK").upper() != target["currency"].upper():
      return OperationOutcome(ok=False, code="TRANSACTION_MOVE_CURRENCY_MISMATCH")

  description = data.get("description")
  is_restore = retitling and transaction["original_description"] is not None and description == transaction["original_description"].strip()

  if dry_run:
    preview: dict[str, Any] = {"transaction_id": str(transaction["id"])}
    if retitling:
      preview["description"] = {"from": transaction["description"], "to": description, "restores_bank_original": is_restore}
    if target:
      preview["cash_account"] = {
        "from_cash_account_id": transaction["cash_account_id"],
        "to_cash_account_id": target["id"],
        "to_ledger_account": target["ledger_account"],
        # A disabled, unconnected target is turned back on first.
        "reenables_account": target["enabled"] is False and target["bank_connection_id"] is None,
      }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  # Before the move, so a failed re-enable moves nothing.
  if target:
    try:
      await reenable_if_unused(ctx.session, ctx.company_id, target)
    except Exception as e:
      return _failed(e)

  title_edited_at = None if is_restore else datetime.now(UTC)
  sets: list[str] = []
  params: dict[str, Any] = {"id": transaction_id, "c": ctx.company_id}
  if retitling:
    sets += ["description = :d", "title_edited_at = :t"]
    params |= {"d": description, "t": title_edited_at}
  if target:
    sets.append("cash_account_id = :ca")
    params["ca"] = target["id"]

  try:
    async with ctx.session.begin_nested():
      updated = (
        (
          await ctx.session.execute(
            text(
              f"UPDATE transactions SET {', '.join(sets)} WHERE id = :id AND company_id = :c "
              + "AND journal_entry_id IS NULL AND invoice_id IS NULL AND supplier_invoice_id IS NULL "
              + "RETURNING id, description, title_edited_at, cash_account_id"
            ),
            params,
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError as e:
    return _failed(e)
  # 0 rows updated: booked/matched between read and write.
  if updated is None:
    return OperationOutcome(ok=False, code=locked_code)

  # Behandlingshistorik (BFNAR 2013:2 kap 8). The description text is not logged: a bank label can carry PII.
  if retitling:
    ctx.log.info(
      "transaction title edited",
      transactionId=transaction_id,
      actor=str(ctx.user_id),
      restored=is_restore,
      previousLength=len(transaction["description"] or ""),
      newLength=len(description or ""),
    )
  if target:
    ctx.log.info(
      "transaction moved to another cash account",
      transactionId=transaction_id,
      actor=str(ctx.user_id),
      fromCashAccountId=str(transaction["cash_account_id"]) if transaction["cash_account_id"] else None,
      toCashAccountId=str(target["id"]),
      toLedgerAccount=target["ledger_account"],
    )

  return OperationOutcome(
    ok=True,
    data={
      "id": str(updated["id"]),
      "description": updated["description"],
      "title_edited_at": updated["title_edited_at"].isoformat().replace("+00:00", "Z") if updated["title_edited_at"] else None,
      "cash_account_id": str(updated["cash_account_id"]) if updated["cash_account_id"] else None,
    },
  )


# ---------------------------------------------------------------------------
# Refresh exchange rate
# ---------------------------------------------------------------------------


async def refresh_transaction_exchange_rate(ctx: OperationContext, transaction_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Fill in the SEK amount and Riksbanken rate of an unbooked foreign-currency transaction that lacks them. A SEK
  row, or one that already carries both, is answered unchanged. Success data `{transaction, refreshed}`."""
  transaction = await _fetch(ctx, "*", transaction_id)
  if transaction is None:
    return _tx_not_found()

  if transaction["currency"] == "SEK" or (transaction["amount_sek"] is not None and transaction["exchange_rate"] is not None):
    if dry_run:
      return OperationOutcome(ok=True, dry_run=True, preview={"transaction_id": str(transaction["id"]), "needs_rate": False})
    return OperationOutcome(ok=True, data={"transaction": transaction, "refreshed": False})

  if transaction["journal_entry_id"]:
    return OperationOutcome(ok=False, code="TX_EXCHANGE_RATE_BOOKED")

  tx_date = transaction["date"].isoformat()
  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={"transaction_id": str(transaction["id"]), "needs_rate": True, "currency": transaction["currency"], "rate_date": tx_date, "source": "Riksbanken"},
    )

  rate = await fetch_exchange_rate(transaction["currency"], tx_date, ctx.session)
  if not rate:
    return OperationOutcome(ok=False, code="TX_EXCHANGE_RATE_UNAVAILABLE", details={"currency": transaction["currency"], "date": tx_date})

  try:
    async with ctx.session.begin_nested():
      updated = (
        (
          await ctx.session.execute(
            text(
              """UPDATE transactions SET amount_sek = :sek, exchange_rate = :rate, exchange_rate_date = CAST(:rd AS date)
                 WHERE id = :id AND company_id = :c AND journal_entry_id IS NULL RETURNING *"""
            ),
            {
              "sek": round_ore(to_double(transaction["amount"]) * to_double(rate["rate"])),
              "rate": rate["rate"],
              "rd": rate["date"],
              "id": transaction_id,
              "c": ctx.company_id,
            },
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError as e:
    return _failed(e)
  if updated is None:
    return OperationOutcome(ok=False, code="TX_EXCHANGE_RATE_BOOKED")
  return OperationOutcome(ok=True, data={"transaction": dict(updated), "refreshed": True})
