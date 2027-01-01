"""commitPendingOperation (port of src/lib/pending-operations/commit.ts): what every approval door ends in. It runs the gates, claims the
operation, runs its executor and writes the status it ends in, so the transitions stay consistent whichever door approved.

The TS kept each write as it went. Here the executor runs in a savepoint: what it wrote is kept when it answers (also a refusal) and when it
raises PartialCommitError, and undone when it raises anything else, so an approval that ends 'rejected' or 'pending' over an exception leaves
nothing behind.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from typing import Any, Final, cast
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction

from api.agent.commit_scope import run_in_operation_commit
from api.agent.grants.types import GRANT_OPERATION_TYPES, GrantPolicyVersion
from api.agent.pending.commit import assets, grants, invoice_send, invoices, reconciliation, registers, salary, skatteverket, transactions, vouchers
from api.agent.pending.commit.results import Approval, ExecutorResult, message_sv, thrown_message
from api.agent.pending.errors import PartialCommitError
from api.agent.pending.fixable_refusals import fixable_refusal_for
from api.agent.pending.skatteverket_commit import SkatteverketRecoverableError
from api.agent.pending.staged_booking_review import staged_booking_review
from api.agent.pending.unattended_limit import exceeds_unattended_limit
from api.agent.risk_tiers import requires_web_approval, web_only_refusal_code
from api.agent.suggestion_log.approval_door import ApprovalDoor
from api.agent.suggestion_log.operation import CREDENTIAL_ACTORS, OperationDecision, record_operation_decision
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.booking_review_operation_gate import booking_review_limit_covers
from api.bookkeeping.service import ACCOUNTS_NOT_IN_CHART, AccountsNotInChartError, BookingReviewLimitError, BookingReviewRequiredError, is_bookkeeping_error
from api.common.js_json import js_stringify, to_js_value
from api.companies.capabilities import capability_blocked_error, has_capability
from api.companies.entitlement_keys import PAID_OPERATION_CAPABILITY_MAP
from api.companies.modules.package_doors import start_package_for_pending_type
from api.companies.modules.package_gate import package_start_refusal
from api.invoices.collections_batch_commit import batch_approval_refusal
from api.invoices.reminders_batch_commit import reminder_batch_approval_refusal
from api.onboarding.service import is_sandbox_company
from api.operations.registry import operation_for_pending_type
from api.reconciliation import db
from api.supplier_invoices.attest_service import personal_attest_cap

log = structlog.get_logger("pending-operations/commit")

# src/lib/sandbox/guard.ts SANDBOX_BLOCKED_MESSAGE_SV.
SANDBOX_BLOCKED_MESSAGE_SV: Final = "Inte tillgängligt i sandlådan. Skapa ett konto för att använda AI-assistenten och externa tjänster."

type Executor = Callable[[Approval], Awaitable[ExecutorResult]]
type CommitResult = dict[str, Any]

EXECUTORS: Final[Mapping[str, Executor]] = {
  "categorize_transaction": transactions.commit_categorize_transaction,
  "create_customer": registers.commit_create_customer,
  "update_customer": registers.commit_update_customer,
  "update_invoice": invoices.commit_update_invoice,
  "create_recurring_schedule": registers.commit_create_recurring_schedule,
  "update_recurring_schedule": registers.commit_update_recurring_schedule,
  "create_article": registers.commit_create_article,
  "update_article": registers.commit_update_article,
  "create_supplier": registers.commit_create_supplier,
  "arkiv_propose_fact": registers.commit_arkiv_fact,
  "ignore_transaction": transactions.commit_ignore_transaction,
  "create_sales_order": registers.commit_create_sales_order,
  "transition_sales_order": registers.commit_transition_sales_order,
  "register_sales_order_delivery": registers.commit_register_sales_order_delivery,
  "create_invoice_from_sales_order": registers.commit_create_invoice_from_sales_order,
  "create_dimension_value": registers.commit_create_dimension_value,
  "retag_line_dimensions": registers.commit_retag_line_dimensions,
  "create_invoice": invoices.commit_create_invoice,
  "create_transaction": transactions.commit_create_transaction,
  "mark_invoice_paid": invoices.commit_mark_invoice_paid,
  "send_invoice": invoice_send.commit_send_invoice,
  "mark_invoice_sent": invoice_send.commit_mark_invoice_sent,
  "match_transaction_invoice": invoices.commit_match_transaction_invoice,
  "settle_rot_rut_payout": invoices.commit_settle_rot_rut_payout,
  "link_rot_rut_payout_voucher": invoices.commit_link_rot_rut_payout_voucher,
  "link_invoice_voucher": invoices.commit_link_invoice_voucher,
  "link_supplier_invoice_voucher": invoices.commit_link_supplier_invoice_voucher,
  "close_period": vouchers.commit_close_period,
  "lock_period": vouchers.commit_lock_period,
  "uncategorize_transaction": transactions.commit_uncategorize_transaction,
  "link_document_to_voucher": vouchers.commit_link_document_to_voucher,
  "link_documents_to_vouchers": vouchers.commit_link_documents_to_vouchers,
  "run_year_end": vouchers.commit_run_year_end,
  "post_kontantmetod_cutoff": vouchers.commit_post_kontantmetod_cutoff,
  "set_opening_balances": vouchers.commit_set_opening_balances,
  "run_currency_revaluation": vouchers.commit_run_currency_revaluation,
  "explain_voucher_gap": vouchers.commit_explain_voucher_gap,
  "approve_supplier_invoice": invoices.commit_approve_supplier_invoice,
  "create_supplier_invoice_from_inbox": invoices.commit_create_supplier_invoice_from_inbox,
  "credit_supplier_invoice": invoices.commit_credit_supplier_invoice,
  "convert_invoice": invoices.commit_convert_invoice,
  "credit_invoice": invoices.commit_credit_invoice,
  "delete_draft_invoice": invoices.commit_delete_draft_invoice,
  "revoke_service_account": grants.commit_revoke_service_account,
  "enable_package": grants.commit_enable_package,
  "disable_package": grants.commit_disable_package,
  "create_grant": grants.commit_create_grant,
  "revoke_grant": grants.commit_revoke_grant,
  "import_sie": vouchers.commit_import_sie,
  "create_voucher": vouchers.commit_create_voucher,
  "correct_entry": vouchers.commit_correct_entry,
  "reverse_entry": vouchers.commit_reverse_entry,
  "post_annual_depreciation": assets.commit_post_annual_depreciation,
  "create_asset": assets.commit_create_asset,
  "update_asset": assets.commit_update_asset,
  "dispose_asset": assets.commit_dispose_asset,
  "delete_asset": assets.commit_delete_asset,
  "create_salary_run": salary.commit_create_salary_run,
  "log_mileage_trip": salary.commit_log_mileage_trip,
  "book_mileage_period": salary.commit_book_mileage_period,
  "generate_agi": salary.commit_generate_agi,
  "update_payslip_line": salary.commit_update_payslip_line,
  "set_run_salary": salary.commit_set_run_salary,
  "update_salary_run": salary.commit_update_salary_run,
  "register_absence": salary.commit_register_absence,
  "book_salary_run": salary.commit_book_salary_run,
  "delete_absence": salary.commit_delete_absence,
  "create_employee": salary.commit_create_employee,
  "update_employee": salary.commit_update_employee,
  "set_employee_opening_balances": salary.commit_set_employee_opening_balances,
  "vacation_year_close": salary.commit_vacation_year_close,
  "bulk_book_inbox_items": transactions.commit_bulk_book_inbox_items,
  "reconciliation_match": reconciliation.commit_reconciliation_match,
  "reconciliation_unmatch": reconciliation.commit_reconciliation_unmatch,
  "reconciliation_signoff": reconciliation.commit_reconciliation_signoff,
  "reconciliation_residual": reconciliation.commit_reconciliation_residual,
  "book_skattekonto_row": skatteverket.commit_book_skattekonto_rows,
  "book_skattekonto_rows": skatteverket.commit_book_skattekonto_rows,
  "submit_vat_declaration": skatteverket.commit_submit_vat_declaration,
  "submit_agi": skatteverket.commit_submit_agi,
  "collections_daily_batch": invoices.commit_collections_batch,
  "reminder_daily_batch": invoices.commit_reminder_batch,
}


def _commit_actor(actor: CommitActor | Mapping[str, Any] | None) -> CommitActor | None:
  if actor is None or isinstance(actor, CommitActor):
    return actor
  acts_for, limit = actor.get("user_id") or actor.get("userId"), actor.get("unattended_commit_limit")
  return CommitActor(
    type=actor["type"],
    label=actor.get("label"),
    unattended_commit_limit=None if limit is None else Decimal(str(limit)),
    user_id=UUID(str(acts_for)) if acts_for else None,
    without_review=bool(actor.get("without_review")),
  )


async def commit_pending_operation(
  session: AsyncSession,
  user_id: UUID | str,
  company_id: UUID | str,
  operation: Mapping[str, Any],
  *,
  commit_method: str | None = None,
  actor: CommitActor | Mapping[str, Any] | None = None,
  user_email: str | None = None,
  keep_fixable_refusals: bool = False,
  acknowledged_warnings: Sequence[str] | None = None,
  duplicate_review: Mapping[str, str] | None = None,
  attest_decisions: Any = None,
  grant: Mapping[str, Any] | None = None,
  approval_door: ApprovalDoor | None = None,
) -> CommitResult:
  """See api.agent.service.commit_pending_operation. With an actor the whole executor runs inside its scope, so every journal entry the
  operation commits carries who approved it."""
  approver = UUID(str(user_id))
  approval = Approval(
    session,
    approver,
    UUID(str(company_id)),
    operation,
    actor=_commit_actor(actor),
    commit_method=commit_method,
    user_email=user_email,
    acknowledged_warnings=acknowledged_warnings,
    duplicate_review=duplicate_review,
    attest_decisions=attest_decisions,
  )

  async def run() -> CommitResult:
    return await run_in_operation_commit(
      approval.id,
      lambda: _commit(approval, keep_fixable_refusals=keep_fixable_refusals, grant=grant, approval_door=approval_door),
      operation.get("agent_reason"),
    )

  if approval.actor is None:
    return await run()
  # The key's unattended ceiling is the operation's, priced on its preview before the claim, where a refusal keeps it pending; the engine's
  # own check would refuse inside the claim, where an exception consumes the operation. Only a person's single approval in the app reviews
  # the booking: a bulk approval, a key or an agent never stamps one (accounted#130).
  return await run_with_actor(
    replace(
      approval.actor,
      unattended_commit_limit=None,
      user_id=approval.actor.user_id or approver,
      without_review=approval.actor.without_review or bool(commit_method and commit_method != "user_accept"),
    ),
    run,
  )


def _stays_pending(code: str, error: str | None = None, *, status: int = 403, **extra: Any) -> CommitResult:
  return {"status": "failed", "error": error or message_sv(code), "http_status": status, "code": code, "operation_status": "pending", **extra}


async def _refused_before_claim(approval: Approval, grant: Mapping[str, Any] | None) -> CommitResult | None:
  """The gates that refuse before the claim, so the operation stays 'pending' for whoever may approve it."""
  session, company_id, operation = approval.session, approval.company_id, approval.operation
  operation_type, actor = operation["operation_type"], approval.actor
  by_person_in_app = approval.commit_method == "user_accept" and actor is not None and actor.type == "user"

  # A scheduled or system turn never approves: approval is a person's act, in their own session or through a key they hold.
  if actor is not None and actor.type in ("cron", "system"):
    return _stays_pending("PENDING_OPERATION_SYSTEM_APPROVAL_FORBIDDEN")

  # Collections rest on a person's own word (attestations, the bank check they saw); a grant answers its own code.
  if requires_web_approval(operation_type, approval.params) and not by_person_in_app:
    return _stays_pending(web_only_refusal_code(operation_type))

  # Hard blocks (accounted#130 step 2): a booking a review rule matches is approved by a person in the app, one at a time, whose
  # booking_review limit covers the amount.
  review = await staged_booking_review(session, company_id, operation)
  if review is not None:
    if not by_person_in_app:
      return _stays_pending("BOOKING_REVIEW_WEB_ONLY")
    if not (await booking_review_limit_covers(session, company_id, approval.user_id, review.amount_sek)).covered:
      return _stays_pending("BOOKING_REVIEW_LIMIT")

  # The daily batches: an administrator approves them, and their start gates must still say yes.
  if operation_type in ("collections_daily_batch", "reminder_daily_batch"):
    refused = (
      await batch_approval_refusal(session, company_id)
      if operation_type == "collections_daily_batch"
      else await reminder_batch_approval_refusal(session, company_id)
    )
    if refused:
      return _stays_pending(refused["code"], refused["messageSv"], status=refused["status"])

  # The commit-time twin of the MCP dispatch gate: it also catches an operation staged during the trial and approved after the grant
  # expired. The sandbox holds a trial of every paid service, so the capability alone would let it through.
  capability = PAID_OPERATION_CAPABILITY_MAP.get(operation_type)
  if capability and not await has_capability(session, company_id, capability):
    return _stays_pending("capability_blocked", capability_blocked_error(capability)["message_sv"])
  if capability and await is_sandbox_company(session, company_id):
    return _stays_pending("sandbox_blocked", SANDBOX_BLOCKED_MESSAGE_SV)

  # Approving a staged start (a new invoice, salary run, asset, ...) starts that work now.
  registered = operation_for_pending_type(operation_type)
  start_package = start_package_for_pending_type(operation_type, registered.id if registered else None)
  if start_package:
    off = await package_start_refusal(session, company_id, start_package)
    if off:
      return _stays_pending(off.code, off.message_sv, status=off.status)

  # What this key may finish unattended; never a person. An attest is capped by the lower of the key's ceiling and the person's attest limit
  # (#135), which the database also holds, but only after the claim.
  credential = actor is not None and actor.type in CREDENTIAL_ACTORS
  invoice_id = approval.params.get("supplier_invoice_id")
  attest_cap = (
    await personal_attest_cap(session, company_id, str(approval.user_id), invoice_id)
    if credential and operation_type == "approve_supplier_invoice" and isinstance(invoice_id, str)
    else None
  )
  ceiling = actor.unattended_commit_limit if actor else None
  capped = attest_cap is not None and (ceiling is None or ceiling <= 0 or attest_cap < ceiling)
  unattended = exceeds_unattended_limit(
    actor_type=actor.type if actor else None,
    limit=attest_cap if capped else ceiling,
    operation_type=operation_type,
    preview_data=operation.get("preview_data"),
  )
  if unattended.exceeded:
    return _stays_pending("UNATTENDED_COMMIT_LIMIT_EXCEEDED", unattended_limit={"attempted": unattended.attempted, "limit": unattended.limit})

  # A grant only ever carries a key credential's own operation of a type a grant covers; any other use is a programming error.
  if grant and (operation_type not in GRANT_OPERATION_TYPES or not credential):
    return _stays_pending("GRANT_NOT_APPLICABLE")
  return None


async def _set_status(approval: Approval, status: str, result_data: Any = None, *, category: str | None = None) -> BaseException | None:
  """The status the operation ends in; back to 'pending' resolves nothing. Answers the write's error."""
  sets = ["status = :status"]
  if status != "pending":
    sets += ["resolved_at = now()", "result_data = CAST(:result_data AS jsonb)"]
  if category:
    sets.append("rejection_category = :category")
  given = {"id": approval.id, "status": status}
  if status != "pending":
    given["result_data"] = js_stringify(to_js_value(result_data))
  if category:
    given["category"] = category
  _, error = await db.attempt(
    approval.session,
    lambda: db.execute(approval.session, f"UPDATE pending_operations SET {', '.join(sets)} WHERE id = CAST(CAST(:id AS text) AS uuid)", given),
  )
  return error


