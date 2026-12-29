"""The review of an SIE import made before imports were tracked jobs (port of src/lib/import/sie-legacy-recovery.ts).
Its verifikat carry no batch identity, so it can be neither undone nor replaced."""

from datetime import UTC, date, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.parties.rows import json_rows

_PERIOD_FIELDS = "id, period_start, period_end, is_closed, locked_at, import_hold"


class SIELegacyReviewRequiredError(Exception):
  code = "SIE_IMPORT_LEGACY_REVIEW_REQUIRED"

  def __init__(self) -> None:
    super().__init__("Äldre SIE-importer behöver granskas. Öppna importhistoriken och välj Granska för importen.")


class SIETrackedJobError(Exception):
  code = "CONFLICT"


def legacy_sie_next_step(assessment: dict[str, Any]) -> Literal["reset_year", "support"]:
  """Where the review sends the user (#2566): whether resetting the whole open year (Nollställ) is worth pointing at. It
  grants nothing; reset_fiscal_year keeps every guard. An unknown lock state is not an open year."""
  period, lock = assessment["period"], assessment["companyLock"]
  if not period or period["is_closed"] or period["locked_at"] or period["import_hold"]:
    return "support"
  if not lock["known"] or (lock["through"] and lock["through"] >= period["period_start"]):
    return "support"
  return "reset_year"


async def _read(session: AsyncSession, statement: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  result = await attempt(session, statement, params)
  if result.error is not None:
    raise result.error
  return json_rows(result)


async def assess_legacy_sie_import(session: AsyncSession, company_id: UUID, import_id: str) -> dict[str, Any] | None:
  """An advisory overview, not a repair preview: a legacy status does not prove whether the old import committed, and an
  empty period does not authorize clearing anything. None when the company has no such import."""
  found = await _read(
    session,
    "SELECT id, status, job_state, fiscal_period_id, fiscal_year_start, fiscal_year_end, file_storage_path "
    + "FROM sie_imports WHERE company_id = :c AND id = CAST(CAST(:i AS text) AS uuid)",
    {"c": company_id, "i": import_id},
  )
  if not found:
    return None
  row = found[0]
  if row["job_state"]:
    raise SIETrackedJobError("Use the tracked SIE job to review this import.")

  period: dict[str, Any] | None = None
  resolution = "missing"
  start, end = row["fiscal_year_start"], row["fiscal_year_end"]
  if row["fiscal_period_id"]:
    linked = await _read(
      session,
      f"SELECT {_PERIOD_FIELDS} FROM fiscal_periods WHERE company_id = :c AND id = CAST(CAST(:p AS text) AS uuid)",
      {"c": company_id, "p": str(row["fiscal_period_id"])},
    )
    if linked:
      # Contradictory metadata must not silently select one of two years.
      conflict = (start and start != linked[0]["period_start"]) or (end and end != linked[0]["period_end"])
      resolution = "conflicting" if conflict else "linked"
      period = None if conflict else linked[0]
  elif start and end:
    exact = await _read(
      session,
      f"SELECT {_PERIOD_FIELDS} FROM fiscal_periods WHERE company_id = :c AND period_start = :start AND period_end = :end LIMIT 2",
      {"c": company_id, "start": date.fromisoformat(start), "end": date.fromisoformat(end)},
    )
    if len(exact) == 1:
      period, resolution = exact[0], "exact_dates"
    elif exact:
      resolution = "ambiguous"

  settings = await _read(session, "SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c", {"c": company_id})
  entries = None
  if period is not None:
    counted = await session.execute(
      text(
        "SELECT count(*) AS all, count(*) FILTER (WHERE status = 'posted') AS posted, "
        + "count(*) FILTER (WHERE source_type IN ('import', 'opening_balance')) AS import_or_opening "
        + "FROM journal_entries WHERE company_id = :c AND fiscal_period_id = CAST(CAST(:p AS text) AS uuid)"
      ),
      {"c": company_id, "p": str(period["id"])},
    )
    counts = counted.mappings().one()
    entries = {"all": counts["all"], "posted": counts["posted"], "importOrOpening": counts["import_or_opening"]}

  return {
    "importId": row["id"],
    "status": row["status"],
    # A stored pointer is not proof that the original file is readable or unchanged.
    "hasArchiveReference": bool(row["file_storage_path"]),
    "periodResolution": resolution,
    "period": period,
    "companyLock": {"known": bool(settings), "through": settings[0]["bookkeeping_locked_through"] if settings else None},
    "entries": entries,
    "assessedAt": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
  }
