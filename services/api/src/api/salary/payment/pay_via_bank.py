"""Pay a salary run through the bank (port of src/lib/salary/payment/pay-via-bank.ts, ported early by salary.api.11): one
draft payment order per employee with a positive payout, the net pay to the account on the employee card, from one of the
company's own accounts. The person approves the drafts and signs them with BankID in one go, exactly like supplier
payments; the run moves to paid when the bank has executed every payment (the trigger function salary_run_paid_by_bank).

What is paid is never the caller's choice. The amounts are the run's payable amounts (payable.py: the effective net, or
for a correction run only the difference against what the corrected run already paid, the figure the payment file writes)
and the accounts are the employee cards; create_salary_payment_orders reads both itself, and this service reads the same
rows first to name every problem by employee before anything is written. An employee a correction overpaid is never paid or
deducted: the preview names the amount so the person handles it. An employee whose payment is approved, at the bank or
executed is left out, so a payment the bank rejected is paid again by preparing the run again; drafts nobody approved are
replaced.

A run that is paid or booked, or one that already has a payment file, may have been paid another way (the book step marks a
run paid by itself), so those need the person's confirmation that the net pay has not left. A payment file is refused while
a bank payment of the run is live (build_payment_file), so the two never both pay the month.

The day defaults to the banking day before payday, so the money is on the employees' accounts on payday (a transfer to
another bank arrives the next banking day), and never earlier than the bank takes. Nothing books the debits: the salary
voucher credits the bank account when the run is booked, and the bank rows are reconciled against it.
"""

from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from api.accounts.ops import failure
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.db_error import db_error
from api.money import js_math_round
from api.onboarding import service as onboarding
from api.parties.collation import sv_key
from api.salary.payment.bank_account import describe_payee_account_problems, mask_payee_account, normalize_bank_number, payee_account_problem
from api.salary.payment.payable import CORRECTION_NOTHING_TO_PAY_SV, load_correction_paid_before, overpaid_employees, payable_amount
from api.salary.payment.salary_payment_orders import IN_PAYMENT_STATUSES, create_salary_payment_orders
from api.salary.rows import attempt, json_rows, select_rows
from api.transactions.payments import payments_door
from api.transactions.payments.bank_days import earliest_execution_date_iso, execution_date_for, previous_bank_day_iso
from api.transactions.payments.order_debtor import load_debtor
from sqlalchemy.ext.asyncio import AsyncSession

# Run statuses whose net pay may be paid through the bank.
SALARY_BANK_PAYMENT_STATUSES = ("approved", "paid", "booked")

_RPC_CODES = {
  "sandbox": "PAYMENTS_UNAVAILABLE",
  "invalid_payload": "VALIDATION_ERROR",
  "idempotency_mismatch": "PAYMENT_ORDERS_IDEMPOTENCY_MISMATCH",
  "run_not_found": "SALARY_RUN_NOT_FOUND",
  "run_not_payable": "SALARY_RUN_BANK_PAYMENT_NOT_READY",
  "confirmation_required": "SALARY_RUN_BANK_PAYMENT_CONFIRMATION_REQUIRED",
  "nothing_to_pay": "SALARY_RUN_BANK_PAYMENT_NOTHING_TO_PAY",
  "employee_bank_missing": "SALARY_RUN_BANK_PAYMENT_EMPLOYEE_BANK_MISSING",
  "already_in_payment": "SALARY_RUN_BANK_PAYMENT_ALREADY_IN_PAYMENT",
}


def salary_payment_reference(year: int, month: int) -> str:
  """The message on each payment: what the employee sees on the statement."""
  return f"Lön {year}-{month:02d}"


