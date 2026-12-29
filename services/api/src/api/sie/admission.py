"""Whether an SIE import of a fiscal year will be admitted (crm#1272; port of src/lib/import/sie-admission.ts), by the rules
the import itself runs: precheck_fiscal_period for the year it would use and sie_import_admission_refusal for what that year
holds. An ok means that nothing these two see refuses the import; the books can still change before it is submitted."""

from collections.abc import Mapping
from datetime import date
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError, as_rpc_error
from api.sie import import_fiscal_year, job_admission

NO_MATCHING_FISCAL_YEAR: Final = "Inget matchande räkenskapsår hittades."
"""The submission's refusal when createFiscalPeriod is off and no year has the file's dates."""


def _refusal(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
  if not raw or not raw.get("reason"):
    return None
  if raw["reason"] == "opening_balance":
    return {
      "reason": "opening_balance",
      "entryId": raw.get("entry_id") or "",
      "voucher": raw.get("voucher") or "",
      "entryDate": raw.get("entry_date") or "",
      "message": raw.get("message") or "",
    }
  # A reason this code does not know yet is still a refusal, never an ok.
  reason = "unfinished_import" if raw["reason"] == "unfinished_import" else "existing_import"
  return {"reason": reason, "importId": raw.get("import_id")}


async def check_sie_import_admission(
  session: AsyncSession, company_id: UUID | str, fiscal_year: Mapping[str, str], *, import_opening_balances: bool, create_fiscal_period: bool = True
) -> dict[str, Any]:
  """checkSIEImportAdmission: `{fiscalYear, refusal}`, read-only: the precheck's verdict (conflict and invalid refuse) and why
  the year's content refuses the import, or None. `{reason: 'unfinished_import' | 'existing_import', importId}`, or
  `{reason: 'opening_balance', entryId, voucher, entryDate, message}` for an IB no import owns, which an import without the
  file's IB passes. Raises when the rule cannot be read."""
  start, end = fiscal_year["start"], fiscal_year["end"]
  precheck = await import_fiscal_year.precheck_fiscal_period(session, company_id, start, end)
  if precheck["verdict"] in ("conflict", "invalid"):
    return {"fiscalYear": precheck, "refusal": None}
  if precheck["verdict"] == "create" and not create_fiscal_period:
    return {"fiscalYear": {"verdict": "invalid", "message": NO_MATCHING_FISCAL_YEAR}, "refusal": None}
  period_id = precheck["periodId"] if precheck["verdict"] == "match" else None
  try:
    raw = await as_rpc_error(job_admission.sie_import_admission_refusal)(
      session, company_id, period_id, date.fromisoformat(start), date.fromisoformat(end), None, import_opening_balances
    )
  except RpcError as error:
    raise RuntimeError(f"SIE admission check failed: {error.message}") from error
  return {"fiscalYear": precheck, "refusal": _refusal(raw)}