def _partial(error: str, status: int, posted_ids: Mapping[str, str]) -> CommitResult:
  return {
    "status": "failed",
    "error": error,
    "http_status": status,
    "code": "partial_commit",
    "data": {"posted_ids": dict(posted_ids)},
    "operation_status": "failed_partial",
  }


async def _raised(approval: Approval, err: Exception) -> CommitResult:
  """The executor raised and what it wrote is undone. A failure about something around the booking releases the claim, so the SAME operation
  can be approved again; anything else consumes it as rejected, with the text kept for the audit. 'failed' as the category: the approval did
  not go through, which is no person's verdict on the proposal."""
  if isinstance(err, AccountsNotInChartError):
    await _set_status(approval, "pending")
    return _stays_pending(ACCOUNTS_NOT_IN_CHART, thrown_message(err), status=400, account_numbers=err.accountNumbers)
  if isinstance(err, SkatteverketRecoverableError):
    await _set_status(approval, "pending")
    return _stays_pending(err.code, thrown_message(err), status=err.http_status)
  # commit_journal_entry refused the booking before a voucher number was drawn: a review rule matches it and this approval is no person's
  # review in the app, or their limit does not cover it.
  if isinstance(err, BookingReviewRequiredError | BookingReviewLimitError):
    await _set_status(approval, "pending")
    return _stays_pending("BOOKING_REVIEW_LIMIT" if isinstance(err, BookingReviewLimitError) else "BOOKING_REVIEW_WEB_ONLY")
  known = is_bookkeeping_error(err)
  message = thrown_message(err) or ("Bookkeeping error" if known else "Executor failed")
  await _set_status(approval, "rejected", {"error": message, "threw": True}, category="failed")
  return {"status": "failed", "error": message, "http_status": 400 if known else 500, "operation_status": "rejected"}


