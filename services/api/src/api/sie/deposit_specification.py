"""A deposit specification file, whole: Bankgirot's BG Max (crm#1170) or the bank's camt.054 notification of incoming
payments (crm#1883) (port of src/lib/import/deposit-specification.ts). Decides what the file is, reads it, and attaches
each deposit's payments to the bank row that is the deposit (api.sie.bgmax.attach). The file never creates or changes a
bank row.

Shared by the dashboard route (/import/bank-file/deposit-specification) and the v1 operation
imports.deposit-specification, so the file means the same thing through either door."""

from typing import Any, Literal

from api.bookkeeping.fiscal_year_service import OperationContext
from api.sie.bgmax import attach
from api.sie.bgmax import parser as bgmax
from api.sie.camt054 import parser as camt054

type DepositSpecificationFormat = Literal["bgmax", "camt054"]


def detect_deposit_specification(content: str) -> DepositSpecificationFormat | None:
  """What the content is, by the content alone: the file name says nothing reliable."""
  if bgmax.detect_bg_max(content):
    return "bgmax"
  return "camt054" if camt054.detect_camt054(content) else None


async def attach_deposit_specification_file(ctx: OperationContext, *, filename: str, content: str, dry_run: bool = False) -> dict[str, Any]:
  """Read the file (`content` already decoded) and attach its deposits. Answers the operation outcome: `{ok, data}`,
  `{ok, dryRun, preview}` or a failure for session_failure_response. A dry run reads and matches only: its preview is the
  same summary with `applied` false and nothing written."""
  file_format = detect_deposit_specification(content)
  if file_format is None:
    return {"ok": False, "code": "BGMAX_NOT_DEPOSIT_FILE"}
  parsed = bgmax.parse_bg_max(content) if file_format == "bgmax" else camt054.parse_camt054(content)
  if parsed.get("test_file"):
    return {"ok": False, "code": "BGMAX_TEST_FILE"}
  issues = [{"severity": issue["severity"], "message": issue["message"]} for issue in parsed["issues"]]
  if not parsed["deposits"]:
    code = "BGMAX_NO_DEPOSITS" if file_format == "bgmax" else "CAMT054_NO_DEPOSITS"
    return {"ok": False, "code": code, "details": {"issues": [issue["message"] for issue in issues[:5]]}}

  summary = await attach.attach_bg_max_deposits(
    ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, deposits=parsed["deposits"], apply=not dry_run, source=file_format
  )
  result = {
    "filename": filename,
    "format": file_format,
    "date_from": parsed["date_from"],
    "date_to": parsed["date_to"],
    # Deposits the file holds that cannot be trusted (their payments do not add up) and were left out.
    "rejected_deposits": parsed["rejected_deposits"],
    "issues": issues,
    **summary,
  }
  if dry_run:
    return {"ok": True, "dryRun": True, "preview": result}
  ctx.log.info(
    "deposit specification attached",
    format=file_format,
    deposits=summary["deposits"],
    matched=summary["matched_deposits"],
    noRow=summary["no_row"],
    ambiguous=summary["ambiguous"],
    ready=summary["ready_rows"],
    booked=summary["booked_rows"],
  )
  return {"ok": True, "data": result}
