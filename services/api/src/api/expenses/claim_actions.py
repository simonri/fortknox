"""What a user can do with expense claims (utlägg), as one implementation behind every door: port of
src/lib/expenses/expense-claim-actions.ts (match_expense_payout is also banking's POST
/transactions/{id}/match-expense-payout).

- register: the claim row AND its verifikat (cost + ingående moms against the person's liability account), with the
  receipt and inbox item settled;
- delete: never deletes a verifikat (BFL 5 kap 5 §): a registered claim's verifikat is reversed with a storno entry and
  the register row goes; a paid claim is refused, as is one on a payslip that has left draft;
- payout: the company pays the person back (liability -> 19xx) through create_expense_payout_batch;
- match a bank outflow to the claims it repays: the same RPC, with the transfer's date and cash account.

A dry run reads, checks and answers a preview; it writes nothing (it is also the MCP staging preview).
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.service import find_unresolvable_accounts
from api.agent import service as agent
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import AccountsNotInChartError, BookingReviewRequiredError
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.common.js_regex import js_re
from api.documents.inbox_item_claim import read_inbox_item_booking_state
from api.documents.repository import RpcError
from api.expenses import claims_service
from api.expenses.claims_service import Failure
from api.invoices.service import OperationOutcome
from api.money import round_ore, sum_ore, to_double
from api.public_v1 import service as v1
from api.salary import expense_claim_payout_state as payout_state
from api.salary import service as salary
from api.transactions.inbox_underlag import propagate_underlag_for_booked_transaction
from api.transactions.is_booked import bank_row_refusal_code, decide_bank_row_rebooking

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))
_CASH_ACCOUNT = js_re(r"^19\d{2}$")

_PUBLIC_COLUMNS = (
  "id, employee_id, claimant_name, description, expense_date, amount_sek, vat_sek, currency, amount_in_currency, exchange_rate, expense_account,"
  + " liability_account, document_id, status, journal_entry_id, payout_batch_id, created_at"
)


@dataclass(frozen=True, slots=True)
class ExpenseOperationContext:
  """lib/operations/types.ts OperationContext."""

  session: AsyncSession
  company_id: UUID | str
  user_id: UUID | str
  log: Any


def _failed(error: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


def _num(value: Any) -> float | int:
  """A double as JSON writes it."""
  f = to_double(value)
  return int(f) if f == int(f) and abs(f) < 2**53 else f


def to_public_claim(row: dict[str, Any]) -> dict[str, Any]:
  """The public shape of a claim: qualified ids, SEK amounts as numbers."""
  return {
    "expense_claim_id": str(row["id"]),
    "employee_id": row.get("employee_id"),
    "claimant_name": row.get("claimant_name") or "",
    "description": row.get("description") or "",
    "expense_date": row.get("expense_date") or "",
    "amount_sek": _num(round_ore(to_double(row.get("amount_sek") or 0))),
    "vat_sek": _num(round_ore(to_double(row.get("vat_sek") or 0))),
    "currency": row.get("currency") or "SEK",
    "amount_in_currency": None if row.get("amount_in_currency") is None else _num(row["amount_in_currency"]),
    "exchange_rate": None if row.get("exchange_rate") is None else _num(row["exchange_rate"]),
    "expense_account": row.get("expense_account") or "",
    "liability_account": row.get("liability_account") or "",
    "document_id": row.get("document_id"),
    "status": "paid" if row.get("status") == "paid" else "registered",
    "journal_entry_id": row.get("journal_entry_id"),
    "payout_batch_id": row.get("payout_batch_id"),
    # The salary run that repays the claim, while it is registered and on a payslip.
    "salary_run_id": (row.get("salary_run") or {}).get("salary_run_id"),
    "created_at": row.get("created_at") or "",
  }


async def list_expense_claims_page(ctx: ExpenseOperationContext, filters: dict[str, Any]) -> OperationOutcome:
  """One page of claims, newest registration first, keyset on (created_at, id) descending. A cursor that does not
  decode starts over (v1 convention)."""
  limit = int(filters.get("limit") or 50)
  decoded = v1.decode_default_cursor(filters.get("cursor"))
  where = ["company_id = CAST(:c AS uuid)"]
  params: dict[str, Any] = {"c": str(ctx.company_id), "limit": limit + 1}
  if filters.get("status"):
    where.append("status = :status")
    params["status"] = filters["status"]
  if filters.get("employee_id"):
    where.append("employee_id = CAST(:e AS uuid)")
    params["e"] = str(filters["employee_id"])
  if decoded:
    where.append("(created_at < CAST(:ts AS timestamptz) OR (created_at = CAST(:ts AS timestamptz) AND id < CAST(:cid AS uuid)))")
    params["ts"], params["cid"] = decoded["ts"], decoded["id"]
  try:
    async with ctx.session.begin_nested():
      rows = [
        pg_row(r)
        for r in (
          await ctx.session.execute(
            text(f"SELECT {_PUBLIC_COLUMNS} FROM expense_claims WHERE {' AND '.join(where)} ORDER BY created_at DESC, id DESC LIMIT :limit"), params
          )
        ).mappings()
      ]
  except DBAPIError as error:
    return _failed(error)
  page = rows[:limit]
  last = page[-1] if page else None
  try:
    claims = await payout_state.with_expense_claim_payout_state(ctx.session, ctx.company_id, page)
  except Exception as error:
    return _failed(error)
  return OperationOutcome(
    ok=True,
    data={
      "expense_claims": [to_public_claim(c) for c in claims],
      "next_cursor": v1.encode_default_cursor(last) if len(rows) > limit and last else None,
    },
  )


async def get_expense_claim(ctx: ExpenseOperationContext, claim_id: str) -> OperationOutcome:
  try:
    async with ctx.session.begin_nested():
      row = (
        (
          await ctx.session.execute(
            text(f"SELECT {_PUBLIC_COLUMNS} FROM expense_claims WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
            {"id": claim_id, "c": str(ctx.company_id)},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as error:
    return _failed(error)
  if row is None:
    return OperationOutcome(ok=False, code="EXPENSE_CLAIM_NOT_FOUND")
  try:
    [claim] = await payout_state.with_expense_claim_payout_state(ctx.session, ctx.company_id, [pg_row(row)])
  except Exception as error:
    return _failed(error)
  return OperationOutcome(ok=True, data=to_public_claim(claim))


# ── Register ───────────────────────────────────────────────────────────────────────────────────────────────────────

_REGISTER_CODES = {
  "EMPLOYEE_NOT_FOUND": "EMPLOYEE_NOT_FOUND",
  "CLAIMANT_REQUIRED": "EXPENSE_CLAIM_CLAIMANT_REQUIRED",
  "RATE_UNAVAILABLE": "EXPENSE_CLAIM_RATE_UNAVAILABLE",
  "VAT_EXCEEDS_AMOUNT": "EXPENSE_CLAIM_VAT_EXCEEDS_AMOUNT",
  "INVALID_LINES": "EXPENSE_CLAIM_INVALID_LINES",
  "FISCAL_PERIOD_NOT_FOUND": "EXPENSE_CLAIM_NO_FISCAL_PERIOD",
  "CLAIM_INSERT_FAILED": "EXPENSE_CLAIM_SAVE_FAILED",
  "COMPANY_NOT_FOUND": "COMPANY_NOT_FOUND",
  "LINK_WRITE_FAILED": "EXPENSE_CLAIM_LINK_FAILED",
  "INBOX_ITEM_NOT_FOUND": "EXPENSE_CLAIM_INBOX_ITEM_NOT_FOUND",
  "INBOX_ITEM_BOOKED": "INBOX_ITEM_ALREADY_BOOKED",
  "INBOX_ITEM_PAIR_BOOKED": "INBOX_ITEM_PAIR_ALREADY_BOOKED",
}


def _register_failure(ctx: ExpenseOperationContext, failure: Failure) -> OperationOutcome:
  code = _REGISTER_CODES.get(failure.code, "EXPENSE_CLAIM_SAVE_FAILED")
  if code in ("EXPENSE_CLAIM_SAVE_FAILED", "EXPENSE_CLAIM_LINK_FAILED"):
    ctx.log.error("expense claim registration failed", error=failure.detail or failure.code)
  details = {"reason": failure.detail} if failure.code == "INVALID_LINES" and failure.detail else None
  # The pair guard's sentence names the verifikat the other half is on.
  message_sv = failure.detail if failure.code == "INBOX_ITEM_PAIR_BOOKED" and failure.detail else None
  return OperationOutcome(ok=False, code=code, details=details, message_sv=message_sv)


async def _period_lock_failure(session: AsyncSession, company_id: Any, date: str) -> OperationOutcome | None:
  """The period lock (company lock date, locked or closed year) as PERIOD_LOCKED before anything is written. The DB
  triggers stay the authority; this turns their exception into a readable refusal."""
  verdict = await v1.check_period_lock(session, company_id, date)
  if not verdict.get("locked"):
    return None
  return OperationOutcome(
    ok=False, code="PERIOD_LOCKED", details={"date": date, "reason": verdict.get("reason"), "fiscal_period_id": verdict.get("fiscal_period_id")}
  )


async def _check_underlag(ctx: ExpenseOperationContext, input_: dict[str, Any]) -> OperationOutcome | str | None:
  """The receipt and the inbox item must be the company's own (the v1 and MCP doors ran without RLS). A refusal, or the
  inbox item's own document (None without one), which the registration attaches as the receipt."""
  document_id = input_.get("document_id")
  if document_id:
    try:
      async with ctx.session.begin_nested():
        found = (
          await ctx.session.execute(
            text("SELECT id FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
            {"id": str(document_id), "c": str(ctx.company_id)},
          )
        ).first()
    except DBAPIError as error:
      return _failed(error)
    if found is None:
      return OperationOutcome(ok=False, code="EXPENSE_CLAIM_DOCUMENT_NOT_FOUND", details={"document_id": str(document_id)})
  if not input_.get("inbox_item_id"):
    return None
  inbox_item_id = str(input_["inbox_item_id"])
  # Same answer the registration gives before it posts, so a dry run (the staged preview) refuses an underlag that is
  # already booked (accounted#14).
  booking = await read_inbox_item_booking_state(ctx.session, ctx.company_id, inbox_item_id)
  if booking["state"] == "error":
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=RpcError(booking["error"].get("message") or "", booking["error"].get("code") or ""))
  if booking["state"] == "missing":
    return OperationOutcome(ok=False, code="EXPENSE_CLAIM_INBOX_ITEM_NOT_FOUND", details={"inbox_item_id": inbox_item_id})
  if booking["state"] == "booked":
    held_by = {key: booking[key] for key in ("journal_entry_id", "supplier_invoice_id") if booking.get(key)}
    return OperationOutcome(ok=False, code="INBOX_ITEM_ALREADY_BOOKED", details={"inbox_item_id": inbox_item_id, **held_by})
  # The other half of this purchase is booked already: an utlägg of it books the purchase twice.
  pair_booked = await agent.refuse_when_pair_booked(ctx.session, ctx.company_id, inbox_item_id)
  if pair_booked:
    return OperationOutcome(ok=False, code=pair_booked["code"], details=pair_booked["details"], message_sv=pair_booked["message_sv"])
  return booking.get("document_id")


