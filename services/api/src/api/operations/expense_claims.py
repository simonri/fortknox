# ruff: noqa: E501 (the operations' prose, verbatim)
"""Expense claim (utlägg) operations (port of src/lib/operations/expense-claims.ts): an owner or employee paid a business cost privately
and the company owes them. List and read the register, register a claim (which posts its verifikat), delete one (storno, never a deleted
verifikat), pay a person back, and book a bank outflow as that repayment. The rules live in api.expenses.claim_actions and
claims_service."""

from dataclasses import replace
from typing import Annotated, Literal

from pydantic import Field

from api.common.api_schemas.banking import MatchExpensePayoutSchema
from api.common.api_schemas.tail import CreateExpenseClaimSchema, CreateExpensePayoutSchema
from api.common.zod import OMIT, ZCoerceInt, ZInt, ZNumber, ZodModel, ZString, ZTrue, gte, lte, uuid
from api.expenses.claim_actions import (
  ExpenseOperationContext,
  create_expense_claim,
  get_expense_claim,
  list_expense_claims_page,
  match_expense_payout,
  record_expense_payout,
  remove_expense_claim,
  to_public_claim,
)
from api.operations.types import (
  Fields,
  Operation,
  OperationContext,
  OperationDocs,
  OperationHttpBinding,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  fixed_title,
)

type _Uuid = Annotated[ZString, uuid()]


# ── Inputs ───────────────────────────────────────────────────────────────────────────────────────────────────


class ListExpenseClaimsInput(ZodModel):
  status: Literal["registered", "paid"] = Field(default=OMIT, description="registered = still owed, paid = repaid.")
  employee_id: _Uuid = Field(default=OMIT, description="Only this employee's claims.")
  cursor: ZString = Field(default=OMIT, description="next_cursor from the previous page. Omit for the first page.")
  limit: Annotated[ZCoerceInt, gte(1), lte(100)] = Field(default=OMIT, description="Page size, 1-100 (default 50).")


class ExpenseClaimInput(ZodModel):
  expense_claim_id: _Uuid = Field(description="The expense claim id (expense_claim_id from the list).")


class MatchPayoutInput(MatchExpensePayoutSchema):
  transaction_id: _Uuid = Field(description="The bank transaction (transaction_id), an unbooked SEK outflow.")


# ── Answers ──────────────────────────────────────────────────────────────────────────────────────────────────


class ExpenseClaimOutput(ZodModel):
  expense_claim_id: _Uuid
  employee_id: _Uuid | None = Field(description="The employee owed, or null for the owner (or a förening member).")
  claimant_name: ZString
  description: ZString
  expense_date: ZString
  amount_sek: ZNumber = Field(description="Gross amount incl. VAT in SEK: what the company owes the person.")
  vat_sek: ZNumber = Field(description="Deductible ingående moms booked on 2641, in SEK.")
  currency: ZString = Field(description="The receipt currency; amounts are booked in SEK.")
  amount_in_currency: ZNumber | None
  exchange_rate: ZNumber | None
  expense_account: ZString = Field(description="BAS cost account (class 4-8), as a string.")
  liability_account: ZString = Field(description="Who is owed: 2893 AB owner, 2018 EF owner (egen insättning), 2890 förening member, 2820 employee.")
  document_id: _Uuid | None
  status: Literal["registered", "paid"]
  journal_entry_id: _Uuid | None = Field(description="The verifikat that booked the claim.")
  payout_batch_id: _Uuid | None = Field(description="The payout that repaid it, once paid.")
  salary_run_id: _Uuid | None = Field(
    description="The salary run whose payslip repays the claim, while its status is registered: it is paid with that salary, and a separate payout is refused. null: a registered claim still waits for a payout."
  )
  created_at: ZString


class ExpenseClaimsOutput(ZodModel):
  expense_claims: list[ExpenseClaimOutput]
  next_cursor: ZString | None


class DeletedExpenseClaimOutput(ZodModel):
  deleted: ZTrue
  expense_claim_id: _Uuid
  reversal_entry_id: _Uuid | None = Field(description="The storno verifikat, or null when no verifikat remained.")


