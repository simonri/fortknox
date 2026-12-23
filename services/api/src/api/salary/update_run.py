"""The draft salary run's header update: payment_date / voucher_series / notes (port of src/lib/salary/update-run.ts).

One implementation behind the dashboard PATCH, the v1 PATCH, the MCP staging tool (gnubok_update_salary_run) and its
commit executor: draft only, and the write optimistic-locked on status='draft', so a concurrent :calculate between the
pre-flight and the write answers SALARY_RUN_PATCH_NOT_DRAFT instead of a silently accepted update. The field set is
exactly what the v1 PATCH accepts.

payment_date is the date the booking entries carry (api.salary.salary_entries), so it freezes past draft. The payment
date may leave the run's period month (lön i efterskott): the AGI redovisningsperiod follows payment_date.

`patch` keys mirror the TS's optional fields: an absent key is `undefined`, a present None is `null`. Results are
`{"ok": True, "data": ...}` or `{"ok": False, "code", "details"?}`.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.zod import compile_js_regex
from api.salary.invalidate_calculation import invalidate_run_calculation
from api.salary.rows import db_message, json_rows, select_rows, update_returning

_VOUCHER_SERIES_RE = compile_js_regex(r"^[A-Z]$")
NOTES_MAX = 2000

_HEADER_COLUMNS = "id, status, period_year, period_month, payment_date, voucher_series, notes"
_FIELDS = ("payment_date", "voucher_series", "notes")


def _select_columns(columns: str | None) -> str:
  if not columns:
    return _HEADER_COLUMNS
  return "*" if columns == "*" else f"{_HEADER_COLUMNS}, {columns}"


def _invalid(field: str, message: str, message_sv: str) -> dict[str, Any]:
  return {"ok": False, "code": "VALIDATION_ERROR", "details": {"field": field, "message": message, "message_sv": message_sv}}


def _utf16_len(value: str) -> int:
  return len(value.encode("utf-16-le")) // 2


def _validate_patch(patch: dict[str, Any]) -> dict[str, Any]:
  """The v1 UpdateSalaryRunSchema's field rules."""
  changes: dict[str, Any] = {}
  if "payment_date" in patch:
    value = patch["payment_date"]
    if not isinstance(value, str) or not is_iso_date_shaped(value):
      return _invalid("payment_date", "Expected YYYY-MM-DD date format", "Ogiltigt datum (ÅÅÅÅ-MM-DD)")
    changes["payment_date"] = value
  if "voucher_series" in patch:
    value = patch["voucher_series"]
    if not isinstance(value, str) or not _VOUCHER_SERIES_RE.search(value):
      return _invalid("voucher_series", "Verifikationsserie måste vara en bokstav A-Z", "Verifikationsserie måste vara en bokstav A-Z")
    changes["voucher_series"] = value
  if "notes" in patch:
    value = patch["notes"]
    if value is not None and (not isinstance(value, str) or _utf16_len(value) > NOTES_MAX):
      return _invalid("notes", f"Max {NOTES_MAX} tecken", f"Anteckningen får vara högst {NOTES_MAX} tecken")
    changes["notes"] = value
  return {"ok": True, "data": changes}


async def update_draft_salary_run(
  session: AsyncSession, *, company_id: Any, salary_run_id: str, patch: dict[str, Any], dry_run: bool = False, columns: str | None = None
) -> dict[str, Any]:
  """Validate the patch, then (unless `dry_run`) write it to the draft run. A dry run answers the would-be merged
  row without writing. `columns`: extra salary_runs columns for `row` ('*' for all)."""
  validated = _validate_patch(patch)
  if not validated["ok"]:
    return validated
  changes: dict[str, Any] = validated["data"]

  found = await select_rows(session, "salary_runs", {"id": salary_run_id, "company_id": company_id}, columns=_select_columns(columns))
  if found.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(found.error)}}
  if not found.rows:
    return {"ok": False, "code": "SALARY_RUN_NOT_FOUND"}
  run = json_rows(found)[0]

  if run["status"] != "draft":
    return {"ok": False, "code": "SALARY_RUN_PATCH_NOT_DRAFT", "details": {"current_status": run["status"]}}

  previous = {field: run[field] for field in _FIELDS}

  # Nothing to change (an empty PATCH): the run as it is, nothing written.
  if dry_run or not changes:
    return {
      "ok": True,
      "data": {
        "salary_run_id": run["id"],
        "period_year": run["period_year"],
        "period_month": run["period_month"],
        "status": run["status"],
        "previous": previous,
        "payment_date": changes["payment_date"] if "payment_date" in changes else previous["payment_date"],
        "voucher_series": changes["voucher_series"] if "voucher_series" in changes else previous["voucher_series"],
        "notes": changes["notes"] if "notes" in changes else previous["notes"],
        "changes": changes,
        "row": {**run, **changes},
      },
    }

  # A supplied payment_date invalidates any calculation: skatteavdrag follows the payment date, so a recalculation must
  # run against the new date before approval and booking accept the roster. Gated on SUPPLIED, not on changed: clearing
  # on an equal date merely forces a redundant recalculation, the safe direction.
  if "payment_date" in changes:
    invalidated = await invalidate_run_calculation(session, company_id, salary_run_id=salary_run_id)
    if invalidated is not None:
      return invalidated

  # Optimistic lock on status='draft': a concurrent :calculate flipping the run to review between the read above and
  # this write must fail the write, not let a frozen field slip through.
  updated = await update_returning(
    session, "salary_runs", changes, {"id": salary_run_id, "company_id": company_id, "status": "draft"}, returning=_select_columns(columns)
  )
  if updated.error is not None:
    return {"ok": False, "code": "INTERNAL_ERROR", "details": {"message": db_message(updated.error)}}
  if not updated.rows:
    return {"ok": False, "code": "SALARY_RUN_PATCH_NOT_DRAFT", "details": {"reason": "race"}}

  after = json_rows(updated)[0]
  return {
    "ok": True,
    "data": {
      "salary_run_id": after["id"],
      "period_year": after["period_year"],
      "period_month": after["period_month"],
      "status": after["status"],
      "previous": previous,
      "payment_date": after["payment_date"],
      "voucher_series": after["voucher_series"],
      "notes": after["notes"],
      "changes": changes,
      "row": after,
    },
  }