async def create_expense_claim(ctx: ExpenseOperationContext, input_: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Register a claim and post its verifikat; on success the claim row as stored (the dashboard reads it raw)."""
  try:
    locked = await _period_lock_failure(ctx.session, ctx.company_id, str(input_["expense_date"]))
    if locked is not None:
      return locked
    inbox_document_id = await _check_underlag(ctx, input_)
    if isinstance(inbox_document_id, OperationOutcome):
      return inbox_document_id

    if dry_run:
      planned = await claims_service.plan_expense_claim(ctx.session, ctx.company_id, input_, dry_run=True)
      if isinstance(planned, Failure):
        return _register_failure(ctx, planned)
      balance = line_balance(planned.lines)
      if not balance.balanced:
        return OperationOutcome(ok=False, code="EXPENSE_CLAIM_INVALID_LINES", details={"reason": "unbalanced"})
      # The engine resolves the lines' accounts only when the commit posts; the same read-only verdict here, answered with
      # the error the commit would answer, so a dry run that passes is a commit that posts (crm#1536).
      unresolvable = await find_unresolvable_accounts(ctx.session, ctx.company_id, [line["account_number"] for line in planned.lines])
      if unresolvable:
        return OperationOutcome(ok=False, code="ACCOUNTS_NOT_IN_CHART", error=AccountsNotInChartError(unresolvable))
      currency = input_.get("currency") or "SEK"
      document_id = claims_service.claim_receipt_document_id(input_, inbox_document_id)
      return OperationOutcome(
        ok=True,
        dry_run=True,
        preview={
          "claimant_name": planned.claimant_name,
          "employee_id": planned.employee_id,
          "expense_account": input_["expense_account"],
          "liability_account": planned.liability_account,
          "expense_date": str(input_["expense_date"]),
          "fiscal_period_id": planned.fiscal_period_id,
          "amount_sek": _num(planned.amount_sek),
          "vat_sek": _num(planned.vat_sek),
          "currency": currency,
          "exchange_rate": None if currency == "SEK" else planned.rate,
          # The receipt the registration attaches: the inbox item's own document, when it has one.
          "document_id": str(document_id) if document_id else None,
          "inbox_item_id": str(input_["inbox_item_id"]) if input_.get("inbox_item_id") else None,
          "verifikat": {
            "description": planned.entry_description,
            "lines": [
              {
                "account_number": line["account_number"],
                "debit_amount": _num(line["debit_amount"]),
                "credit_amount": _num(line["credit_amount"]),
                **({"dimensions": line["dimensions"]} if line.get("dimensions") else {}),
              }
              for line in planned.lines
            ],
            "total_debit": _num(balance.total_debit),
            "total_credit": _num(balance.total_credit),
          },
        },
      )

    result = await claims_service.register_expense_claim(ctx.session, ctx.company_id, ctx.user_id, input_)
    if isinstance(result, Failure):
      return _register_failure(ctx, result)
    return OperationOutcome(ok=True, data=result, created=True)
  except BookingReviewRequiredError:
    return OperationOutcome(ok=False, code="BOOKING_REVIEW_REQUIRED")
  except Exception as err:
    ctx.log.error("failed to register expense claim", error=str(err))  # noqa: TRY400
    return _failed(err)


# ── Delete ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_DELETE_CODES = {
  "NOT_FOUND": "EXPENSE_CLAIM_NOT_FOUND",
  "ALREADY_PAID": "EXPENSE_CLAIM_ALREADY_PAID",
  "ON_PAYSLIP": "EXPENSE_CLAIM_ON_PAYSLIP",
  "DELETE_FAILED": "EXPENSE_CLAIM_DELETE_FAILED",
}


async def _preview_deletion(ctx: ExpenseOperationContext, claim_id: str) -> OperationOutcome:
  """Read-only mirror of delete_expense_claim's decisions."""
  session, company = ctx.session, str(ctx.company_id)
  try:
    async with session.begin_nested():
      claim = (
        (
          await session.execute(
            text(
              "SELECT id, status, journal_entry_id, claimant_name, amount_sek FROM expense_claims"
              + " WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"
            ),
            {"id": claim_id, "c": company},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as error:
    return _failed(error)
  if claim is None:
    return OperationOutcome(ok=False, code="EXPENSE_CLAIM_NOT_FOUND")
  if claim["status"] == "paid":
    return OperationOutcome(ok=False, code="EXPENSE_CLAIM_ALREADY_PAID")

  payslip = await salary.find_payslip_line_for_claim(session, company, claim_id)
  if payslip and payslip["run_status"] != "draft":
    return OperationOutcome(
      ok=False, code="EXPENSE_CLAIM_ON_PAYSLIP", details={"salary_run_id": payslip["salary_run_id"], "salary_run_status": payslip["run_status"]}
    )

  entry_id = str(claim["journal_entry_id"]) if claim["journal_entry_id"] is not None else None
  if entry_id is None:
    sourced = (
      await session.execute(
        text("SELECT id FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND source_type = 'expense_claim' AND source_id = CAST(:id AS uuid)"),
        {"c": company, "id": claim_id},
      )
    ).scalar_one_or_none()
    entry_id = str(sourced) if sourced is not None else None
  entry_status = None
  if entry_id:
    entry_status = (
      await session.execute(
        text("SELECT status FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), {"id": entry_id, "c": company}
      )
    ).scalar_one_or_none()

  return OperationOutcome(
    ok=True,
    dry_run=True,
    preview={
      "expense_claim_id": claim_id,
      "claimant_name": claim["claimant_name"],
      "amount_sek": _num(round_ore(to_double(claim["amount_sek"] or 0))),
      "journal_entry_id": entry_id,
      # 'storno': reversed by a new verifikat, never deleted; 'reuse_reversal': an earlier attempt posted the storno;
      # 'row_only': the verifikat no longer exists, only the register row goes.
      "action": "row_only" if not entry_id else ("reuse_reversal" if entry_status == "reversed" else "storno"),
      "removes_draft_payslip_line": payslip["line_id"] if payslip else None,
    },
  )


async def remove_expense_claim(ctx: ExpenseOperationContext, claim_id: str, *, dry_run: bool = False) -> OperationOutcome:
  try:
    if dry_run:
      return await _preview_deletion(ctx, claim_id)
    result = await claims_service.delete_expense_claim(ctx.session, ctx.company_id, ctx.user_id, claim_id)
    if isinstance(result, Failure):
      code = _DELETE_CODES.get(result.code, "EXPENSE_CLAIM_DELETE_FAILED")
      if code == "EXPENSE_CLAIM_DELETE_FAILED":
        ctx.log.error("expense claim delete failed", error=result.detail or result.code)
      return OperationOutcome(ok=False, code=code)
    return OperationOutcome(ok=True, data={"deleted": True, "expense_claim_id": claim_id, "reversal_entry_id": result["reversal_entry_id"]})
  except Exception as err:
    ctx.log.error("failed to delete expense claim", error=str(err))  # noqa: TRY400
    return _failed(err)


# ── Payout ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_PAYOUT_CODES = {
  "NO_CLAIMS": "EXPENSE_PAYOUT_NO_CLAIMS",
  "CLAIMS_NOT_FOUND": "EXPENSE_PAYOUT_CLAIMS_NOT_FOUND",
  "ALREADY_PAID": "EXPENSE_PAYOUT_ALREADY_PAID",
  "MIXED_CLAIMANTS": "EXPENSE_PAYOUT_MIXED_CLAIMANTS",
  "MIXED_LIABILITY": "EXPENSE_PAYOUT_MIXED_LIABILITY",
  "FISCAL_PERIOD_NOT_FOUND": "EXPENSE_PAYOUT_NO_FISCAL_PERIOD",
  "PERIOD_LOCKED": "PERIOD_LOCKED",
  "ACCOUNT_NOT_IN_CHART": "EXPENSE_PAYOUT_ACCOUNT_NOT_IN_CHART",
  "INVALID_CASH_ACCOUNT": "EXPENSE_PAYOUT_INVALID_CASH_ACCOUNT",
  "FORBIDDEN": "FORBIDDEN",
  "TX_NOT_FOUND": "TX_CATEGORIZE_TX_NOT_FOUND",
  "TX_ALREADY_BOOKED": "EXPENSE_PAYOUT_MATCH_TX_ALREADY_LINKED",
  "TX_CURRENCY": "EXPENSE_PAYOUT_MATCH_CURRENCY",
  "TX_AMOUNT_MISMATCH": "EXPENSE_PAYOUT_MATCH_AMOUNT",
  "ON_PAYSLIP": "EXPENSE_PAYOUT_ON_PAYSLIP",
  "BATCH_INSERT_FAILED": "EXPENSE_PAYOUT_FAILED",
}


async def _preview_payout(ctx: ExpenseOperationContext, input_: dict[str, Any], transaction: dict[str, Any] | None) -> OperationOutcome:
  """Read-only mirror of create_expense_payout_batch's checks, in its order."""
  session, company = ctx.session, str(ctx.company_id)
  claim_ids = list(dict.fromkeys(str(i) for i in input_["claim_ids"]))
  if not claim_ids:
    return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_NO_CLAIMS")
  if _CASH_ACCOUNT.search(input_["cash_account"]) is None:
    return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_INVALID_CASH_ACCOUNT", details={"cash_account": input_["cash_account"]})

  try:
    async with session.begin_nested():
      claims = [
        dict(r)
        for r in (
          await session.execute(
            text(
              "SELECT id::text AS id, status, employee_id::text AS employee_id, claimant_name, liability_account, amount_sek"
              + " FROM expense_claims WHERE company_id = CAST(:c AS uuid) AND id = ANY(:ids)"
            ).bindparams(_IDS),
            {"c": company, "ids": claim_ids},
          )
        ).mappings()
      ]
  except DBAPIError as error:
    return _failed(error)

  not_open = next((c for c in claims if c["status"] != "registered"), None)
  if not_open is not None:
    return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_ALREADY_PAID", details={"claim_id": not_open["id"]})
  payslip_lines = await payout_state.read_payslip_lines_for_claims(session, company, claim_ids)
  on_payslip = next((id_ for id_ in claim_ids if id_ in payslip_lines), None)
  if on_payslip is not None:
    run = payslip_lines[on_payslip]["salary_run"]
    run_details = {"salary_run_id": run["salary_run_id"], "salary_run_status": run["status"]} if run else {}
    return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_ON_PAYSLIP", details={"claim_id": on_payslip, **run_details})

  def claimant_key(c: dict[str, Any]) -> str:
    return c["employee_id"] if c["employee_id"] is not None else f"name:{(c['claimant_name'] or '').strip().lower()}"

  first = claims[0] if claims else None
  if first is not None:
    if any(claimant_key(c) != claimant_key(first) for c in claims):
      return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_MIXED_CLAIMANTS")
    if any(c["liability_account"] != first["liability_account"] for c in claims):
      return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_MIXED_LIABILITY")
  if first is None or len(claims) != len(claim_ids):
    return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_CLAIMS_NOT_FOUND")

  total = sum_ore(to_double(c["amount_sek"]) for c in claims)
  if transaction is not None:
    amount = to_double(transaction["amount"])
    if amount >= 0 or round_ore(-amount) != total:
      return OperationOutcome(
        ok=False, code="EXPENSE_PAYOUT_MATCH_AMOUNT", details={"transaction_amount": _num(transaction["amount"]), "claims_total": _num(total)}
      )

  verdict = await v1.check_period_lock(session, company, str(input_["payout_date"]))
  if verdict.get("reason") == "no_fiscal_period":
    return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_NO_FISCAL_PERIOD")
  if verdict.get("locked"):
    return OperationOutcome(
      ok=False,
      code="PERIOD_LOCKED",
      details={"date": str(input_["payout_date"]), "reason": verdict.get("reason"), "fiscal_period_id": verdict.get("fiscal_period_id")},
    )

  debit_account = "2013" if first["liability_account"] == "2018" else first["liability_account"]
  for account in (input_["cash_account"], debit_account):
    row = (
      (
        await session.execute(
          text("SELECT account_number, is_active FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = :a"),
          {"c": company, "a": account},
        )
      )
      .mappings()
      .first()
    )
    if row is None or row["is_active"] is False:
      return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_ACCOUNT_NOT_IN_CHART", details={"account": account})

  description = f"Utbetalning utlägg: {first['claimant_name']} ({len(claim_ids)} st)"
  preview: dict[str, Any] = {
    "claimant_name": first["claimant_name"],
    "employee_id": first["employee_id"],
    "claim_count": len(claim_ids),
    "total_sek": _num(total),
    "payout_date": str(input_["payout_date"]),
    "fiscal_period_id": verdict.get("fiscal_period_id"),
  }
  if transaction is not None:
    preview["transaction_id"] = transaction["transaction_id"]
  preview["verifikat"] = {
    "description": description,
    "lines": [
      {"account_number": debit_account, "debit_amount": _num(total), "credit_amount": 0},
      {"account_number": input_["cash_account"], "debit_amount": 0, "credit_amount": _num(total)},
    ],
  }
  return OperationOutcome(ok=True, dry_run=True, preview=preview)


def _payout_failure(ctx: ExpenseOperationContext, result: Failure) -> OperationOutcome:
  # An RPC exception (a period-lock or lock-date trigger) keeps its own error, so the doors classify it.
  if result.code == "BATCH_INSERT_FAILED" and result.error is not None:
    return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_FAILED", error=result.error)
  code = _PAYOUT_CODES.get(result.code, "EXPENSE_PAYOUT_FAILED")
  if code == "EXPENSE_PAYOUT_FAILED":
    ctx.log.error("expense payout failed", error=result.detail or result.code)
  return OperationOutcome(ok=False, code=code)


def _payout_data(result: dict[str, Any]) -> dict[str, Any]:
  return {**result, "total_sek": _num(result["total_sek"])}


async def record_expense_payout(ctx: ExpenseOperationContext, input_: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """The company pays one person back for N of their registered claims."""
  try:
    if dry_run:
      return await _preview_payout(ctx, input_, None)
    result = await claims_service.create_payout_batch(ctx.session, ctx.company_id, ctx.user_id, input_)
    if isinstance(result, Failure):
      return _payout_failure(ctx, result)
    return OperationOutcome(ok=True, data=_payout_data(result), created=True)
  except Exception as err:
    ctx.log.error("failed to create expense payout", error=str(err))  # noqa: TRY400
    return _failed(err)


# ── Match a bank outflow ───────────────────────────────────────────────────────────────────────────────────────────


async def match_expense_payout(ctx: Any, input_: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Book an outgoing bank row as the repayment of one person's claims (Debit the liability, 2013 for an EF owner's
  2018; Credit the transaction's own 19xx). The amount, date and bank account come from the row, and the row is linked
  inside the same RPC transaction. The claims' total must equal the transfer to the öre."""
  session, company = ctx.session, str(ctx.company_id)
  tx_log = ctx.log.bind(transactionId=input_["transaction_id"], claimCount=len(input_["claim_ids"]))
  try:
    # transaction_voucher_links ride along: a row bulk-booked into a samlingsverifikat has journal_entry_id NULL.
    try:
      async with session.begin_nested():
        transaction = (
          (
            await session.execute(
              text("""
                SELECT t.id::text AS id, t.date, t.amount, t.currency, t.journal_entry_id::text AS journal_entry_id, t.reconciliation_method, t.is_ignored,
                       t.cash_account_id,
                       COALESCE((SELECT json_agg(json_build_object('journal_entry_id', l.journal_entry_id, 'role', l.role))
                                   FROM transaction_voucher_links l WHERE l.transaction_id = t.id), '[]'::json) AS transaction_voucher_links
                  FROM transactions t WHERE t.id = CAST(:id AS uuid) AND t.company_id = CAST(:c AS uuid)
              """),
              {"id": input_["transaction_id"], "c": company},
            )
          )
          .mappings()
          .first()
        )
    except DBAPIError:
      transaction = None
    if transaction is None:
      return OperationOutcome(ok=False, code="TX_CATEGORIZE_TX_NOT_FOUND")
    amount = to_double(transaction["amount"])
    if not amount < 0:
      return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_MATCH_NOT_EXPENSE", details={"amount": _num(transaction["amount"])})
    if (transaction["currency"] or "SEK").upper() != "SEK":
      return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_MATCH_CURRENCY", details={"currency": transaction["currency"]})
    # The gate every booking door asks: a posted pointer or bank_line link refuses, a pointer left behind by a storno does
    # not (issue #988), and an ignored row is refused. The RPC re-checks under its lock.
    rebooking = await decide_bank_row_rebooking(session, company, transaction, replace=False)
    if rebooking["outcome"] == "refuse":
      return OperationOutcome(
        ok=False,
        code=bank_row_refusal_code(rebooking, "EXPENSE_PAYOUT_MATCH_TX_ALREADY_LINKED"),
        details={"existingJournalEntryId": rebooking["journalEntryId"]},
      )

    # Credit the cash account THIS transaction belongs to, never a company-wide default.
    cash_account = await resolve_settlement_account(session, company, transaction["cash_account_id"], tx_log)
    payout = {"claim_ids": input_["claim_ids"], "payout_date": transaction["date"].isoformat(), "cash_account": cash_account}

    if dry_run:
      return await _preview_payout(ctx, payout, {"transaction_id": transaction["id"], "amount": transaction["amount"]})

    result = await claims_service.create_payout_batch(session, company, ctx.user_id, {**payout, "transaction_id": input_["transaction_id"]})
    if isinstance(result, Failure):
      if result.code == "TX_AMOUNT_MISMATCH":
        return OperationOutcome(ok=False, code="EXPENSE_PAYOUT_MATCH_AMOUNT", details={"amount": _num(transaction["amount"])})
      return _payout_failure(ctx, result)
    # The bank row's own underlag, as on every booking of a row (BFL 5 kap 6-7 §). Never raises, the payout stands either way.
    await propagate_underlag_for_booked_transaction(session, company, input_["transaction_id"], result["journal_entry_id"])
    tx_log.info(
      "expense payout matched from bank transaction",
      userId=str(ctx.user_id),
      journalEntryId=result["journal_entry_id"],
      batchId=result["batch_id"],
      totalSek=_num(result["total_sek"]),
    )
    return OperationOutcome(ok=True, data={**_payout_data(result), "transaction_id": input_["transaction_id"]})
  except Exception as err:
    tx_log.error("failed to match expense payout", error=str(err))
    return _failed(err)
