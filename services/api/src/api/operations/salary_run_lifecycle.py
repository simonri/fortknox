# ruff: noqa: E501 (the operations' prose, verbatim)
"""The steps of a salary run that used to be the dashboard's alone (port of src/lib/operations/salary-run-lifecycle.ts):

- salary-runs.send-payslips: email each employee a secure payslip link, or the PDF to their Kivra or Billo mailbox
- salary-runs.revert: review -> draft
- salary-runs.unapprove: approved -> review
- salary-runs.attach-expense-claims: put open utlägg on a draft payslip

The rest of the lifecycle (create, calculate, approve, mark paid, book, correct, AGI) stays on its hand-written v1 routes. The rules live in
api.salary (payslips.send, run_status_recall, expense_claim_lines); none of them computes an amount, tax or avgift.

What the usage gate charges Accounted's customers per Kivra payslip is left out of the prose (RULINGS 17); its codes stay in error_codes.
"""

from collections.abc import Mapping
from dataclasses import replace
from typing import Annotated, Any, Literal

from pydantic import Field

from api.common.zod import OMIT, ZInt, ZMoney, ZodModel, ZString, min_len, uuid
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
from api.salary.expense_claim_lines import attach_open_expense_claims
from api.salary.payslips.send import PayslipChannel, send_payslips
from api.salary.run_status_recall import revert_salary_run_to_draft, unapprove_salary_run

type _Uuid = Annotated[ZString, uuid()]

_META: Fields = {"request_id": "req_…", "api_version": "2026-05-12"}


class RunInput(ZodModel):
  salary_run_id: _Uuid = Field(description="The salary run id (from GET /salary-runs).")


class SendPayslipsInput(RunInput):
  # Named in the MCP description, so no description here (catalog tokens).
  employee_ids: Annotated[list[_Uuid], min_len(1)] = OMIT
  channel: PayslipChannel = OMIT


class AttachExpenseClaimsInput(RunInput):
  employee_id: _Uuid = Field(description="The employee id (employees.id), not the salary_run_employees row id.")


class PayslipDeliveryOutput(ZodModel):
  employee_id: _Uuid
  employee_name: ZString
  status: Literal["sent", "failed", "skipped"]
  channel: PayslipChannel = Field(
    description="kivra or billo when the payslip reached the employee's mailbox there; email for the secure link (sent, failed or skipped)."
  )
  error: ZString | None = Field(description="Why the send failed or was skipped; null when sent.")


class PayslipsSentOutput(ZodModel):
  salary_run_id: _Uuid
  sent: ZInt
  skipped: ZInt = Field(description="Employees without an email address (logged as skipped).")
  failed: ZInt
  total: ZInt
  deliveries: list[PayslipDeliveryOutput]


class RunRevertedOutput(ZodModel):
  salary_run_id: _Uuid
  status: Literal["draft"]


class RunUnapprovedOutput(ZodModel):
  salary_run_id: _Uuid
  status: Literal["review"]
  deleted_agi_declaration_id: _Uuid | None = Field(description="The generated but unfiled AGI declaration removed as stale, or null.")


class ExpenseClaimLineOutput(ZodModel):
  salary_line_id: _Uuid
  expense_claim_id: _Uuid
  description: ZString
  amount: ZMoney
  account_number: ZString | None = Field(description="The claim's liability account (e.g. \"2820\"), as a string.")


class ExpenseClaimsAttachedOutput(ZodModel):
  salary_run_id: _Uuid
  employee_id: _Uuid
  claim_count: ZInt
  total_sek: ZMoney
  lines: list[ExpenseClaimLineOutput]


def _send_title(input_: Fields, _preview: Fields | None = None, /) -> str:
  mailbox = {"kivra": " till Kivra", "billo": " till Billo"}.get(input_.get("channel", ""), "")
  return f"Skicka lönebesked{mailbox}"