async def _read(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  result = await attempt(session, sql, params)
  if result.error is not None:
    raise db_error(result.error)
  return json_rows(result)


def _kronor(amounts: list[Any]) -> float:
  """Math.round(Σ amount * 100) / 100."""
  return js_math_round(sum(float(amount) * 100 for amount in amounts)) / 100


async def prepare_salary_bank_payment(
  ctx: OperationContext,
  *,
  salary_run_id: str,
  cash_account_id: str,
  execution_date: str | None,
  today: str,
  confirmed_unpaid: bool,
  dry_run: bool,
) -> OperationOutcome:
  """`data`: {orders, replaced_draft_ids, warnings, total}. `dry_run` runs every check and answers the payments that
  would be created as `preview` (SalaryBankPaymentPreview's keys), without writing anything. `execution_date` None: the
  banking day before payday. `confirmed_unpaid`: the person confirms the net pay has not left another way.

  Warnings: after_payday (`payday`), the money leaves after payday, so the employees get it late; date_moved (`from`,
  `to`), the day asked for is no banking day the bank takes, so it moved to the next one."""
  session, company_id = ctx.session, ctx.company_id
  door = await payments_door.open_payments_door(session, company_id)
  if not door["ok"]:
    return failure("PAYMENTS_UNAVAILABLE", details={"reason": door["reason"]})
  # Never from the sandbox: a demo visitor must not reach a real bank.
  if await onboarding.is_sandbox_company(session, company_id):
    return failure("PAYMENTS_UNAVAILABLE", details={"reason": "sandbox"})
  if execution_date and execution_date < today:
    return failure("VALIDATION_ERROR", details={"field": "execution_date", "reason": "in_the_past"})

  runs = await select_rows(
    session,
    "salary_runs",
    {"id": salary_run_id, "company_id": company_id},
    columns="id, status, period_year, period_month, payment_date, payment_file_generated_at, corrects_run_id",
  )
  if runs.error is not None:
    raise db_error(runs.error)
  run = next(iter(json_rows(runs)), None)
  if run is None:
    return failure("SALARY_RUN_NOT_FOUND")
  if run["status"] not in SALARY_BANK_PAYMENT_STATUSES:
    return failure("SALARY_RUN_BANK_PAYMENT_NOT_READY", details={"current_status": run["status"], "allowed_statuses": list(SALARY_BANK_PAYMENT_STATUSES)})

  debtor = await load_debtor(session, company_id, cash_account_id)
  if not debtor["ok"]:
    return failure("PAYMENT_ORDERS_ACCOUNT_NOT_PAYABLE", details={"reason": debtor["reason"]})

  scope = {"c": company_id, "run": run["id"]}
  roster = await _read(
    session,
    "SELECT sre.employee_id, sre.net_salary, sre.tax_withheld, sre.tax_withheld_override, e.first_name, e.last_name, e.clearing_number, "
    + "e.bank_account_number FROM salary_run_employees sre LEFT JOIN employees e ON e.id = sre.employee_id "
    + "WHERE sre.salary_run_id = CAST(CAST(:run AS text) AS uuid) AND sre.company_id = :c ORDER BY sre.created_at, sre.id",
    scope,
  )
  employees = [{**row, "name": f"{row['first_name'] or ''} {row['last_name'] or ''}".strip()} for row in roster]
  orders = await _read(
    session,
    "SELECT employee_id, status FROM payment_orders WHERE company_id = :c AND salary_run_id = CAST(CAST(:run AS text) AS uuid) "
    + "AND purpose = 'salary' AND status = ANY(CAST(:statuses AS text[]))",
    {**scope, "statuses": ["draft", *IN_PAYMENT_STATUSES]},
  )
  in_payment = {o["employee_id"] for o in orders if o["status"] != "draft"}
  drafts = [o for o in orders if o["status"] == "draft"]

  # A correction pays only the difference against what the run it corrects already paid (payable.py); an ordinary run
  # reads nothing more.
  chain = await load_correction_paid_before(session, company_id, run)
  if chain.error is not None:
    raise chain.error
  paid_before = chain.paid_before

  # Rounded to öre once, the figure the payment file writes and the database function computes.
  with_payout = [(row, payable_amount(row, row["employee_id"], paid_before)) for row in employees]
  correction = (
    {"corrects_run_id": paid_before.corrects_run_id, "overpaid": await overpaid_employees(employees, paid_before, session)} if paid_before is not None else None
  )
  to_pay = [(row, amount) for row, amount in with_payout if amount > 0 and row["employee_id"] not in in_payment]
  if not to_pay:
    return failure(
      "SALARY_RUN_BANK_PAYMENT_NOTHING_TO_PAY",
      details={"in_payment": len(in_payment), **({"correction": correction} if correction else {})},
      # A correction with nothing left to pay says so, not that everyone is in payment.
      message_sv=CORRECTION_NOTHING_TO_PAY_SV if correction and not in_payment else None,
    )

  # Every employee paid needs an account, named all at once by name, never by number.
  missing = [{"employee_id": row["employee_id"], "name": row["name"]} for row, _ in to_pay if not row["clearing_number"] or not row["bank_account_number"]]
  if missing:
    return failure("SALARY_RUN_BANK_PAYMENT_EMPLOYEE_BANK_MISSING", details={"employees": missing})
  invalid: list[dict[str, str]] = []
  for row, _ in to_pay:
    problem = payee_account_problem(row["clearing_number"], row["bank_account_number"])
    if problem:
      invalid.append({"employee_id": row["employee_id"], "name": row["name"], "problem": problem})
  if invalid:
    return failure("SALARY_RUN_BANK_PAYMENT_EMPLOYEE_BANK_INVALID", message_sv=describe_payee_account_problems(invalid), details={"employees": invalid})

  file_generated_at = run["payment_file_generated_at"]
  confirmation_required = (
    {"status": run["status"], "payment_file_generated_at": file_generated_at} if run["status"] != "approved" or file_generated_at else None
  )
  if confirmation_required and not confirmed_unpaid and not dry_run:
    return failure("SALARY_RUN_BANK_PAYMENT_CONFIRMATION_REQUIRED", details=confirmation_required)

  # The money leaves the banking day before payday, so it is there on payday; never before the bank takes it.
  payday = run["payment_date"]
  wanted = execution_date or (previous_bank_day_iso(payday) if payday else earliest_execution_date_iso(today))
  day = execution_date_for(wanted, today)
  moved_from = execution_date if execution_date and day != execution_date else None
  warnings: list[dict[str, str]] = []
  if moved_from:
    warnings.append({"code": "date_moved", "from": moved_from, "to": day})
  if payday and day >= payday:
    warnings.append({"code": "after_payday", "payday": payday})
  reference = salary_payment_reference(run["period_year"], run["period_month"])

  if dry_run:
    # An account the bank has paid salary to before (the order's payee_check 'known'): a changed account on the card shows
    # as not known.
    paid = await _read(
      session,
      "SELECT employee_id, payee_clearing, payee_account FROM payment_orders WHERE company_id = :c AND purpose = 'salary' AND status = 'executed' "
      + "AND employee_id = ANY(CAST(CAST(:employees AS text[]) AS uuid[]))",
      {"c": company_id, "employees": [row["employee_id"] for row, _ in to_pay]},
    )
    paid_accounts = {(o["employee_id"], o["payee_clearing"], o["payee_account"]) for o in paid}
    payees: list[dict[str, Any]] = []
    for row, amount in to_pay:
      clearing, account = normalize_bank_number(row["clearing_number"]), normalize_bank_number(row["bank_account_number"])
      payees.append(
        {
          "employee_id": row["employee_id"],
          "name": row["name"],
          # Clearing number and the last four digits of the account.
          "masked_account": mask_payee_account(clearing, account),
          "amount": amount,
          "known_account": (row["employee_id"], clearing, account) in paid_accounts,
        }
      )
    rank = await sv_key((p["name"] for p in payees), session)
    snapshot = debtor["debtor"]
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "salary_run_id": run["id"],
        "period": f"{run['period_year']}-{run['period_month']:02d}",
        "payment_date": payday,
        "cash_account_id": cash_account_id,
        "debtor": {"bank_name": snapshot["bank_name"], "bic": snapshot["bic"]},
        "currency": snapshot["currency"],
        "requested_execution_date": day,
        "date_moved_from": moved_from,
        "reference": reference,
        "payees": sorted(payees, key=lambda p: rank(p["name"])),
        "total": _kronor([amount for _, amount in to_pay]),
        # A correction's overpaid employee is named in correction.overpaid, not counted here.
        "zero_payouts": sum(1 for _, amount in with_payout if (amount == 0 if paid_before is not None else amount <= 0)),
        "in_payment": len(in_payment),
        "replaces_drafts": len(drafts),
        "confirmation_required": confirmation_required,
        "correction": correction,
        "warnings": warnings,
      },
    )

  result = await create_salary_payment_orders(
    session,
    company_id=company_id,
    salary_run_id=run["id"],
    cash_account_id=cash_account_id,
    debtor_snapshot=debtor["debtor"],
    requested_execution_date=day,
    reference=reference,
    idempotency_key=str(uuid4()),
    confirmed_unpaid=confirmed_unpaid,
    user_id=ctx.user_id,
  )
  if not result["ok"]:
    ctx.log.warning("create_salary_payment_orders refused", code=result["code"])
    details = result.get("details")
    return failure(_RPC_CODES.get(result["code"], "UNKNOWN_ERROR"), details={"rpc_code": result["code"], **(details if isinstance(details, dict) else {})})
  return OperationOutcome(
    ok=True,
    data={
      "orders": result["orders"],
      "replaced_draft_ids": result["replaced_draft_ids"],
      "warnings": warnings,
      "total": _kronor([order["amount"] for order in result["orders"]]),
    },
  )
