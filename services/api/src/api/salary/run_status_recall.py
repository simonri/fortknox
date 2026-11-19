"""Walking a salary run back one status (port of src/lib/salary/run-status-recall.ts, ported early by salary.api.01),
shared by the dashboard routes, v1 and MCP:

- revert_salary_run_to_draft: review -> draft; the calculated amounts stay until the run is recalculated.
- unapprove_salary_run: approved -> review, clearing the approval and the payment-file stamps; refused once the AGI
  is filed (pending_signature/submitted/accepted or agi_submitted_at), a generated-but-unfiled AGI is deleted as
  stale. Emits salary_run.approval_reverted.
"""


from api.accounts.ops import LedgerOperationContext, OperationOutcome
from api.events.bus import event_bus
from api.events.types import SalaryRunApprovalReverted, event
from api.salary.rows import attempt, db_message, json_row, json_rows, update_returning

AGI_FILED_STATUSES = ("pending_signature", "submitted", "accepted")
AGI_STALE_STATUSES = ("generated", "exported")


async def revert_salary_run_to_draft(ctx: LedgerOperationContext, salary_run_id: str, *, dry_run: bool = False) -> OperationOutcome:
  existing = await attempt(
    ctx.session, "SELECT id, status FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c", {"id": salary_run_id, "c": ctx.company_id}
  )
  if existing.error is not None or not existing.rows:
    return OperationOutcome(ok=False, code="SALARY_RUN_NOT_FOUND")
  status = existing.rows[0]["status"]
  if status != "review":
    return OperationOutcome(ok=False, code="SALARY_RUN_REVERT_NOT_REVIEW", details={"current_status": status})
  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "salary_run_id": salary_run_id,
        "would_change_status_from": "review",
        "would_change_status_to": "draft",
        "note": "The calculated amounts stay until the run is recalculated; nothing is booked or deleted.",
      },
    )
  updated = await update_returning(ctx.session, "salary_runs", {"status": "draft"}, {"id": salary_run_id, "company_id": ctx.company_id, "status": "review"})
  if updated.error is not None:
    return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=updated.error)
  if len(updated.rows) != 1:
    return OperationOutcome(ok=False, code="SALARY_RUN_STATUS_CHANGED", details={"expected_status": "review"})
  return OperationOutcome(ok=True, data={"run": json_rows(updated)[0]})


async def unapprove_salary_run(ctx: LedgerOperationContext, salary_run_id: str, *, dry_run: bool = False) -> OperationOutcome:
  found = await attempt(
    ctx.session,
    "SELECT id, status, agi_submitted_at, agi_generated_at, payment_file_format, payment_file_generated_at FROM salary_runs "
    + "WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c",
    {"id": salary_run_id, "c": ctx.company_id},
  )
  if found.error is not None or len(found.rows) != 1:
    return OperationOutcome(ok=False, code="SALARY_RUN_NOT_FOUND")
  run = json_row(found.rows[0])
  if run["status"] != "approved":
    return OperationOutcome(ok=False, code="SALARY_RUN_UNAPPROVE_NOT_APPROVED", details={"current_status": run["status"]})

  # .single(): zero or several declarations read as none (the error was not read).
  agi_rows = await attempt(
    ctx.session,
    "SELECT id, status FROM agi_declarations WHERE company_id = :c AND salary_run_id = CAST(CAST(:id AS text) AS uuid)",
    {"c": ctx.company_id, "id": salary_run_id},
  )
  agi = json_row(agi_rows.rows[0]) if agi_rows.error is None and len(agi_rows.rows) == 1 else None
  if run["agi_submitted_at"] or (agi is not None and agi["status"] in AGI_FILED_STATUSES):
    return OperationOutcome(
      ok=False,
      code="SALARY_RUN_UNAPPROVE_AGI_FILED",
      details={"agi_status": agi["status"] if agi else None, "agi_submitted_at": run["agi_submitted_at"]},
    )
  stale_agi = agi if agi is not None and agi["status"] in AGI_STALE_STATUSES else None

  if dry_run:
    sent = await attempt(
      ctx.session,
      "SELECT count(*) AS n FROM salary_payslip_deliveries WHERE company_id = :c AND salary_run_id = CAST(CAST(:id AS text) AS uuid) AND status = 'sent'",
      {"c": ctx.company_id, "id": salary_run_id},
    )
    payslips_sent = int(sent.rows[0]["n"]) if sent.error is None else 0
    warnings: list[str] = []
    if run["payment_file_generated_at"]:
      warnings.append("A payment file was generated for this run. Confirm it was not sent to the bank before recalling the approval.")
    if payslips_sent > 0:
      warnings.append("Payslips were already emailed; employees keep the links until payslips are sent again.")
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "salary_run_id": salary_run_id,
        "would_change_status_from": "approved",
        "would_change_status_to": "review",
        "would_clear": ["approved_by", "approved_at", "agi_generated_at", "payment_file_format", "payment_file_generated_at"],
        "would_delete_agi_declaration_id": stale_agi["id"] if stale_agi else None,
        "payment_file_generated_at": run["payment_file_generated_at"],
        "payslips_already_sent": payslips_sent,
        "warnings": warnings,
      },
    )

  updated = await attempt(
    ctx.session,
    "UPDATE salary_runs SET status = 'review', approved_by = NULL, approved_at = NULL, agi_generated_at = NULL, payment_file_format = NULL, "
    + "payment_file_generated_at = NULL WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'approved' "
    + "AND agi_submitted_at IS NULL RETURNING *",
    {"id": salary_run_id, "c": ctx.company_id},
  )
  if updated.error is not None:
    ctx.log.error("salary run unapprove update failed", error=db_message(updated.error))
    return OperationOutcome(ok=False, code="SALARY_RUN_UNAPPROVE_FAILED")
  if len(updated.rows) != 1:
    return OperationOutcome(ok=False, code="SALARY_RUN_STATUS_CHANGED", details={"expected_status": "approved"})

  deleted_agi_id: str | None = None
  if stale_agi is not None:
    deleted = await attempt(
      ctx.session,
      "DELETE FROM agi_declarations WHERE id = CAST(CAST(:id AS text) AS uuid) AND status IN ('generated', 'exported') RETURNING id",
      {"id": stale_agi["id"]},
    )
    deleted_agi_id = stale_agi["id"] if deleted.error is None and deleted.rows else None
    if deleted.error is not None:
      ctx.log.warning("stale AGI declaration delete failed", agiDeclarationId=stale_agi["id"], error=db_message(deleted.error))

  await event_bus.emit(
    event(
      SalaryRunApprovalReverted(
        salary_run_id=salary_run_id,
        reverted_by=str(ctx.user_id),
        deleted_agi_declaration_id=deleted_agi_id,
        user_id=str(ctx.user_id),
        company_id=str(ctx.company_id),
      )
    ),
    session=ctx.session,
  )
  return OperationOutcome(ok=True, data={"run": json_rows(updated)[0], "deletedAgiDeclarationId": deleted_agi_id})
