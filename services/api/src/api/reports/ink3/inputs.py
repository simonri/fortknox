"""What the company enters for one räkenskapsår's INK3 underlag, stored in ink3_underlag_inputs (port of
src/lib/reports/ink3/inputs.ts). The reading half, ported early by reports.api.04; the body schema, the field rules and the save
come with reports.api.13."""

import re
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.rows import select_one
from api.reports.ink3.types import INK3_TREATMENTS, Ink3Inputs

# Result accounts (BAS classes 3-8) only: the taxable column covers income and costs.
_RESULT_ACCOUNT = re.compile(r"[3-8][0-9]{3}")
_FIELD_CODE = re.compile(r"[0-9]{4}")


def _parse_row(row: Mapping[str, Any] | None) -> Ink3Inputs:
  if row is None:
    return {"allmannyttig": None, "accountTreatments": {}, "fieldOverrides": {}}
  treatments = row["account_treatments"] if isinstance(row["account_treatments"], dict) else {}
  overrides = row["field_overrides"] if isinstance(row["field_overrides"], dict) else {}
  return {
    "allmannyttig": row["allmannyttig"],
    "accountTreatments": {account: value for account, value in treatments.items() if _RESULT_ACCOUNT.fullmatch(account) and value in INK3_TREATMENTS},
    "fieldOverrides": {code: value for code, value in overrides.items() if _FIELD_CODE.fullmatch(code) and isinstance(value, int | float | str)},
  }


async def load_ink3_inputs(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> Ink3Inputs:
  """loadInk3Inputs: the company's inputs for the räkenskapsår; the empty set when nothing is saved yet."""
  return _parse_row(
    await select_one(
      session,
      """
        SELECT allmannyttig, account_treatments, field_overrides
        FROM ink3_underlag_inputs
        WHERE company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid)
      """,
      {"c": str(company_id), "p": str(fiscal_period_id)},
    )
  )
