"""The public preview of a verifikat that a dry run would post (port of lib/bookkeeping/entry-preview.ts,
bookkeeping.api.05): the lines the entry generator builds, before the engine runs. Used by the deferred "Bokför"
operations (invoice and supplier-invoice book services, the VAT settlement booking, the opening-balance service),
whose dry run and MCP staging preview show what would be booked without booking it.

What the preview does NOT include, stated in `note`: the engine applies the company's account dimension rules
(default/fixed values) onto the line bags at commit, and assigns the voucher number atomically in
commit_journal_entry.
"""

from typing import Any

from api.bookkeeping.engine import validate_balance

ENTRY_PREVIEW_NOTE = (
  "Lines as the entry generator builds them. At commit the voucher number is assigned and the company's account "
  + "dimension rules may add default dimension values; amounts and accounts do not change."
)


def to_entry_preview(input_: dict[str, Any]) -> dict[str, Any]:
  """toEntryPreview: the EntryPreview of an EntryPreviewInput (fiscal_period_id, entry_date, description, lines,
  total_debit, total_credit, balanced, note). A line carries `dimensions` only when its bag is non-empty.

  The period is optional: the lines do not depend on it, and a stager that shows them (one verifikat per skattekonto
  row) leaves period resolution to the executor, which refuses a row without an open period on its own terms. The
  preview carries `fiscal_period_id` only when the input has a truthy one."""
  valid, total_debit, total_credit = validate_balance(input_["lines"])
  lines = []
  for line in input_["lines"]:
    preview = {
      "account_number": line["account_number"],
      "debit_amount": line.get("debit_amount") or 0,
      "credit_amount": line.get("credit_amount") or 0,
      "line_description": line.get("line_description"),
    }
    if line.get("dimensions"):
      preview["dimensions"] = line["dimensions"]
    lines.append(preview)
  preview_period = {"fiscal_period_id": input_["fiscal_period_id"]} if input_.get("fiscal_period_id") else {}
  return {
    **preview_period,
    "entry_date": input_["entry_date"],
    "description": input_["description"],
    "lines": lines,
    "total_debit": total_debit,
    "total_credit": total_credit,
    "balanced": valid,
    "note": ENTRY_PREVIEW_NOTE,
  }
