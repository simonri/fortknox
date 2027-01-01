# ruff: noqa: E501 (the operations' prose, verbatim)
"""The skattekontoutdrag file import over v1 (port of src/lib/operations/skattekonto-file.ts), for a company without a Skatteverket
connection (self-hosted, or before connecting): the file the user downloads from Skatteverket's Skattekonto e-tjänst, sent as base64. The
rules are api.sie.skattekonto_file.import_file's, shared with the dashboard's POST /import/skattekonto-file/execute.

v1 only, no MCP tool: the file itself would be the staged params (stored verbatim in pending_operations) and an agent rarely holds the
file; the dashboard and v1 cover the self-hosted case."""

from typing import Annotated, Literal

from pydantic import Field

from api.common.zod import OMIT, ZBool, ZMoney, ZNumber, ZodModel, ZString, max_len, min_len, regex, trim, uuid
from api.operations.books import books_context
from api.operations.types import Fields, Operation, OperationContext, OperationDocs, OperationHttpBinding, OperationOutcome
from api.sie.skattekonto_file.import_file import import_skattekonto_file

_META: Fields = {"request_id": "req_…", "api_version": "2026-05-12"}

# About 3 MB of file: Accounted's hosted request body limit is 4.5 MB and base64 adds a third.
_MAX_BASE64_CHARS = 4_000_000


class SkattekontoFileInput(ZodModel):
  filename: Annotated[ZString, trim(), min_len(1), max_len(255)] = Field(
    description='The file name as downloaded, e.g. "Kontoutdrag 556677-8899 2026-05-03--2026-08-01.csv".'
  )
  content_base64: Annotated[ZString, min_len(4), max_len(_MAX_BASE64_CHARS), regex(r"^[A-Za-z0-9+/\r\n]+={0,2}\s*$", "content_base64 must be base64.")] = Field(
    description="The file's bytes, base64-encoded (any encoding Skatteverket exports; decoded server-side)."
  )
  confirm_org_number_mismatch: ZBool = Field(default=OMIT, description="Import even though the file names another organisation number than the company's.")
  confirm_sum_mismatch: ZBool = Field(default=OMIT, description="Import even though opening saldo plus the events does not equal the closing saldo.")


class SkattekontoFileOutput(ZodModel):
  import_id: Annotated[ZString, uuid()]
  imported: ZNumber = Field(description="New skattekonto rows stored.")
  duplicates: ZNumber = Field(description="Events already stored, skipped.")
  promoted: ZNumber = Field(description="Upcoming rows the statement proves settled, flipped to booked status.")
  errors: ZNumber = Field(description="Rows that could not be written.")
  date_from: ZString
  date_to: ZString
  closing_saldo: ZMoney | None
  file_hash: ZString
  variant: Literal["csv", "skv"]
  row_count: ZNumber


async def _import(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await import_skattekonto_file(books_context(ctx), input_, dry_run=dry_run)


IMPORTS_SKATTEKONTO_FILE = Operation(
  id="imports.skattekonto-file",
  kind="write",
  scope="transactions:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Import a skattekontoutdrag file (Skatteverket tax account statement) into the skattekonto rows.",
    description="Parses the statement (the CSV export or legacy .skv from Skatteverket's Skattekonto e-tjänst, sent as base64), deduplicates it server-side against the skattekonto rows already stored, inserts the new events (source file_import), promotes upcoming rows the statement proves settled and skips duplicates. Books nothing: the rows are booked afterwards through the skattekonto rules, like synced rows. A file already imported is refused; a file naming another organisation number or not summing is refused unless confirmed. Idempotent. Dry-runnable: the dry run parses and counts and writes nothing.",
    use_when="The company has no Skatteverket connection (self-hosted, or not yet connected) and the skattekonto should be reconciled and booked from the statement file.",
    do_not_use_for="Companies with a Skatteverket connection (the hourly sync fetches the same events), bank statements (POST /imports/bank), or booking the rows (the skattekonto booking tools).",
    pitfalls=(
      "Send the file bytes base64-encoded in content_base64, up to about 3 MB of file; the filename matters for legacy .skv detection.",
      "A file already imported answers 409 SKATTEKONTO_FILE_DUPLICATE with details.import_id.",
      "A header organisation number that is not the company's answers 409 SKATTEKONTO_FILE_ORG_NUMBER_MISMATCH: check the file, then resend with confirm_org_number_mismatch=true.",
      "A statement whose saldo markers do not sum (filtered, truncated or edited) answers 409 SKATTEKONTO_FILE_SUM_MISMATCH: resend with confirm_sum_mismatch=true only if the gap is understood.",
      "A file that is not a skattekontoutdrag answers 400 SKATTEKONTO_FILE_NOT_RECOGNIZED: a bank CSV is never accepted here.",
    ),
    example={
      "request": {"filename": "Kontoutdrag 556677-8899 2026-05-03--2026-08-01.csv", "content_base64": "U2thdHRla29udG8…"},
      "response": {
        "data": {
          "import_id": "1f0c…",
          "imported": 14,
          "duplicates": 2,
          "promoted": 1,
          "errors": 0,
          "date_from": "2026-05-03",
          "date_to": "2026-08-01",
          "closing_saldo": 23490,
          "file_hash": "9a1b…",
          "variant": "csv",
          "row_count": 17,
        },
        "meta": _META,
      },
    },
  ),
  input=SkattekontoFileInput,
  output=SkattekontoFileOutput,
  error_codes=(
    "SKATTEKONTO_FILE_TOO_LARGE",
    "SKATTEKONTO_FILE_DUPLICATE",
    "SKATTEKONTO_FILE_NOT_RECOGNIZED",
    "SKATTEKONTO_FILE_NO_ROWS",
    "SKATTEKONTO_FILE_ORG_NUMBER_MISMATCH",
    "SKATTEKONTO_FILE_SUM_MISMATCH",
    "SKATTEKONTO_FILE_PARSE_FAILED",
    "SKATTEKONTO_FILE_IMPORT_RECORD_FAILED",
    "SKATTEKONTO_FILE_EXECUTE_FAILED",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/imports/skattekonto-file"),
  run=_import,
)

SKATTEKONTO_FILE_OPERATIONS = (IMPORTS_SKATTEKONTO_FILE,)