def _goes_back_to_pending(approval: Approval, result: ExecutorResult, keep_fixable_refusals: bool) -> bool:
  """Whether a refusal hands the operation back: one the person approving in the app fixes around the proposal; a 401 or 403, which says the
  credential was wrong and not the booking; a transient one; a booking review's; and, when a person can answer it, a possible duplicate."""
  code, operation_type = result.get("errorCode"), approval.operation["operation_type"]
  if keep_fixable_refusals and fixable_refusal_for(operation_type, code):
    return True
  if result.get("status") in (401, 403) or result.get("returnToPending"):
    return True
  if code in ("BOOKING_REVIEW_REQUIRED", "BOOKING_REVIEW_LIMIT", "TX_CATEGORIZE_REVIEW_REQUIRED", "BANK_ROW_READ_FAILED"):
    return True
  return (
    approval.duplicate_review is not None
    and operation_type == "categorize_transaction"
    and code in ("TRANSACTION_BOOK_POSSIBLE_DUPLICATE", "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH")
  )


async def _refused(approval: Approval, result: ExecutorResult, keep_fixable_refusals: bool) -> CommitResult:
  error, status, code, data = result["error"], result.get("status"), result.get("errorCode"), result.get("data") or None
  posted = result.get("partialPostedIds")
  # Before the auto-reject: a 409 after a voucher was posted is a partial commit, not a proposal to stage again.
  if posted:
    await _set_status(approval, "failed_partial", {"error": error, "http_status": status, "posted_ids": posted})
    return _partial(error, status or 500, posted)

  named = {**({"code": code} if code else {}), **({"data": data} if data else {})}
  if _goes_back_to_pending(approval, result, keep_fixable_refusals):
    await _set_status(approval, "pending")
    return {"status": "failed", "error": error, "http_status": status, **named, "operation_status": "pending"}

  auto_reject = status in (404, 409)
  kept = {**({"error_code": code} if code else {}), **({"details": data} if data else {})}
  result_data = {"auto_rejected": True, "reason": error, **kept} if auto_reject else {"error": error, "http_status": status, **kept}
  write_error = await _set_status(approval, "rejected", result_data, category="failed")
  if write_error is not None:
    log.error(
      "failed to mark pending_operation rejected (left in committing)",
      pendingOperationId=approval.id,
      operationType=approval.operation["operation_type"],
      companyId=str(approval.company_id),
      executorError=error,
      executorErrorCode=code,
      error=thrown_message(write_error),
    )
  if auto_reject:
    return {"status": "rejected", "auto_rejected": True, "error": error, "http_status": status, **named, "operation_status": "rejected"}
  return {"status": "failed", "error": error, "http_status": status or 500, **named, "operation_status": "rejected"}


