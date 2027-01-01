# ruff: noqa: E501 (the operations' prose, verbatim)
"""The bank payment files of a salary run, for agents (port of src/lib/operations/salary-payment-files.ts):

- salary-runs.payment-files.list: the files a run has had, as archived

MCP only: the v1 doors are hand-written routes, and the list answers a bare paginated array there. Both read the archive through
api.salary.payment.payment_file_archive.

Metadata only, and no door builds a file: one that names each employee's account and net pay does not belong in a chat transcript, and a
second payable file for a run pays the month twice if both reach the bank. The user downloads the file on the salary run page.
"""

from typing import Annotated, Literal

from pydantic import Field

from api.common.zod import OMIT, ZBool, ZCoerceInt, ZInt, ZMoney, ZodModel, ZString, gte, lte, uuid
from api.operations.types import Fields, Operation, OperationContext, OperationDocs, OperationMcpBinding, OperationOutcome
from api.salary.payment.build_payment_file import SalaryPaymentFileFormat
from api.salary.payment.payment_file_archive import list_salary_payment_files

type _Uuid = Annotated[ZString, uuid()]

_META: Fields = {"request_id": "req_…", "api_version": "2026-05-12"}


class PaymentFilesInput(ZodModel):
  salary_run_id: _Uuid = Field(description="The salary run (salary_run_id, e.g. from gnubok_get_salary_run).")
  limit: Annotated[ZCoerceInt, gte(1), lte(100)] = Field(default=10, description="Page size, 1-100 (default 10).")
  cursor: ZString = Field(default=OMIT, description="next_cursor from the previous page. Omit for the first page.")


class ArchivedPaymentFileOutput(ZodModel):
  payment_file_id: _Uuid = Field(description="The archived copy (salary_payment_files row).")
  format: SalaryPaymentFileFormat
  filename: ZString
  content_type: Literal["application/xml", "text/plain"]
  charset: Literal["utf-8", "iso-8859-1"]
  sha256: ZString = Field(description="Lowercase hex SHA-256 over the file bytes: compare with the file uploaded in the bank.")
  byte_size: ZInt
  payment_date: ZString = Field(description="The execution date the file requests: the run's payment_date.")
  employee_count: ZInt = Field(description="Employees paid in the file (positive net payout).")
  total_amount: ZMoney = Field(description="Sum of the net payouts in the file, SEK.")
  generated_at: ZString
  version: ZInt = Field(description="File version: from 2 the file has new message ids (a confirmed new version).")
  previous_not_approved_confirmed: ZBool


class PaymentFilesOutput(ZodModel):
  salary_run_id: _Uuid
  salary_payment_files: list[ArchivedPaymentFileOutput]
  next_cursor: ZString | None


async def _list(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  run_id = input_["salary_run_id"]
  result = await list_salary_payment_files(ctx.session, company_id=ctx.company_id, salary_run_id=run_id, limit=input_["limit"], cursor=input_.get("cursor"))
  if not result["ok"]:
    if result["code"] == "RUN_NOT_FOUND":
      return OperationOutcome(ok=False, code="SALARY_RUN_NOT_FOUND")
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=result["cause"])
  # The archive rows carry the file; the agent gets everything but it.
  files = [{key: value for key, value in file.items() if key != "content"} for file in result["files"]]
  return OperationOutcome(ok=True, data={"salary_run_id": run_id, "salary_payment_files": files, "next_cursor": result["nextCursor"]})


SALARY_RUNS_PAYMENT_FILES_LIST = Operation(
  id="salary-runs.payment-files.list",
  kind="read",
  scope="payroll:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="List the archived bank payment files of a salary run, newest first, without their content.",
    description="Every payment file generated for the run (ISO 20022 pain.001 or Bankgirot LB), newest first: format, filename, sha256, byte size, payment date, employee count, total and when it was generated. Each row is the immutable archive copy written when the file was generated (BFL 7 kap. 1 §, seven-year retention). The file content is not returned here: the user downloads the file on the salary run page and uploads it in the bank. Paginated newest first; pass next_cursor back as cursor until it is null.",
    use_when="The user asks whether the salaries were put in a payment file, which format and total it had, or whether the file uploaded in the bank matches the archived one (compare sha256).",
    do_not_use_for="Getting the file itself (the salary run page downloads it; over REST GET /salary-runs/{id}/payment-files returns the archived content), marking the run paid or booking it (gnubok_book_salary_run), or supplier payment batches.",
    pitfalls=(
      "An empty list means no file has been generated for the run yet (or the run predates the archive).",
      "Rows are immutable and never deleted; every download on the salary run page builds and archives a new row. Two files for one run are each payable: the user should upload exactly one in the bank.",
      "The newest row is not necessarily the one uploaded to the bank: compare sha256 with the file that was actually sent.",
    ),
    example={
      "response": {
        "data": {
          "next_cursor": None,
          "salary_payment_files": [
            {
              "byte_size": 2731,
              "charset": "utf-8",
              "content_type": "application/xml",
              "employee_count": 3,
              "filename": "pain001_lon_2026-05.xml",
              "format": "pain001",
              "generated_at": "2026-05-20T08:00:00.000Z",
              "payment_date": "2026-05-25",
              "payment_file_id": "f0f0f0f0-f0f0-4f0f-8f0f-f0f0f0f0f0f0",
              "previous_not_approved_confirmed": False,
              "sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
              "total_amount": 76500,
              "version": 1,
            }
          ],
          "salary_run_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        },
        "meta": _META,
      }
    },
  ),
  input=PaymentFilesInput,
  output=PaymentFilesOutput,
  error_codes=("SALARY_RUN_NOT_FOUND",),
  mcp=OperationMcpBinding(
    name="gnubok_list_salary_payment_files",
    title="List Salary Payment Files",
    description="The bank payment files generated for a salary run, newest first: format, filename, sha256 and totals of each archived pain.001 or Bankgirot LB file. No file content: the user downloads it on the salary run page. Paginate with cursor = next_cursor.",
    keywords=(
      "betalfiler lön",
      "arkiverad betalfil",
      "lönefil",
      "utbetalningsfil",
      "pain.001",
      "bankgirot lb",
    ),
  ),
  run=_list,
)

SALARY_PAYMENT_FILE_OPERATIONS = (SALARY_RUNS_PAYMENT_FILES_LIST,)