async def _send(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  run_id = input_["salary_run_id"]
  sent = await send_payslips(
    ctx.session,
    company_id=ctx.company_id,
    user_id=ctx.user_id,
    log=ctx.log,
    salary_run_id=run_id,
    dry_run=dry_run,
    channel=input_.get("channel"),
    employee_ids=input_.get("employee_ids"),
  )
  if not sent.ok:
    return OperationOutcome(
      ok=False,
      code=sent.code,
      details=sent.details,
      error=sent.error,
      message_sv=sent.message_sv,
      message_en=sent.message_en,
      remediation=sent.remediation,
    )
  if sent.dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview=sent.preview)
  result = sent.data or {}
  return OperationOutcome(ok=True, data={"salary_run_id": run_id, **{key: result[key] for key in ("sent", "skipped", "failed", "total", "deliveries")}})


async def _revert(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await revert_salary_run_to_draft(ctx, input_["salary_run_id"], dry_run=dry_run)
  if not outcome.ok or outcome.dry_run:
    return outcome
  return OperationOutcome(ok=True, data={"salary_run_id": input_["salary_run_id"], "status": "draft"})


async def _unapprove(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await unapprove_salary_run(ctx, input_["salary_run_id"], dry_run=dry_run)
  if not outcome.ok or outcome.dry_run:
    return outcome
  return OperationOutcome(
    ok=True,
    data={"salary_run_id": input_["salary_run_id"], "status": "review", "deleted_agi_declaration_id": outcome.data["deletedAgiDeclarationId"]},
  )


def _claim_line(line: Mapping[str, Any]) -> Fields:
  return {
    "salary_line_id": line["id"],
    "expense_claim_id": line["source_expense_claim_id"],
    "description": line["description"],
    "amount": line["amount"],
    "account_number": line["account_number"],
  }


async def _attach_expense_claims(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  ids = {"salary_run_id": input_["salary_run_id"], "employee_id": input_["employee_id"]}
  outcome = await attach_open_expense_claims(ctx.session, ctx.log, company_id=ctx.company_id, **ids, dry_run=dry_run)
  if not outcome.ok or outcome.dry_run:
    return outcome
  attached = outcome.data
  return replace(
    outcome,
    data={**ids, "claim_count": attached["claim_count"], "total_sek": attached["total_sek"], "lines": [_claim_line(line) for line in attached["lines"]]},
  )


SALARY_RUNS_SEND_PAYSLIPS = Operation(
  id="salary-runs.send-payslips",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Send the employees on an approved salary run their payslip: a secure email link, or the PDF to their Kivra or Billo mailbox.",
    description="Sends each employee on the run (or only those in employee_ids) an email with a secure link to their lönebesked (never a PDF attachment: salary data and personnummer must not sit in inboxes). Each send rotates the employee's link, so a link emailed earlier for the run stops working. With channel kivra or billo, the payslip PDF goes to each employee's mailbox there first, found by the employee's personnummer (Kivra: the employees Kivra matches as its users; Billo: everyone with a personnummer), and whoever it does not reach gets the email link; each delivery says which channel reached the employee. Every attempt, sent, failed or skipped for a missing email address, is written to the delivery log (salary_payslip_deliveries, BFL 7 kap.). One employee failing does not stop the others. Requires the run to be approved, paid or booked. Dry-runnable: the dry run lists the recipients and who lacks an email address, and sends nothing.",
    use_when="The run is approved (or paid/booked) and the employees should get their payslips, a group paid on its own day should get theirs (employee_ids), or a payslip should be re-sent after an employee's email address was corrected.",
    do_not_use_for="Fetching the payslip document yourself (GET /salary-runs/{id}/payslips/{employeeId}/pdf) or reading payslip amounts (GET /salary-runs/{id}/employees/{employeeId}).",
    pitfalls=(
      "A draft or review run returns 400 SALARY_PAYSLIPS_SEND_INVALID_STATUS: approve it first.",
      "Re-sending emails everyone on the run (or in employee_ids) again and invalidates their links sent before.",
      "An employee_ids entry not on the run refuses the whole send with 400 SALARY_PAYSLIPS_EMPLOYEE_NOT_ON_RUN (details.employee_ids); nothing is sent.",
      "Employees without an email address are skipped and counted in `skipped`, not an error: fix the address with PATCH /employees/{id} and send again.",
      "Refused with 403 from the sandbox company (SALARY_PAYSLIPS_SEND_SANDBOX) and without the email capability (SALARY_PAYSLIPS_SEND_CAPABILITY_BLOCKED).",
      "channel kivra or billo is refused before anything is sent while sending through that mailbox is not active for the company (409 DIGITAL_MAILBOX_SENDING_NOT_ACTIVE with details.state: off, switched on by a person under Settings, Connections; pending, waiting for the provider to approve; rejected, declined by the provider), while Kivra lacks the employer address, email and phone in the company settings (400 DIGITAL_MAILBOX_EMPLOYER_CONTACT_MISSING). The dry run applies the same refusals.",
      "Not idempotent towards the recipients: a replay with a new Idempotency-Key emails everyone again.",
      "The first send (or the first employee-copy PDF, whichever comes first) fixes which payslip sections the employee copy of this run prints, from salary_payslip_show_employer_cost / salary_payslip_show_breakdown at that moment. Changing those settings afterwards never changes a payslip of this run that employees already have; re-sending keeps the fixed sections.",
    ),
    example={
      "request": {"channel": "kivra"},
      "response": {
        "data": {
          "deliveries": [
            {"channel": "kivra", "employee_id": "emp_1…", "employee_name": "Anna Andersson", "error": None, "status": "sent"},
            {"channel": "email", "employee_id": "emp_2…", "employee_name": "Björn Berg", "error": "Anställd saknar e-postadress", "status": "skipped"},
          ],
          "failed": 0,
          "salary_run_id": "run_a8f1…",
          "sent": 2,
          "skipped": 1,
          "total": 3,
        },
        "meta": _META,
      },
    },
  ),
  input=SendPayslipsInput,
  output=PayslipsSentOutput,
  error_codes=(
    "SALARY_RUN_NOT_FOUND",
    "SALARY_PAYSLIPS_SEND_INVALID_STATUS",
    "SALARY_PAYSLIPS_NO_EMPLOYEES",
    "SALARY_PAYSLIPS_EMPLOYEE_NOT_ON_RUN",
    "SALARY_PAYSLIPS_SEND_SANDBOX",
    "SALARY_PAYSLIPS_SEND_CAPABILITY_BLOCKED",
    "DIGITAL_MAILBOX_NOT_CONFIGURED",
    "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE",
    "DIGITAL_MAILBOX_EMPLOYER_CONTACT_MISSING",
    "USAGE_LIMIT_REACHED",
    "USAGE_SUBSCRIPTION_REQUIRED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/salary-runs/:id/send-payslips", path_params={"id": "salary_run_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_send_payslips",
    title="Send Payslips",
    description="Stage sending payslips (everyone or employee_ids) on an approved, paid or booked run: email links (replaces old links), or channel kivra/billo for the PDF in each employee's mailbox, email link for the rest.",
    keywords=(
      "skicka lönebesked",
      "lönespecifikation",
      "lönebesked e-post",
      "maila lönebesked",
      "payslip email",
      "lönebesked kivra",
      "kivra",
      "billo",
    ),
    stage=OperationStage(pending_type="send_payslips", title=_send_title),
  ),
  run=_send,
)

SALARY_RUNS_REVERT = Operation(
  id="salary-runs.revert",
  kind="write",
  scope="payroll:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Send a salary run in review back to draft so it can be edited.",
    description="Moves the run from `review` to `draft`. Nothing is deleted or booked: the calculated figures stay on the run until it is recalculated, and payslip lines, employees and salaries become editable again. Run POST /salary-runs/{id}/calculate afterwards to get back to review. Idempotent. Dry-runnable.",
    use_when="A calculated run needs a change before approval: a missing line, an employee added or removed, a corrected salary or absence in the deviation period.",
    do_not_use_for="An approved run (POST /salary-runs/{id}/unapprove first) or a paid or booked run (POST /salary-runs/{id}/correct).",
    pitfalls=(
      "Only a run in `review` can be reverted: anything else returns 400 SALARY_RUN_REVERT_NOT_REVIEW with details.current_status.",
      "A run that moves on between the check and the write returns 409 SALARY_RUN_STATUS_CHANGED: read it again.",
    ),
    example={"response": {"data": {"salary_run_id": "run_a8f1…", "status": "draft"}, "meta": _META}},
  ),
  input=RunInput,
  output=RunRevertedOutput,
  error_codes=(
    "SALARY_RUN_NOT_FOUND",
    "SALARY_RUN_REVERT_NOT_REVIEW",
    "SALARY_RUN_STATUS_CHANGED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/salary-runs/:id/revert", path_params={"id": "salary_run_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_revert_salary_run",
    title="Revert Salary Run To Draft",
    description="Stage sending a salary run in review back to draft so its lines, employees and salaries can be edited; recalculate afterwards. Only for review; an approved run needs gnubok_unapprove_salary_run first.",
    keywords=(
      "återställ lönekörning",
      "tillbaka till utkast",
      "lås upp lönekörning",
      "ändra lönekörning",
    ),
    stage=OperationStage(pending_type="revert_salary_run", title=fixed_title("Återställ lönekörning till utkast")),
  ),
  run=_revert,
)

SALARY_RUNS_UNAPPROVE = Operation(
  id="salary-runs.unapprove",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Recall the approval of a salary run (approved back to review).",
    description="Moves an approved run back to `review` and clears the approver, the AGI generation stamp and the payment-file tracking. A generated or exported AGI declaration that never reached Skatteverket is deleted, because its amounts may change. Refused once the AGI is being signed or has been filed: the period is then changed with a corrected AGI. A paid or booked run is never unapproved; it is corrected. Payslips already emailed are not recalled. Idempotent. Dry-runnable: the dry run names the AGI declaration it would delete, whether a payment file was generated and how many payslips were sent.",
    use_when="An approved run turns out wrong before it was paid and before the AGI was filed, and must be recalculated.",
    do_not_use_for="A paid or booked run (POST /salary-runs/{id}/correct) or a period whose AGI was filed (file a corrected AGI).",
    pitfalls=(
      "Only an `approved` run: anything else returns 400 SALARY_RUN_UNAPPROVE_NOT_APPROVED.",
      "An AGI in pending_signature, submitted or accepted (or agi_submitted_at set) returns 409 SALARY_RUN_UNAPPROVE_AGI_FILED.",
      "A payment file generated for the run may already be with the bank: the API cannot know. Check before recalling, or salaries may be paid on the old amounts.",
      "To edit the run afterwards, also revert it to draft (POST /salary-runs/{id}/revert).",
    ),
    example={"response": {"data": {"deleted_agi_declaration_id": None, "salary_run_id": "run_a8f1…", "status": "review"}, "meta": _META}},
  ),
  input=RunInput,
  output=RunUnapprovedOutput,
  error_codes=(
    "SALARY_RUN_NOT_FOUND",
    "SALARY_RUN_UNAPPROVE_NOT_APPROVED",
    "SALARY_RUN_UNAPPROVE_AGI_FILED",
    "SALARY_RUN_STATUS_CHANGED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/salary-runs/:id/unapprove", path_params={"id": "salary_run_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_unapprove_salary_run",
    title="Unapprove Salary Run",
    description="Stage recalling an approved salary run to review: clears approval and payment-file tracking and deletes an unfiled AGI draft. Refused once the AGI is filed or the run is paid or booked (use the correction flow).",
    keywords=(
      "återkalla godkännande",
      "lås upp godkänd lönekörning",
      "ångra godkännande lön",
    ),
    stage=OperationStage(pending_type="unapprove_salary_run", title=fixed_title("Återkalla godkännandet av lönekörningen")),
  ),
  run=_unapprove,
)

SALARY_RUNS_ATTACH_EXPENSE_CLAIMS = Operation(
  id="salary-runs.attach-expense-claims",
  kind="write",
  scope="payroll:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Repay an employee's open expense claims (utlägg) with this salary run.",
    description="Adds one tax-free expense_reimbursement line to the employee's payslip on a draft run for every registered expense claim of theirs that is not already on a payslip. The amount and liability account are copied from each claim (the server resolves them; nothing about amounts is sent). The lines raise the net payout only: no tax, no arbetsgivaravgifter, outside the AGI. Booking the run debits the liability account and marks exactly these claims paid. Recalculate the run afterwards. Dry-runnable: the dry run lists the claims that would be added.",
    use_when="The employee paid a business expense privately, the claim is registered, and it should be repaid with the salary instead of a separate bank transfer.",
    do_not_use_for="Registering the expense claim itself (the expense-claims flow books it), taxable allowances (add a payslip line), or repaying by bank transfer.",
    pitfalls=(
      "Draft runs only: a run past draft returns 400 SALARY_RUN_LINE_NOT_DRAFT (revert it first).",
      "The employee must be on the run: otherwise 404 SALARY_RUN_EMPLOYEE_NOT_FOUND.",
      "No open claims returns 404 SALARY_RUN_NO_OPEN_EXPENSE_CLAIMS; a claim that lands on another payslip concurrently returns 409 EXPENSE_CLAIM_ALREADY_ON_PAYSLIP.",
      "Adds all open claims of the employee at once; remove a line you do not want with DELETE /salary-runs/{id}/lines/{lineId}.",
      "Run POST /salary-runs/{id}/calculate afterwards so the totals include the lines.",
      "The claims keep status registered until the run is booked. Until then GET /expense-claims names this run in their salary_run_id: they are paid with the salary and are no payout to make.",
    ),
    example={
      "response": {
        "data": {
          "claim_count": 1,
          "employee_id": "emp_1…",
          "lines": [
            {
              "account_number": "2820",
              "amount": 450,
              "description": "Utlägg: Tågbiljett (2026-09-03)",
              "expense_claim_id": "claim_1…",
              "salary_line_id": "line_1…",
            }
          ],
          "salary_run_id": "run_a8f1…",
          "total_sek": 450,
        },
        "meta": _META,
      }
    },
  ),
  input=AttachExpenseClaimsInput,
  output=ExpenseClaimsAttachedOutput,
  error_codes=(
    "SALARY_RUN_NOT_FOUND",
    "SALARY_RUN_LINE_NOT_DRAFT",
    "SALARY_RUN_EMPLOYEE_NOT_FOUND",
    "SALARY_RUN_NO_OPEN_EXPENSE_CLAIMS",
    "EXPENSE_CLAIM_ALREADY_ON_PAYSLIP",
  ),
  http=OperationHttpBinding(
    method="POST",
    path="/api/v1/companies/:companyId/salary-runs/:id/employees/:employeeId/expense-claims",
    path_params={"employeeId": "employee_id", "id": "salary_run_id"},
  ),
  mcp=OperationMcpBinding(
    name="gnubok_attach_salary_expense_claims",
    title="Attach Expense Claims To Payslip",
    description="Stage putting an employee's open registered expense claims (utlägg) on their payslip in a draft salary run as tax-free reimbursement lines; amounts come from the claims. Recalculate the run afterwards.",
    keywords=(
      "utlägg på lön",
      "betala ut utlägg via lön",
      "utlägg lönebesked",
      "kostnadsersättning utlägg",
    ),
    stage=OperationStage(pending_type="attach_salary_expense_claims", title=fixed_title("Lägg utlägg på lönebeskedet")),
  ),
  run=_attach_expense_claims,
)

SALARY_RUN_LIFECYCLE_OPERATIONS = (SALARY_RUNS_SEND_PAYSLIPS, SALARY_RUNS_REVERT, SALARY_RUNS_UNAPPROVE, SALARY_RUNS_ATTACH_EXPENSE_CLAIMS)