async def _kept(savepoint: AsyncSessionTransaction) -> bool:
  """Keep what the executor wrote; False when the database had already given it up."""
  try:
    await savepoint.commit()
  except Exception:
    if savepoint.is_active:
      await savepoint.rollback()
    return False
  return True


async def _commit(approval: Approval, *, keep_fixable_refusals: bool, grant: Mapping[str, Any] | None, approval_door: ApprovalDoor | None) -> CommitResult:
  session, operation = approval.session, approval.operation
  refused = await _refused_before_claim(approval, grant)
  if refused is not None:
    return refused

  # The atomic claim: of two parallel approvals only one runs side effects. updated_at is the claim's own time on the database clock.
  claimed, claim_error = await db.attempt(
    session,
    lambda: db.one(
      session,
      "UPDATE pending_operations SET status = 'committing' WHERE id = CAST(CAST(:id AS text) AS uuid) AND status = 'pending' RETURNING id, updated_at",
      {"id": approval.id},
    ),
  )
  if claim_error is not None:
    log.error("Failed to claim pending_operation", error=thrown_message(claim_error))
    return {"status": "failed", "error": "Failed to claim operation", "http_status": 500}
  if claimed is None:
    return {"status": "failed", "error": "Operation already claimed or resolved by another caller", "http_status": 409}

  operation_type = operation["operation_type"]
  # An operation defined once in api.operations runs through the same run() the v1 and MCP doors use.
  registered = None if operation_type in EXECUTORS else operation_for_pending_type(operation_type)
  if registered is None and operation_type not in EXECUTORS:
    return {"status": "failed", "error": f"Unknown operation type: {operation_type}", "http_status": 400}

  savepoint = await session.begin_nested()
  try:
    if registered is not None:
      result = await registers.commit_registered_operation(registered, approval)
    else:
      result = await EXECUTORS[operation_type](approval)
    await savepoint.commit()
  except PartialCommitError as err:
    if not await _kept(savepoint):
      return await _raised(approval, err)
    message = thrown_message(err)
    await _set_status(approval, "failed_partial", {"error": message, "threw": True, "posted_ids": err.posted_ids})
    return _partial(message, 500, err.posted_ids)
  except Exception as err:
    if savepoint.is_active:
      await savepoint.rollback()
    return await _raised(approval, err)

  if result.get("error"):
    return await _refused(approval, result, keep_fixable_refusals)

  data = result.get("data")
  result_data = (
    {**(data or {}), "grant": {"grant_id": grant["grant_id"], "grant_version": grant["grant_version"], "use_id": grant.get("use_id")}} if grant else data or {}
  )
  finalize_error = await _set_status(approval, "committed", result_data)
  if finalize_error is not None:
    # The work is done and immutable; only the terminal status is missing, and the daily recovery sweep finishes it (#843).
    log.error(
      "failed to finalize pending_operation to committed (left in committing)",
      pendingOperationId=approval.id,
      operationType=operation_type,
      companyId=str(approval.company_id),
      error=thrown_message(finalize_error),
    )

  await record_operation_decision(
    session,
    OperationDecision(
      company_id=approval.company_id,
      user_id=approval.user_id,
      operation=operation,
      result_data=cast(Mapping[str, Any] | None, data),
      claimed_at=claimed["updated_at"],
      actor=approval.actor,
      grant=GrantPolicyVersion(str(grant["grant_id"]), int(grant["grant_version"])) if grant else None,
      door=approval_door,
    ),
  )
  return {"status": "committed", "data": result_data if grant else data, "operation_status": "committed"}
