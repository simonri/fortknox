"""What the company enters for one räkenskapsår's INK3 underlag, stored in ink3_underlag_inputs (port of
src/lib/reports/ink3/inputs.ts): the allmännyttig statement, the per-account treatment and the per-ruta overrides. The table's
CHECKs hold the shape; the field-level rules (which codes exist, their value sets) depend on the period's pinned field table and
are checked here before a save."""

import json
import math
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_key_order
from api.common.zod import ZBool, ZodModel, ZString, gte, int_check, js_trim, lte, max_len, refine, regex, run_checks, union_branch, zod_issue
from api.invoices.rows import select_one
from api.reports.ink3.field_table import Ink3Datatyp, Ink3FieldTable
from api.reports.ink3.layout import INK3_DERIVED_CODES, INK3_EXCLUSIVE_PAIRS
from api.reports.ink3.types import INK3_TREATMENTS, Ink3FieldValue, Ink3Inputs

# Result accounts (BAS classes 3-8) only: the taxable column covers income and costs.
_RESULT_ACCOUNT = re.compile(r"[3-8][0-9]{3}")
_FIELD_CODE = re.compile(r"[0-9]{4}")
_MAX_AMOUNT = 999_999_999_999
_MAX_TEXT = 36

type _ResultAccount = Annotated[ZString, regex(r"^[3-8]\d{3}$", "Kontot ska vara ett resultatkonto (3000-8999).")]
type _FieldCode = Annotated[ZString, regex(r"^\d{4}$", "Fältkoden ska vara fyra siffror.")]


@union_branch
def _field_value(value: Any) -> Ink3FieldValue:
  """z.union([whole kronor, a box, text]): the member of the value's own type speaks for the union."""
  if isinstance(value, bool):
    return value
  if isinstance(value, str):
    return run_checks(value, max_len(_MAX_TEXT))  # type: ignore[no-any-return]
  if isinstance(value, int) or (isinstance(value, float) and math.isfinite(value) and value == int(value)):
    return run_checks(int(value), int_check(), gte(-_MAX_AMOUNT), lte(_MAX_AMOUNT))  # type: ignore[no-any-return]
  raise zod_issue("invalid_union", "Invalid input")


type _FieldValue = Annotated[Any, AfterValidator(_field_value)]


class Ink3InputsBody(ZodModel):
  model_config = ConfigDict(extra="forbid")

  allmannyttig: ZBool | None
  account_treatments: Annotated[dict[_ResultAccount, Literal["exempt", "taxable", "shared"]], refine(lambda value: len(value) <= 2000, "Högst 2000 konton.")]
  field_overrides: Annotated[dict[_FieldCode, _FieldValue], refine(lambda value: len(value) <= 300, "Högst 300 fält.")]


def _value_problem(datatyp: Ink3Datatyp, value: Ink3FieldValue) -> str | None:
  """What the field takes, when the value is not it (Vardeforrad)."""
  whole = isinstance(value, int) and not isinstance(value, bool)
  match datatyp:
    case "Str_X":
      return None if isinstance(value, bool) else "är en kryssruta."
    case "Str_36":
      fits = isinstance(value, str) and js_trim(value) != "" and len(value.encode("utf-16-le")) <= _MAX_TEXT * 2
      return None if fits else "tar en text på 1-36 tecken."
    case "Numeriskt_N":
      return None if whole and 0 <= value <= 100 else "tar ett heltal 0-100."  # type: ignore[operator]
    case "Numeriskt_B":
      return None if whole and value >= 0 else "tar ett belopp i hela kronor som inte är negativt."  # type: ignore[operator]
    case "Numeriskt_A":
      return None if whole else "tar ett belopp i hela kronor."


def validate_ink3_overrides(table: Ink3FieldTable, overrides: dict[str, Ink3FieldValue]) -> list[dict[str, str]]:
  """validateInk3Overrides: the field-level rules the table's CHECKs cannot know. The code exists for the period, it is not a sum,
  the value fits the field's value set, and at most one of a yes/no pair is ticked."""
  issues: list[dict[str, str]] = []
  for code in js_key_order(overrides):
    field = table.by_code.get(code)
    if field is None:
      problem = f"finns inte på INK3 för {table.beskattningsperiod}."
    elif code in INK3_DERIVED_CODES:
      problem = "är en summa och räknas fram ur de andra rutorna."
    else:
      problem = _value_problem(field.datatyp, overrides[code])
    if problem:
      issues.append({"code": code, "message": f"Fältkod {code} {problem}"})
  for a, b in INK3_EXCLUSIVE_PAIRS:
    if overrides.get(a) is True and overrides.get(b) is True:
      issues.append({"code": b, "message": f"Fältkod {a} och {b} kan inte båda vara ikryssade."})
  return issues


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


async def save_ink3_inputs(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, user_id: UUID | str, body: Ink3InputsBody
) -> Ink3Inputs:
  """saveInk3Inputs: replaces the räkenskapsår's inputs with `body`, in the caller's name."""
  return _parse_row(
    await select_one(
      session,
      """
        INSERT INTO ink3_underlag_inputs (company_id, fiscal_period_id, allmannyttig, account_treatments, field_overrides, updated_by)
        VALUES (CAST(:c AS uuid), CAST(:p AS uuid), :allmannyttig, CAST(:treatments AS jsonb), CAST(:overrides AS jsonb), CAST(:u AS uuid))
        ON CONFLICT (company_id, fiscal_period_id) DO UPDATE
          SET allmannyttig = EXCLUDED.allmannyttig, account_treatments = EXCLUDED.account_treatments,
              field_overrides = EXCLUDED.field_overrides, updated_by = EXCLUDED.updated_by
        RETURNING allmannyttig, account_treatments, field_overrides
      """,
      {
        "c": str(company_id),
        "p": str(fiscal_period_id),
        "u": str(user_id),
        "allmannyttig": body.allmannyttig,
        "treatments": json.dumps(body.account_treatments),
        "overrides": json.dumps(body.field_overrides),
      },
    )
  )