class PayoutOutput(ZodModel):
  batch_id: _Uuid
  journal_entry_id: _Uuid
  voucher_number: ZInt | None
  total_sek: ZNumber
  claim_count: ZInt


class MatchedPayoutOutput(PayoutOutput):
  transaction_id: _Uuid


# ── Runs ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _context(ctx: OperationContext) -> ExpenseOperationContext:
  return ExpenseOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, log=ctx.log)


async def _list(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await list_expense_claims_page(_context(ctx), input_)


async def _get(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await get_expense_claim(_context(ctx), input_["expense_claim_id"])


async def _create(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await create_expense_claim(_context(ctx), input_, dry_run=dry_run)
  return replace(outcome, data=to_public_claim(outcome.data)) if outcome.ok and not outcome.dry_run else outcome


async def _delete(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await remove_expense_claim(_context(ctx), input_["expense_claim_id"], dry_run=dry_run)


async def _record_payout(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await record_expense_payout(_context(ctx), input_, dry_run=dry_run)


async def _match_payout(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await match_expense_payout(_context(ctx), input_, dry_run=dry_run)


# ── What a staged call says ──────────────────────────────────────────────────────────────────────────────────


def _create_title(input_: Fields, _preview: Fields | None = None) -> str:
  return f"Utlägg: {input_['description']}"


def _record_payout_title(input_: Fields, _preview: Fields | None = None) -> str:
  claim_ids = input_.get("claim_ids")
  return f"Utbetalning av {len(claim_ids) if isinstance(claim_ids, list) else 0} utlägg"


_META = {"request_id": "req_…", "api_version": "2026-05-12"}
_CLAIM_EXAMPLE: Fields = {
  "amount_in_currency": None,
  "amount_sek": 500,
  "claimant_name": "Anna Svensson",
  "created_at": "2026-09-01T09:12:00Z",
  "currency": "SEK",
  "description": "USB-hubb",
  "document_id": None,
  "employee_id": None,
  "exchange_rate": None,
  "expense_account": "5410",
  "expense_claim_id": "5a0a…",
  "expense_date": "2026-09-01",
  "journal_entry_id": "9c1e…",
  "liability_account": "2893",
  "payout_batch_id": None,
  "salary_run_id": None,
  "status": "registered",
  "vat_sek": 100,
}

EXPENSE_CLAIMS_LIST = Operation(
  id="expense-claims.list",
  kind="read",
  scope="suppliers:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List expense claims (utlägg): what the company owes owners and employees for private purchases.",
    description="Returns the utlägg register newest first: each claim's claimant, SEK amount, VAT, cost and liability account, status (registered = still owed, paid = repaid), the salary run that repays it when it is on a payslip (salary_run_id) and the verifikat that booked it. Filter by status or employee_id. Cursor pagination: pass next_cursor back as cursor; next_cursor is null on the last page.",
    use_when="You need the open claims before paying someone back or matching a bank transfer, or you are reconciling 2893/2820/2890 against who is owed what.",
    do_not_use_for="Supplier invoices (GET /supplier-invoices) or salary (the payroll endpoints).",
    pitfalls=(
      "A registered claim waits for a payout only while salary_run_id is null. One put on a payslip stays registered until the salary run is booked, with salary_run_id naming the run: it is paid with that salary, so never pay it out or match a bank transfer to it (409 EXPENSE_PAYOUT_ON_PAYSLIP).",
      "amount_sek is gross incl. VAT: the amount owed, not the cost.",
      "A claim on 2018 (enskild firma owner) is an egen insättning, not a debt; it is listed but is not normally paid back.",
      "The page is in data.expense_claims with data.next_cursor; a cursor that no longer decodes starts from the first page.",
    ),
    example={"response": {"data": {"expense_claims": [_CLAIM_EXAMPLE], "next_cursor": None}, "meta": _META}},
  ),
  input=ListExpenseClaimsInput,
  output=ExpenseClaimsOutput,
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/expense-claims"),
  mcp=OperationMcpBinding(
    name="gnubok_list_expense_claims",
    title="List Expense Claims",
    description="List utlägg (private purchases the company owes an owner or employee for), newest first, with status registered (owed) or paid, amounts in SEK and the liability account. A claim with salary_run_id is repaid with that salary. Filter by status or employee_id; paginate with cursor.",
    keywords=(
      "utlägg",
      "utläggsregister",
      "privat betalt",
      "skuld till ägare",
      "skuld till anställd",
      "kvitto privat kort",
    ),
  ),
  run=_list,
)

EXPENSE_CLAIMS_GET = Operation(
  id="expense-claims.get",
  kind="read",
  scope="suppliers:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Read one expense claim (utlägg).",
    description="Returns one claim: who is owed, the SEK amount and VAT, the cost and liability accounts, its status, the salary run that repays it while it is on a payslip (salary_run_id), the verifikat that booked it (journal_entry_id) and, once paid, the payout batch.",
    use_when="You hold an expense_claim_id (from the list or a create) and need its current status.",
    do_not_use_for="Finding claims: list them with GET /expense-claims?status=registered.",
    pitfalls=("An id from another company answers 404 EXPENSE_CLAIM_NOT_FOUND.",),
    example={"response": {"data": _CLAIM_EXAMPLE, "meta": _META}},
  ),
  input=ExpenseClaimInput,
  output=ExpenseClaimOutput,
  error_codes=("EXPENSE_CLAIM_NOT_FOUND",),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/expense-claims/:id", path_params={"id": "expense_claim_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_get_expense_claim",
    title="Get Expense Claim",
    description="Read one expense claim (utlägg) by expense_claim_id: who is owed, the SEK amount and VAT, the cost and liability accounts, its status, the verifikat that booked it and, once paid, the payout batch.",
    keywords=(
      "utlägg",
      "ett utlägg",
      "visa utlägg",
      "utläggsstatus",
    ),
  ),
  run=_get,
)

EXPENSE_CLAIMS_CREATE = Operation(
  id="expense-claims.create",
  kind="write",
  scope="suppliers:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Register an expense claim (utlägg) and post its verifikat.",
    description="Books a business cost someone paid privately: Debit the cost account (net), Debit 2641 (vat_amount), Credit the person's liability account (gross), in one verifikat posted immediately. The liability account follows the claimant: employee_id books 2820; otherwise the owner's account for the legal form (2893 aktiebolag, 2018 enskild firma as egen insättning, 2890 förening member) with claimant_name. Foreign currency converts at exchange_rate or Riksbanken's rate for expense_date. reverse_charge (eu_services or non_eu_services) books omvänd skattskyldighet for a service under huvudregeln (SaaS, licences, ads, consulting) from a seller abroad that charged no VAT: the fiktiv moms 2645/2614 and the 4535|4531/4598 basis pair join the generated rows. lines replaces the generated rows (templates, hand-built rows) and must credit the liability account with exactly amount. dimensions ({sie_dim_no: code}, kostnadsställe/projekt) tags the cost line, or with lines every class 3-8 line, where a line's own dimensions win per key. document_id attaches the receipt to the verifikat; inbox_item_id marks the inbox item booked and attaches its own document as the receipt, so document_id is then not needed. Idempotent. Dry-runnable.",
    use_when='A receipt was paid with a private card or cash: the answer to "Vem betalade?" is the owner or an employee, not the company account.',
    do_not_use_for="A purchase the company paid itself (categorize the bank transaction or register a supplier invoice), an unpaid supplier invoice (POST /supplier-invoices) or mileage (körjournal).",
    pitfalls=(
      "amount is gross incl. VAT and vat_amount must be below it. Foreign VAT is not deductible on 2641: for a receipt from a seller abroad send vat_amount 0. Add reverse_charge only for a service under huvudregeln (SaaS, licences, ads, consulting) bought from a seller abroad that charged no VAT. Hotel, restaurant, taxi, passenger transport and event admission abroad are taxed where performed, and a VAT-exempt service (e.g. a bank fee) carries none: no reverse_charge, the whole amount is cost.",
      "With reverse_charge, an expense_account that reports a momsruta of its own that does not match the kind (4512, 4545-4547, 4531 with eu_services, a kontoplan momskod for another purchase, a reverse-charge momskod without a 25/12/6 % rate) or is 4598 answers 400 EXPENSE_CLAIM_INVALID_LINES: book on an ordinary cost account.",
      "The verifikat is posted at once and is immutable: undo it with DELETE /expense-claims/{id}, which posts a storno.",
      "employee_id wins over claimant_name: the employee's own name is stored.",
      "A date in a locked period or behind the company lock date returns 400 PERIOD_LOCKED; no open fiscal year returns EXPENSE_CLAIM_NO_FISCAL_PERIOD.",
      'expense_account is a STRING in class 4-8 ("5410"), never a number.',
      "A dry run answers the would-be verifikat in preview.verifikat.lines (account_number, debit_amount, credit_amount) and refuses what the commit refuses: a line account that is deactivated or not in BAS 2026 returns 400 ACCOUNTS_NOT_IN_CHART. A BAS account merely missing from the chart passes; the commit adds it.",
    ),
    example={
      "request": {
        "amount": 500,
        "claimant_name": "Anna Svensson",
        "description": "USB-hubb",
        "expense_account": "5410",
        "expense_date": "2026-09-01",
        "vat_amount": 100,
      },
      "response": {"data": _CLAIM_EXAMPLE, "meta": _META},
    },
  ),
  input=CreateExpenseClaimSchema,
  output=ExpenseClaimOutput,
  error_codes=(
    "PERIOD_LOCKED",
    "EMPLOYEE_NOT_FOUND",
    "EXPENSE_CLAIM_CLAIMANT_REQUIRED",
    "EXPENSE_CLAIM_VAT_EXCEEDS_AMOUNT",
    "EXPENSE_CLAIM_INVALID_LINES",
    "EXPENSE_CLAIM_RATE_UNAVAILABLE",
    "EXPENSE_CLAIM_NO_FISCAL_PERIOD",
    "EXPENSE_CLAIM_DOCUMENT_NOT_FOUND",
    "EXPENSE_CLAIM_INBOX_ITEM_NOT_FOUND",
    "INBOX_ITEM_ALREADY_BOOKED",
    "ACCOUNTS_NOT_IN_CHART",
  ),
  stage_on_error_codes=("BOOKING_REVIEW_REQUIRED",),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/expense-claims"),
  mcp=OperationMcpBinding(
    name="gnubok_create_expense_claim",
    title="Create Expense Claim",
    description="Stage an utlägg: a cost the owner or an employee paid privately. Approval posts the verifikat (cost + 2641 against 2893/2018/2890 owner or 2820 employee). Pass document_id to attach the receipt. reverse_charge: a SaaS-like service from abroad without VAT, never travel or meals.",
    keywords=(
      "utlägg",
      "registrera utlägg",
      "privat betalt",
      "betalade privat",
      "eget kort",
      "kvitto privat",
      "vem betalade",
    ),
    stage=OperationStage(pending_type="create_expense_claim", title=_create_title),
  ),
  run=_create,
)

EXPENSE_CLAIMS_DELETE = Operation(
  id="expense-claims.delete",
  kind="write",
  scope="suppliers:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Delete a registered expense claim; its verifikat is reversed by storno, never deleted.",
    description="Removes an unpaid claim from the register. The verifikat that booked it stays (BFL 5 kap 5 §): a storno verifikat reverses it and the receipt stays on the original. A claim scheduled on a draft payslip has that line removed first. Paid claims and claims on a payslip past draft are refused. Answers reversal_entry_id (null when the original verifikat no longer exists). Idempotent. Dry-runnable.",
    use_when="A claim was registered by mistake (wrong person, duplicate receipt) and has not been paid back.",
    do_not_use_for="Correcting an amount or account on a booked claim (delete and register again, or correct the verifikat), or undoing a payout.",
    pitfalls=(
      "A paid claim returns 409 EXPENSE_CLAIM_ALREADY_PAID; a claim on a payslip past draft returns 409 EXPENSE_CLAIM_ON_PAYSLIP.",
      "The storno is a new verifikat with its own number: the original number is never freed.",
      "A locked period for the storno date surfaces as PERIOD_LOCKED from the engine.",
    ),
    example={"response": {"data": {"deleted": True, "expense_claim_id": "5a0a…", "reversal_entry_id": "b7d2…"}, "meta": _META}},
  ),
  input=ExpenseClaimInput,
  output=DeletedExpenseClaimOutput,
  error_codes=(
    "EXPENSE_CLAIM_NOT_FOUND",
    "EXPENSE_CLAIM_ALREADY_PAID",
    "EXPENSE_CLAIM_ON_PAYSLIP",
  ),
  http=OperationHttpBinding(method="DELETE", path="/api/v1/companies/:companyId/expense-claims/:id", path_params={"id": "expense_claim_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_delete_expense_claim",
    title="Delete Expense Claim",
    description="Stage deleting an unpaid utlägg. Approval reverses its verifikat with a storno (never deletes it) and removes the claim. Refused for a paid claim or one on a payslip past draft.",
    keywords=(
      "ta bort utlägg",
      "radera utlägg",
      "fel utlägg",
      "makulera utlägg",
    ),
    stage=OperationStage(pending_type="delete_expense_claim", title=fixed_title("Ta bort utlägg")),
  ),
  run=_delete,
)

EXPENSE_CLAIMS_RECORD_PAYOUT = Operation(
  id="expense-claims.record-payout",
  kind="write",
  scope="suppliers:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Record that the company paid a person back for their expense claims.",
    description="Books one repayment of N registered claims of ONE person: Debit the liability account (2013 eget uttag for an enskild firma owner's 2018), Credit cash_account (19xx), for the claims' total, and marks them paid, all in one transaction that locks the claims. No money moves: this records a transfer made outside Fortknox. Idempotent. Dry-runnable.",
    use_when="The person was paid back from an account without a bank feed, or the transfer cannot be matched to a bank row.",
    do_not_use_for="A repayment that is a bank transaction in Fortknox: match it (POST /transactions/{id}/match-expense-payout), or the row gets booked twice. Repayment through salary is the payroll flow.",
    pitfalls=(
      "All claims must belong to one person and one liability account (400 EXPENSE_PAYOUT_MIXED_CLAIMANTS / MIXED_LIABILITY).",
      "A paid claim returns 409 EXPENSE_PAYOUT_ALREADY_PAID; one on a payslip returns 409 EXPENSE_PAYOUT_ON_PAYSLIP.",
      'cash_account is a STRING 19xx ("1930") that must be active in the chart.',
      "Partial payouts are not supported: pay whole claims.",
    ),
    example={
      "request": {"cash_account": "1930", "claim_ids": ["5a0a…"], "payout_date": "2026-09-05"},
      "response": {"data": {"batch_id": "e1f0…", "claim_count": 1, "journal_entry_id": "4d2a…", "total_sek": 500, "voucher_number": 118}, "meta": _META},
    },
  ),
  input=CreateExpensePayoutSchema,
  output=PayoutOutput,
  error_codes=(
    "EXPENSE_PAYOUT_CLAIMS_NOT_FOUND",
    "EXPENSE_PAYOUT_ALREADY_PAID",
    "EXPENSE_PAYOUT_MIXED_CLAIMANTS",
    "EXPENSE_PAYOUT_MIXED_LIABILITY",
    "EXPENSE_PAYOUT_ON_PAYSLIP",
    "EXPENSE_PAYOUT_NO_FISCAL_PERIOD",
    "EXPENSE_PAYOUT_ACCOUNT_NOT_IN_CHART",
    "PERIOD_LOCKED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/expense-claims/payouts"),
  mcp=OperationMcpBinding(
    name="gnubok_record_expense_payout",
    title="Record Expense Payout",
    description="Stage recording that one person was paid back for their utlägg: approval books liability against a 19xx account and marks the claims paid. For a bank row in Fortknox use gnubok_match_expense_payout instead.",
    keywords=(
      "betala ut utlägg",
      "återbetala utlägg",
      "utbetalning utlägg",
      "ersätt utlägg",
    ),
    stage=OperationStage(pending_type="record_expense_payout", title=_record_payout_title),
  ),
  run=_record_payout,
)

TRANSACTIONS_MATCH_EXPENSE_PAYOUT = Operation(
  id="transactions.match-expense-payout",
  kind="write",
  scope="transactions:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Book an outgoing bank transaction as the repayment of one person's expense claims.",
    description="Books the bank row as the payout of the given registered claims: Debit their liability account (2013 for an enskild firma owner's 2018), Credit the transaction's own cash account, dated the transaction date, and links the row to the verifikat in the same transaction, so it can never be booked twice. The claims' total must equal the outflow to the öre. Idempotent. Dry-runnable.",
    use_when="An unbooked SEK outflow is the transfer that paid an owner or employee back for their utlägg.",
    do_not_use_for="A transfer with no bank row in Fortknox (POST /expense-claims/payouts), partial repayments, or salary.",
    pitfalls=(
      "The sum of the picked claims must equal |amount| exactly: 400 EXPENSE_PAYOUT_MATCH_AMOUNT otherwise.",
      "Only unbooked outgoing SEK rows: incoming returns EXPENSE_PAYOUT_MATCH_NOT_EXPENSE, another currency EXPENSE_PAYOUT_MATCH_CURRENCY, an already booked row EXPENSE_PAYOUT_MATCH_TX_ALREADY_LINKED.",
      "All claims must belong to one person and one liability account.",
    ),
    example={
      "request": {"claim_ids": ["5a0a…", "7b1c…"]},
      "response": {
        "data": {"batch_id": "e1f0…", "claim_count": 2, "journal_entry_id": "4d2a…", "total_sek": 1596, "transaction_id": "1f2e…", "voucher_number": 119},
        "meta": _META,
      },
    },
  ),
  input=MatchPayoutInput,
  output=MatchedPayoutOutput,
  error_codes=(
    "TX_CATEGORIZE_TX_NOT_FOUND",
    "EXPENSE_PAYOUT_MATCH_NOT_EXPENSE",
    "EXPENSE_PAYOUT_MATCH_CURRENCY",
    "EXPENSE_PAYOUT_MATCH_TX_ALREADY_LINKED",
    "BANK_ROW_IGNORED",
    "BANK_ROW_READ_FAILED",
    "EXPENSE_PAYOUT_MATCH_AMOUNT",
    "EXPENSE_PAYOUT_ALREADY_PAID",
    "EXPENSE_PAYOUT_MIXED_CLAIMANTS",
    "EXPENSE_PAYOUT_ON_PAYSLIP",
    "PERIOD_LOCKED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/transactions/:id/match-expense-payout", path_params={"id": "transaction_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_match_expense_payout",
    title="Match Expense Payout",
    description="Stage booking an outgoing bank transaction as the repayment of one person's utlägg (claim_ids from gnubok_list_expense_claims). The claims must sum to the outflow exactly; approval books and links the row.",
    keywords=(
      "matcha utlägg",
      "utbetalning utlägg",
      "återbetalning utlägg",
      "överföring till ägare",
      "överföring till anställd",
    ),
    stage=OperationStage(pending_type="match_expense_payout", title=fixed_title("Matcha transaktion mot utlägg")),
  ),
  run=_match_payout,
)

EXPENSE_CLAIM_OPERATIONS: tuple[Operation, ...] = (
  EXPENSE_CLAIMS_LIST,
  EXPENSE_CLAIMS_GET,
  EXPENSE_CLAIMS_CREATE,
  EXPENSE_CLAIMS_DELETE,
  EXPENSE_CLAIMS_RECORD_PAYOUT,
  TRANSACTIONS_MATCH_EXPENSE_PAYOUT,
)
